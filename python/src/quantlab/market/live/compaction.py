"""Compaction of live-collector raw JSONL into immutable Parquet datasets (raw layer).

For one UTC date and symbol:

* ``agg_trades``  - ``<sym>@aggTrade`` events, validated, de-duplicated by aggregate trade id,
  id-sequence gaps reported as missing trades.
* ``candles``     - closed klines only (``k.x == true``) per interval, de-duplicated by open time,
  Binance ``close_time`` normalised to the exclusive convention (``T + 1 ms``).
* ``order_book_snapshots`` - the collector's ``OrderBookSnapshot`` JSONL (contract-validated),
  de-duplicated by snapshot id / last update id; ``gap_detected`` markers are kept.

Every dataset gets a ``DataQualityReport`` (published via ``contract_store.publish``) with
duplicate/malformed/missing counts, timestamp drift, staleness and gap windows (WebSocket
reconnects, book resyncs, depth sequence gaps, collector downtime, trade-id gaps).

Idempotent: datasets are content-addressed (same input -> same version) and reports are keyed by
the dataset content hash and skipped when already published.
"""

from __future__ import annotations

import hashlib
import itertools
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import polars as pl
import psycopg

from quantlab.common.contract_store import get as get_record
from quantlab.common.contract_store import publish
from quantlab.common.datasets import DatasetStore, StoredDataset
from quantlab.common.hashing import sha256_file
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import from_ms, interval_ms, parse_utc, system_clock, to_iso_z, to_ms
from quantlab.contracts import ContractValidationError, from_payload, validate_payload
from quantlab.contracts.generated.data_quality_report_schema import DataQualityReport
from quantlab.market.live.rawfiles import (
    HourPartition,
    MalformedLine,
    RawRecord,
    discover,
    iter_file,
    iter_json_lines,
    validate_date,
)

PRODUCER = "engine01.market.live_compaction"
PRODUCER_VERSION = "0.1.0"
DATASET_SCHEMA_VERSION = "1"
_DECIMAL = re.compile(r"^\d+(\.\d+)?$")
_QUOTES = ("USDT", "USDC", "FDUSD", "BUSD", "TUSD", "BTC", "ETH", "BNB", "EUR")
_CONTRACT_TIMEFRAMES = {"1m", "5m", "15m", "1h", "4h", "1d"}
# Same thresholds as the collector's feed monitor (ms without any message => stale).
STALE_AFTER_MS = {"depth": 5_000, "aggTrade": 60_000, "kline": 15_000}
DRIFT_WARN_MS = 5_000
_SOURCE_IDS = {"spot": "binance_spot_ws", "usdm_perp": "binance_usdm_ws"}


@dataclass(frozen=True)
class Window:
    start_ms: int
    end_ms: int
    kind: str
    detail: str

    def describe(self) -> str:
        return f"{self.kind} {to_iso_z(from_ms(self.start_ms))}..{to_iso_z(from_ms(self.end_ms))} {self.detail}"


@dataclass
class StreamInput:
    """Records of one stream over the selected hour partitions."""

    stream: str
    partitions: list[HourPartition]
    records: list[RawRecord] = field(default_factory=list)
    malformed: list[MalformedLine] = field(default_factory=list)

    @property
    def files(self) -> list[Path]:
        return [f for p in self.partitions for f in p.files]


@dataclass
class CompactionOptions:
    raw_dir: Path
    book_dir: Path
    date: str
    symbol: str = "BTCUSDT"
    market: str = "spot"
    include_open_hours: bool = False
    now: datetime | None = None


@dataclass
class DatasetResult:
    kind: str
    dataset_id: str
    rows: int
    dataset: StoredDataset | None
    report: DataQualityReport
    report_published: bool

    def summary(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "dataset_id": self.dataset_id,
            "rows": self.rows,
            "dataset": None if self.dataset is None else self.dataset.ref(),
            "report_id": self.report.report_id,
            "report_status": self.report.status,
            "report_published": self.report_published,
            "duplicates": self.report.duplicate_count,
            "missing": self.report.missing_count,
            "malformed": self.report.malformed_count,
            "gaps": len(self.report.gaps),
            "stale": self.report.stale,
            "max_timestamp_drift_ms": self.report.max_timestamp_drift_ms,
            "checks": {c.check: f"{c.status}:{c.observed_count}" for c in self.report.checks},
        }


def split_symbol(symbol: str) -> tuple[str, str]:
    for q in _QUOTES:
        if symbol.endswith(q) and len(symbol) > len(q):
            return symbol[: -len(q)], q
    raise ValueError(f"cannot derive base/quote asset from {symbol}")


# --------------------------------------------------------------------------- input selection


def _select(
    partitions: list[HourPartition], opts: CompactionOptions, now: datetime
) -> tuple[list[HourPartition], list[HourPartition]]:
    """(selected, skipped) partitions. Default: complete hours only."""
    selected: list[HourPartition] = []
    skipped: list[HourPartition] = []
    for p in partitions:
        ok = p.is_finalized() if opts.include_open_hours else p.is_complete(now)
        (selected if ok and p.files else skipped).append(p)
    return selected, [p for p in skipped if p.files or p.in_progress]


def _load_stream(
    root: Path, stream: str, opts: CompactionOptions, now: datetime
) -> tuple[StreamInput, list[HourPartition]]:
    selected, skipped = _select(discover(root, stream, opts.date), opts, now)
    inp = StreamInput(stream, selected)
    for f in inp.files:
        for item in iter_file(f):
            if isinstance(item, MalformedLine):
                inp.malformed.append(item)
            elif item.stream != stream:
                inp.malformed.append(
                    MalformedLine(f, item.line_no, f"stream {item.stream} in {stream} partition")
                )
            else:
                inp.records.append(item)
    inp.records.sort(key=lambda r: (r.receive_ms, str(r.file), r.line_no))
    return inp, skipped


# --------------------------------------------------------------------------- validators


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _is_dec(v: Any) -> bool:
    return isinstance(v, str) and _DECIMAL.match(v) is not None


def agg_trade_row(payload: Any, symbol: str) -> dict[str, Any]:
    """Validated agg-trade row; raises ValueError when malformed."""
    if not isinstance(payload, dict) or payload.get("e") != "aggTrade":
        raise ValueError("not an aggTrade event")
    if payload.get("s") != symbol:
        raise ValueError(f"symbol {payload.get('s')!r} != {symbol}")
    for k in ("a", "f", "l", "T", "E"):
        if not _is_int(payload.get(k)):
            raise ValueError(f"field {k} not a non-negative integer")
    for k in ("p", "q"):
        if not _is_dec(payload.get(k)):
            raise ValueError(f"field {k} not a decimal string")
    if not isinstance(payload.get("m"), bool):
        raise ValueError("field m not boolean")
    if payload["f"] > payload["l"]:
        raise ValueError("first trade id > last trade id")
    return {
        "agg_trade_id": payload["a"],
        "price": payload["p"],
        "quantity": payload["q"],
        "first_trade_id": payload["f"],
        "last_trade_id": payload["l"],
        "trade_time": payload["T"],
        "event_time": payload["E"],
        "is_buyer_maker": payload["m"],
    }


_KLINE_DEC = {"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume", "q": "quote_volume",
              "V": "taker_buy_base_volume", "Q": "taker_buy_quote_volume"}  # fmt: skip


def kline_row(payload: Any, symbol: str) -> dict[str, Any] | None:
    """Validated closed-kline row, ``None`` for a still-open kline; raises ValueError if malformed."""
    if (
        not isinstance(payload, dict)
        or payload.get("e") != "kline"
        or not isinstance(payload.get("k"), dict)
    ):
        raise ValueError("not a kline event")
    if payload.get("s") != symbol:
        raise ValueError(f"symbol {payload.get('s')!r} != {symbol}")
    k: dict[str, Any] = payload["k"]
    if not isinstance(k.get("x"), bool):
        raise ValueError("k.x not boolean")
    if not k["x"]:
        return None
    for key in ("t", "T", "n", "f", "L"):
        if not isinstance(k.get(key), int) or isinstance(k.get(key), bool):
            raise ValueError(f"k.{key} not an integer")
    for key in _KLINE_DEC:
        if not _is_dec(k.get(key)):
            raise ValueError(f"k.{key} not a decimal string")
    interval = k.get("i")
    if not isinstance(interval, str):
        raise ValueError("k.i missing")
    try:
        step = interval_ms(interval)
    except ValueError:
        step = None
    close_exclusive = int(k["T"]) + 1
    if step is not None and close_exclusive - int(k["t"]) != step:
        raise ValueError(f"candle boundary mismatch for {interval}: t={k['t']} T={k['T']}")
    o, h, lo, c = (float(k[x]) for x in ("o", "h", "l", "c"))
    if not (lo <= min(o, c) and max(o, c) <= h):
        raise ValueError("OHLC inconsistent")
    row: dict[str, Any] = {"interval": interval, "open_time": k["t"], "close_time": close_exclusive}
    row.update({name: k[key] for key, name in _KLINE_DEC.items()})
    row.update({"trade_count": k["n"], "first_trade_id": k["f"], "last_trade_id": k["L"],
                "event_time": payload.get("E")})  # fmt: skip
    return row


# --------------------------------------------------------------------------- collector events


def _collector_events(
    raw_dir: Path, opts: CompactionOptions, now: datetime
) -> tuple[list[dict[str, Any]], list[MalformedLine]]:
    # Events of finalized partitions of the current hour are needed to close windows.
    inp, _ = _load_stream(raw_dir, "_collector", replace(opts, include_open_hours=True), now)
    out: list[dict[str, Any]] = []
    for r in inp.records:
        p = r.payload
        if isinstance(p, dict) and isinstance(p.get("type"), str) and isinstance(p.get("at"), str):
            out.append({**p, "_at_ms": _ms(p["at"]), "_receive_ms": r.receive_ms})
        else:
            inp.malformed.append(
                MalformedLine(r.file, r.line_no, "collector event without type/at")
            )
    out.sort(key=lambda e: (e["_at_ms"], e["_receive_ms"]))
    return out, inp.malformed


def _ms(iso: str) -> int:
    return to_ms(parse_utc(iso))


def collector_windows(
    events: list[dict[str, Any]], symbol: str, streams: Iterable[str]
) -> list[Window]:
    """Disconnect, book-resync, stale and downtime windows from ``_collector`` events."""
    sessions = {
        e.get("session_id")
        for e in events
        if e["type"] == "session_start" and e.get("symbol") == symbol
    }
    wanted = set(streams)
    windows: list[Window] = []
    disc: dict[Any, int] = {}
    disc_reason: dict[Any, str] = {}
    book: dict[Any, int] = {}
    stale: dict[tuple[Any, str], int] = {}
    last_stop: int | None = None
    last_at: dict[Any, int] = {}
    for e in events:
        sid = e.get("session_id")
        if sid not in sessions:
            continue
        at = int(e["_at_ms"])
        last_at[sid] = at
        t = e["type"]
        if t == "session_start":
            if last_stop is not None and at > last_stop:
                windows.append(Window(last_stop, at, "collector_downtime", "collector not running"))
            last_stop = None
        elif t == "session_stop":
            for opened in (disc, book):
                if sid in opened:
                    windows.append(Window(opened.pop(sid), at, "disconnect" if opened is disc else "book_resync",
                                          "open at session stop"))  # fmt: skip
            last_stop = at
        elif t == "ws_disconnected":
            if sid not in disc:
                disc[sid] = at
                disc_reason[sid] = f"code={e.get('code')} reason={e.get('reason')}"
        elif t == "ws_connected" and sid in disc:
            windows.append(
                Window(
                    disc.pop(sid),
                    at,
                    "disconnect",
                    disc_reason.pop(sid, ""),
                )
            )
        elif t in ("book_invalidated", "book_gap"):
            book.setdefault(sid, at)
        elif t == "book_synced" and e.get("resync") is True and sid in book:
            windows.append(
                Window(
                    book.pop(sid), at, "book_resync", f"snapshot={e.get('snapshot_last_update_id')}"
                )
            )
        elif t == "stale_start" and e.get("stream") in wanted:
            stale.setdefault((sid, str(e["stream"])), at)
        elif t == "stale_end" and (sid, str(e.get("stream"))) in stale:
            windows.append(
                Window(stale.pop((sid, str(e["stream"]))), at, "stale", str(e.get("stream")))
            )
    # still open at the end of the available events (crash or ongoing): close at last event seen
    for sid, start in [*disc.items(), *book.items()]:
        windows.append(
            Window(
                start,
                max(start, last_at.get(sid, start)),
                "unterminated",
                "no recovery event recorded",
            )
        )
    for (sid, s), start in stale.items():
        windows.append(
            Window(start, max(start, last_at.get(sid, start)), "stale", f"{s} (unterminated)")
        )
    return sorted(windows, key=lambda w: (w.start_ms, w.end_ms))


def _clip(windows: Iterable[Window], start_ms: int, end_ms: int) -> list[Window]:
    out = []
    for w in windows:
        s, e = max(w.start_ms, start_ms), min(w.end_ms, end_ms)
        if e > s:
            out.append(Window(s, e, w.kind, w.detail))
    return out


def _merge(windows: Iterable[Window]) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for w in sorted(windows, key=lambda x: x.start_ms):
        if merged and w.start_ms <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], w.end_ms)
        else:
            merged.append([w.start_ms, w.end_ms])
    return [(a, b) for a, b in merged]


# --------------------------------------------------------------------------- report building


@dataclass
class ReportParts:
    kind: str
    timeframe: str | None
    start_ms: int
    end_ms: int
    observed_rows: int
    expected_rows: int | None
    duplicates: int
    conflicting_duplicates: int
    missing: int
    malformed: list[MalformedLine]
    drift_ms: list[int]
    max_gap_ms: int
    stale_after_ms: int
    windows: list[Window]
    extra_checks: list[dict[str, Any]]
    skipped: list[HourPartition]
    input_files: list[Path]


def _check(
    name: str,
    status: str,
    severity: str,
    count: int,
    details: str | None,
    *,
    examples: Iterable[str] = (),
) -> dict[str, Any]:
    return {"check": name, "status": status, "severity": severity, "observed_count": count, "details": details,
            "examples": list(examples)[:5]}  # fmt: skip


def _build_report(
    parts: ReportParts,
    opts: CompactionOptions,
    dataset: StoredDataset | None,
    checked_at: datetime,
    extra: list[dict[str, Any]],
) -> DataQualityReport:
    root = opts.raw_dir
    windows = _clip(parts.windows, parts.start_ms, parts.end_ms)
    stale_windows = [w for w in windows if w.kind == "stale"]
    stale = bool(stale_windows) or parts.max_gap_ms > parts.stale_after_ms
    by_kind: dict[str, list[Window]] = {}
    for w in windows:
        by_kind.setdefault(w.kind, []).append(w)
    max_drift = max(parts.drift_ms, key=abs) if parts.drift_ms else None
    checks = [
        _check("malformed_records", "fail" if parts.malformed else "pass", "error" if parts.malformed else "info",
               len(parts.malformed), "lines that failed envelope/payload/contract validation",
               examples=(m.example(root) for m in parts.malformed)),
        _check("duplicates", "pass", "info", parts.duplicates,
               "exact duplicates removed (reconnect replay / rotation overlap)"),
        _check("conflicting_duplicates", "fail" if parts.conflicting_duplicates else "pass",
               "error" if parts.conflicting_duplicates else "info", parts.conflicting_duplicates,
               "same key, different content (first received kept)"),
        _check("missing", "warn" if parts.missing else "pass", "warning" if parts.missing else "info", parts.missing,
               "missing observations inferred from sequence ids / expected candle closes (never filled)"),
        _check("reconnect_windows", "warn" if by_kind.get("disconnect") else "pass", "warning", len(by_kind.get("disconnect", [])),
               "WebSocket disconnect -> reconnect windows", examples=(w.describe() for w in by_kind.get("disconnect", []))),
        _check("collector_downtime", "warn" if by_kind.get("collector_downtime") else "pass", "warning",
               len(by_kind.get("collector_downtime", [])), "collector stopped between sessions",
               examples=(w.describe() for w in by_kind.get("collector_downtime", []))),
        _check("stale_feed", "warn" if stale else "pass", "warning", len(stale_windows),
               f"max inter-arrival gap {parts.max_gap_ms} ms (threshold {parts.stale_after_ms} ms)",
               examples=(w.describe() for w in stale_windows)),
        _check("timestamp_drift", "warn" if max_drift is not None and abs(max_drift) > DRIFT_WARN_MS else "pass",
               "warning", len(parts.drift_ms),
               None if max_drift is None else
               f"receive - exchange event time: min {min(parts.drift_ms)} ms, max {max(parts.drift_ms)} ms"),
        _check("unterminated_windows", "warn" if by_kind.get("unterminated") else "pass", "warning",
               len(by_kind.get("unterminated", [])), "disconnect/resync without a recorded recovery event",
               examples=(w.describe() for w in by_kind.get("unterminated", []))),
        _check("partitions_not_compacted", "pass", "info", len(parts.skipped),
               "hour partitions skipped (hour not over or files still in progress)",
               examples=(f"{p.stream}/{p.start:%Y-%m-%d/%H}" for p in parts.skipped)),
    ]  # fmt: skip
    checks.extend(parts.extra_checks)
    checks.extend(extra)
    status = "fail" if any(c["status"] == "fail" for c in checks) else (
        "warn" if any(c["status"] == "warn" for c in checks) else "pass")  # fmt: skip
    gap_ranges = _merge(w for w in windows if w.kind != "stale")
    base, quote = split_symbol(opts.symbol)
    sources = [
        {
            "kind": "file",
            "ref": str(_rel(f, opts)),
            "content_hash": sha256_file(f),
            "retrieved_at": None,
        }
        for f in sorted(parts.input_files)
    ]
    if dataset is not None:
        digest = dataset.content_hash
    else:
        digest = hashlib.sha256(
            "\n".join(f"{s['ref']}:{s['content_hash']}" for s in sources).encode()
        ).hexdigest()
    tf = f".{parts.timeframe}" if parts.timeframe else ""
    report_id = (
        f"dq.live.{parts.kind}.binance.{opts.market}.{opts.symbol}{tf}.{opts.date}.{digest[:16]}"
    )
    payload: dict[str, Any] = {
        "schema_version": "1.0.0",
        "report_id": report_id,
        "instrument": {
            "symbol": opts.symbol,
            "base_asset": base,
            "quote_asset": quote,
            "venue": "binance",
            "market_type": opts.market,
        },
        "dataset_kind": f"live_{parts.kind}",
        "timeframe": parts.timeframe if parts.timeframe in _CONTRACT_TIMEFRAMES else None,
        "time_range": {
            "start": to_iso_z(from_ms(parts.start_ms)),
            "end": to_iso_z(from_ms(parts.end_ms)),
        },
        "checked_at": to_iso_z(checked_at),
        "status": status,
        "checks": checks,
        "gaps": [
            {"start": to_iso_z(from_ms(a)), "end": to_iso_z(from_ms(b))} for a, b in gap_ranges
        ],
        "expected_rows": parts.expected_rows,
        "observed_rows": parts.observed_rows,
        "duplicate_count": parts.duplicates,
        "missing_count": parts.missing,
        "outlier_count": 0,
        "malformed_count": len(parts.malformed),
        "stale": stale,
        "max_timestamp_drift_ms": max_drift,
        "dataset": None if dataset is None else dataset.ref(),
        "provenance": provenance(
            PRODUCER,
            PRODUCER_VERSION,
            sources=sources,
            created_at=checked_at,
            notes="live collector raw JSONL compaction",
        ),
    }
    return from_payload(DataQualityReport, payload)


def _rel(path: Path, opts: CompactionOptions) -> Path:
    for root in (opts.raw_dir, opts.book_dir):
        try:
            return path.relative_to(root.parent)
        except ValueError:
            continue
    return path


def _drift(records: Iterable[RawRecord]) -> list[int]:
    return [r.receive_ms - r.event_ms for r in records if r.event_ms is not None]


def _max_gap(receive_ms: list[int]) -> int:
    return max((b - a for a, b in itertools.pairwise(receive_ms)), default=0)


# --------------------------------------------------------------------------- per-kind compaction


_TS = pl.Datetime("ms", "UTC")


def _frame(
    rows: list[dict[str, Any]], schema: dict[str, Any], time_cols: Iterable[str]
) -> pl.DataFrame:
    df = pl.DataFrame(
        rows, schema={k: (pl.Int64 if v == _TS else v) for k, v in schema.items()}, orient="row"
    )
    return df.with_columns([pl.col(c).cast(_TS) for c in time_cols])


_AGG_SCHEMA: dict[str, Any] = {
    "agg_trade_id": pl.Int64, "price": pl.Utf8, "quantity": pl.Utf8, "first_trade_id": pl.Int64,
    "last_trade_id": pl.Int64, "trade_time": _TS, "event_time": _TS, "is_buyer_maker": pl.Boolean,
    "receive_time": _TS,
}  # fmt: skip


def session_span(
    events: list[dict[str, Any]], symbol: str, hours: list[HourPartition]
) -> tuple[int, int] | None:
    """Span of this symbol's collector events inside the selected hours (collection coverage)."""
    if not hours:
        return None
    lo, hi = to_ms(min(p.start for p in hours)), to_ms(max(p.end for p in hours))
    sessions = {
        e.get("session_id")
        for e in events
        if e["type"] == "session_start" and e.get("symbol") == symbol
    }
    times = [
        int(e["_at_ms"])
        for e in events
        if e.get("session_id") in sessions and lo <= int(e["_at_ms"]) < hi
    ]
    return (min(times), max(times) + 1) if times else None


def _coverage(
    records: list[RawRecord], partitions: list[HourPartition], span: tuple[int, int] | None
) -> tuple[int, int]:
    start, end = _span(records, partitions)
    if span is not None:
        if not records:
            return span
        start, end = min(start, span[0]), max(end, span[1])
    return start, end


def _span(records: list[RawRecord], fallback: list[HourPartition]) -> tuple[int, int]:
    if records:
        return records[0].receive_ms, records[-1].receive_ms + 1
    if fallback:
        return to_ms(fallback[0].start), to_ms(fallback[-1].end)
    return 0, 1


def compact_agg_trades(inp: StreamInput, skipped: list[HourPartition], opts: CompactionOptions, *,
                       windows: list[Window], span: tuple[int, int] | None = None,
                       ) -> tuple[pl.DataFrame, ReportParts]:  # fmt: skip
    malformed = list(inp.malformed)
    seen: dict[int, tuple[Any, ...]] = {}
    rows: list[dict[str, Any]] = []
    dups = conflicts = 0
    for r in inp.records:
        try:
            row = agg_trade_row(r.payload, opts.symbol)
        except ValueError as exc:
            malformed.append(MalformedLine(r.file, r.line_no, str(exc)))
            continue
        key = row["agg_trade_id"]
        content = tuple(row.values())
        if key in seen:
            dups += 1
            conflicts += seen[key] != content
            continue
        seen[key] = content
        rows.append({**row, "receive_time": r.receive_ms})
    rows.sort(key=lambda x: int(x["agg_trade_id"]))
    missing = 0
    id_gaps: list[Window] = []
    for prev, cur in itertools.pairwise(rows):
        d = int(cur["agg_trade_id"]) - int(prev["agg_trade_id"])
        if d > 1:
            missing += d - 1
            a, b = (
                int(prev["receive_time"]),
                int(cur["receive_time"]),
            )  # receive-time base like coverage
            id_gaps.append(Window(a, max(b, a + 1), "trade_id_gap",
                                  f"ids {prev['agg_trade_id'] + 1}..{cur['agg_trade_id'] - 1}"))  # fmt: skip
    start, end = _coverage(inp.records, inp.partitions, span)
    expected = (
        None if not rows else int(rows[-1]["agg_trade_id"]) - int(rows[0]["agg_trade_id"]) + 1
    )
    parts = ReportParts(
        kind="agg_trades", timeframe=None, start_ms=start, end_ms=end, observed_rows=len(rows),
        expected_rows=expected, duplicates=dups, conflicting_duplicates=conflicts, missing=missing,
        malformed=malformed, drift_ms=_drift(inp.records), max_gap_ms=_max_gap([r.receive_ms for r in inp.records]),
        stale_after_ms=STALE_AFTER_MS["aggTrade"], windows=[*windows, *id_gaps],
        extra_checks=[_check("trade_id_sequence", "warn" if id_gaps else "pass", "warning", len(id_gaps),
                             "aggregate trade ids must be consecutive", examples=(w.describe() for w in id_gaps))],
        skipped=skipped, input_files=inp.files,
    )  # fmt: skip
    return _frame(rows, _AGG_SCHEMA, ["trade_time", "event_time", "receive_time"]), parts


_KLINE_SCHEMA: dict[str, Any] = {
    "interval": pl.Utf8, "open_time": _TS, "close_time": _TS, "open": pl.Utf8, "high": pl.Utf8, "low": pl.Utf8,
    "close": pl.Utf8, "volume": pl.Utf8, "quote_volume": pl.Utf8, "taker_buy_base_volume": pl.Utf8,
    "taker_buy_quote_volume": pl.Utf8, "trade_count": pl.Int64, "first_trade_id": pl.Int64,
    "last_trade_id": pl.Int64, "event_time": _TS, "receive_time": _TS,
}  # fmt: skip


def compact_klines(inp: StreamInput, skipped: list[HourPartition], opts: CompactionOptions, *, interval: str,
                   windows: list[Window], span: tuple[int, int] | None = None,
                   ) -> tuple[pl.DataFrame, ReportParts]:  # fmt: skip
    malformed = list(inp.malformed)
    seen: dict[int, tuple[Any, ...]] = {}
    rows: list[dict[str, Any]] = []
    dups = conflicts = 0
    for r in inp.records:
        try:
            row = kline_row(r.payload, opts.symbol)
        except ValueError as exc:
            malformed.append(MalformedLine(r.file, r.line_no, str(exc)))
            continue
        if row is None:
            continue
        if row["interval"] != interval:
            malformed.append(
                MalformedLine(r.file, r.line_no, f"interval {row['interval']} in {interval} stream")
            )
            continue
        key = int(row["open_time"])
        content = tuple(v for k, v in row.items() if k != "event_time")
        if key in seen:
            dups += 1
            conflicts += seen[key] != content
            continue
        seen[key] = content
        rows.append({**row, "receive_time": r.receive_ms})
    rows.sort(key=lambda x: int(x["open_time"]))
    start, end = _coverage(inp.records, inp.partitions, span)
    expected_rows: int | None = None
    missing = 0
    missing_windows: list[Window] = []
    try:
        step = interval_ms(interval)
    except ValueError:
        step = 0
    if step:
        # Candles whose close falls inside the observed span must have been delivered closed.
        first_close = (start // step + 1) * step
        closes = list(range(first_close, end, step))
        have = {int(r["close_time"]) for r in rows}
        expected_rows = len(closes)
        for c in closes:
            if c not in have:
                missing += 1
                missing_windows.append(
                    Window(c - step, c, "missing_candle", f"{interval} candle not received closed")
                )
    parts = ReportParts(
        kind="candles", timeframe=interval, start_ms=start, end_ms=end, observed_rows=len(rows),
        expected_rows=expected_rows, duplicates=dups, conflicting_duplicates=conflicts, missing=missing,
        malformed=malformed, drift_ms=_drift(inp.records), max_gap_ms=_max_gap([r.receive_ms for r in inp.records]),
        stale_after_ms=STALE_AFTER_MS["kline"], windows=[*windows, *missing_windows],
        extra_checks=[_check("closed_candles_only", "pass", "info", len(rows),
                             f"{len(inp.records)} kline updates, {len(rows)} closed (k.x=true) kept")],
        skipped=skipped, input_files=inp.files,
    )  # fmt: skip
    return _frame(
        rows, _KLINE_SCHEMA, ["open_time", "close_time", "event_time", "receive_time"]
    ), parts


_BOOK_SCHEMA: dict[str, Any] = {
    "snapshot_id": pl.Utf8, "receive_time": _TS, "exchange_time": _TS, "last_update_id": pl.Int64,
    "sequence_status": pl.Utf8, "depth_limit": pl.Int64, "sampling_interval_ms": pl.Int64,
    "best_bid": pl.Utf8, "best_ask": pl.Utf8, "bids": pl.List(pl.List(pl.Utf8)), "asks": pl.List(pl.List(pl.Utf8)),
    "producer_version": pl.Utf8,
}  # fmt: skip


def depth_sequence_gaps(
    depth: StreamInput, market: str
) -> tuple[list[Window], int, list[MalformedLine]]:
    """Continuity of raw diff-depth events (``U == prev_u + 1`` spot, ``pu == prev_u`` futures).

    Returns (gap windows, duplicate/overlap events, malformed)."""
    gaps: list[Window] = []
    malformed: list[MalformedLine] = []
    dups = 0
    prev_u: int | None = None
    prev_ms = 0
    for r in depth.records:
        p = r.payload
        if not (
            isinstance(p, dict)
            and p.get("e") == "depthUpdate"
            and _is_int(p.get("U"))
            and _is_int(p.get("u"))
        ):
            malformed.append(MalformedLine(r.file, r.line_no, "invalid depthUpdate"))
            continue
        u, big_u = int(p["u"]), int(p["U"])
        if prev_u is not None:
            if u <= prev_u:
                dups += 1
                continue
            linked = p.get("pu") == prev_u if market == "usdm_perp" else big_u <= prev_u + 1
            if not linked:
                gaps.append(
                    Window(
                        prev_ms,
                        r.receive_ms,
                        "depth_sequence_gap",
                        f"after u={prev_u} got U={big_u}",
                    )
                )
        prev_u, prev_ms = u, r.receive_ms
    return gaps, dups, malformed


def compact_book(files: list[Path], skipped: list[HourPartition], depth: StreamInput | None, *,
                 opts: CompactionOptions, windows: list[Window], span: tuple[int, int] | None = None,
                 ) -> tuple[pl.DataFrame, ReportParts]:  # fmt: skip
    malformed: list[MalformedLine] = []
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_book: dict[tuple[int, str], str] = {}
    dups = conflicts = 0
    receive: list[int] = []
    drift: list[int] = []
    statuses: dict[str, int] = {"in_sync": 0, "resynced": 0, "gap_detected": 0}
    for f in files:
        for item in iter_json_lines(f):
            if isinstance(item, MalformedLine):
                malformed.append(item)
                continue
            line_no, obj = item
            try:
                if not isinstance(obj, dict):
                    raise ContractValidationError("OrderBookSnapshot", ["not an object"])
                validate_payload("OrderBookSnapshot", obj)
            except ContractValidationError as exc:
                malformed.append(
                    MalformedLine(f, line_no, f"contract: {'; '.join(exc.errors[:3])}")
                )
                continue
            inst = obj["instrument"]
            if inst["symbol"] != opts.symbol or inst["market_type"] != opts.market:
                malformed.append(MalformedLine(f, line_no, "instrument mismatch"))
                continue
            recv = _ms(obj["receive_time"])
            exch = None if obj["exchange_time"] is None else _ms(obj["exchange_time"])
            sid = obj["snapshot_id"]
            bids, asks = obj["bids"], obj["asks"]
            book_key = (int(obj["last_update_id"]), str(obj["sequence_status"]))
            book_hash = hashlib.sha256(repr((bids, asks)).encode()).hexdigest()
            if sid in seen_ids or (book_key[1] != "gap_detected" and book_key in seen_book):
                dups += 1
                if book_key in seen_book and seen_book[book_key] != book_hash:
                    conflicts += 1
                continue
            seen_ids.add(sid)
            if book_key[1] != "gap_detected":
                seen_book[book_key] = book_hash
            statuses[obj["sequence_status"]] += 1
            receive.append(recv)
            if exch is not None and obj["sequence_status"] != "gap_detected":
                drift.append(
                    recv - exch
                )  # gap markers carry the last valid event time, not a delivery
            rows.append({
                "snapshot_id": sid, "receive_time": recv, "exchange_time": exch,
                "last_update_id": obj["last_update_id"], "sequence_status": obj["sequence_status"],
                "depth_limit": obj["depth_limit"], "sampling_interval_ms": obj["sampling_interval_ms"],
                "best_bid": bids[0][0] if bids else None, "best_ask": asks[0][0] if asks else None,
                "bids": [list(lvl) for lvl in bids], "asks": [list(lvl) for lvl in asks],
                "producer_version": obj["provenance"]["producer_version"],
            })  # fmt: skip
    rows.sort(key=lambda x: (int(x["receive_time"]), str(x["snapshot_id"])))
    receive.sort()
    seq_gaps: list[Window] = []
    depth_dups = 0
    extra: list[dict[str, Any]] = []
    if depth is not None:
        seq_gaps, depth_dups, depth_bad = depth_sequence_gaps(depth, opts.market)
        malformed.extend(depth.malformed)
        malformed.extend(depth_bad)
        extra.append(_check("depth_update_sequence", "warn" if seq_gaps else "pass", "warning", len(seq_gaps),
                            f"{len(depth.records)} raw diff events; {depth_dups} duplicate/overlap events skipped",
                            examples=(w.describe() for w in seq_gaps)))  # fmt: skip
    resyncs = [w for w in windows if w.kind == "book_resync"]
    extra.append(_check("book_resyncs", "warn" if resyncs else "pass", "warning", len(resyncs),
                        "order book invalidated (gap/disconnect) and rebuilt from a REST snapshot",
                        examples=(w.describe() for w in resyncs)))  # fmt: skip
    extra.append(_check("sequence_status", "warn" if statuses["gap_detected"] else "pass", "info",
                        statuses["gap_detected"], f"snapshot statuses {statuses}"))  # fmt: skip
    sample = rows[0]["sampling_interval_ms"] if rows else None
    start = receive[0] if receive else _span([], [*skipped])[0]
    end = receive[-1] + 1 if receive else start + 1
    if depth is not None and depth.records:
        start, end = (
            min(start, depth.records[0].receive_ms),
            max(end, depth.records[-1].receive_ms + 1),
        )
    if span is not None:
        start, end = (min(start, span[0]), max(end, span[1])) if (receive or depth) else span
    parts = ReportParts(
        kind="order_book_snapshots", timeframe=None, start_ms=start, end_ms=end, observed_rows=len(rows),
        expected_rows=None, duplicates=dups, conflicting_duplicates=conflicts, missing=0, malformed=malformed,
        drift_ms=[*drift, *(_drift(depth.records) if depth else [])], max_gap_ms=_max_gap(receive),
        stale_after_ms=max(STALE_AFTER_MS["depth"], 5 * int(sample or 1000)),
        windows=[*windows, *seq_gaps], extra_checks=extra, skipped=skipped,
        input_files=[*files, *(depth.files if depth else [])],
    )  # fmt: skip
    return _frame(rows, _BOOK_SCHEMA, ["receive_time", "exchange_time"]), parts


# --------------------------------------------------------------------------- orchestration


def _instrument_id(conn: psycopg.Connection[Any], market: str, symbol: str) -> str | None:
    iid = f"binance:{market}:{symbol}"
    row = conn.execute("SELECT 1 FROM instruments WHERE instrument_id=%s", (iid,)).fetchone()
    return iid if row else None


def _source_id(conn: psycopg.Connection[Any], market: str) -> str | None:
    sid = _SOURCE_IDS.get(market)
    if sid is None:
        return None
    row = conn.execute("SELECT 1 FROM data_sources WHERE source_id=%s", (sid,)).fetchone()
    return sid if row else None


def _store(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    opts: CompactionOptions,
    *,
    dataset_id: str,
    kind: str,
    frame: pl.DataFrame,
    parts: ReportParts,
    sort_by: list[str],
    time_column: str,
    timeframe: str | None,
    checked_at: datetime,
    extra_checks: list[dict[str, Any]],
) -> DatasetResult:
    dataset: StoredDataset | None = None
    if frame.height:
        dataset = store.write(
            conn,
            dataset_id=dataset_id,
            dataset_kind=f"live_{kind}",
            layer="raw",
            frame=frame,
            schema_version=DATASET_SCHEMA_VERSION,
            sort_by=sort_by,
            time_column=time_column,
            instrument_id=_instrument_id(conn, opts.market, opts.symbol),
            timeframe=timeframe,
            source_id=_source_id(conn, opts.market),
            metadata={
                "producer": PRODUCER,
                "producer_version": PRODUCER_VERSION,
                "date": opts.date,
                "input_files": [str(_rel(f, opts)) for f in sorted(parts.input_files)],
                "duplicates_removed": parts.duplicates,
                "malformed": len(parts.malformed),
                "partial_hours_included": opts.include_open_hours,
            },
        )
    report = _build_report(parts, opts, dataset, checked_at, extra=extra_checks)
    published = False
    if get_record(conn, DataQualityReport, report.report_id) is None:
        publish(conn, report)
        published = True
    return DatasetResult(kind, dataset_id, frame.height, dataset, report, published)


def compact_day(
    conn: psycopg.Connection[Any], store: DatasetStore, opts: CompactionOptions
) -> list[DatasetResult]:
    """Compact one UTC date of live-collector output into raw-layer datasets + quality reports."""
    validate_date(opts.date)
    now = opts.now or system_clock()
    checked_at = now
    sym = opts.symbol.lower()
    events, _ = _collector_events(opts.raw_dir, opts, now)
    # Frames that could not be parsed at all cannot be attributed to a stream: reported on every report.
    bad_frames, _ = _load_stream(opts.raw_dir, "_malformed", opts, now)
    frames_check = _check(
        "unparseable_frames",
        "warn" if bad_frames.records else "pass",
        "warning",
        len(bad_frames.records),
        "WebSocket frames that were not valid combined-stream JSON (kept raw in _malformed)",
        examples=(
            f"{to_iso_z(from_ms(r.receive_ms))}: {str(r.payload)[:80]}" for r in bad_frames.records
        ),
    )
    results: list[DatasetResult] = []
    base = f"binance.{opts.market}.{opts.symbol}"

    trade_stream = f"{sym}@aggTrade"
    trades, skipped = _load_stream(opts.raw_dir, trade_stream, opts, now)
    if trades.files:
        w = [
            x
            for x in collector_windows(events, opts.symbol, [trade_stream])
            if x.kind != "book_resync"
        ]
        span = session_span(events, opts.symbol, trades.partitions)
        frame, parts = compact_agg_trades(trades, skipped, opts, windows=w, span=span)
        results.append(_store(conn, store, opts, dataset_id=f"live.agg_trades.{base}.{opts.date}", kind="agg_trades",
                              frame=frame, parts=parts, sort_by=["agg_trade_id"], time_column="trade_time",
                              timeframe=None, checked_at=checked_at, extra_checks=[frames_check]))  # fmt: skip

    for stream_dir in sorted((opts.raw_dir).glob(f"{sym}@kline_*")):
        interval = stream_dir.name.split("@kline_", 1)[1]
        klines, skipped = _load_stream(opts.raw_dir, stream_dir.name, opts, now)
        if not klines.files:
            continue
        w = [
            x
            for x in collector_windows(events, opts.symbol, [stream_dir.name])
            if x.kind != "book_resync"
        ]
        span = session_span(events, opts.symbol, klines.partitions)
        frame, parts = compact_klines(
            klines, skipped, opts, interval=interval, windows=w, span=span
        )
        results.append(_store(conn, store, opts, dataset_id=f"live.candles.{base}.{interval}.{opts.date}",
                              kind="candles", frame=frame, parts=parts, sort_by=["open_time"],
                              time_column="open_time", timeframe=interval, checked_at=checked_at, extra_checks=[frames_check]))  # fmt: skip

    book_parts = discover(opts.book_dir, opts.symbol, opts.date)
    selected, skipped = _select(book_parts, opts, now)
    book_files = [f for p in selected for f in p.files]
    depth_dirs = sorted(opts.raw_dir.glob(f"{sym}@depth*"))
    depth: StreamInput | None = None
    if depth_dirs:
        depth, depth_skipped = _load_stream(opts.raw_dir, depth_dirs[0].name, opts, now)
        skipped = [*skipped, *depth_skipped]
    if book_files or (depth is not None and depth.files):
        streams = [depth_dirs[0].name] if depth_dirs else []
        w = collector_windows(events, opts.symbol, streams)
        hours = [*selected, *(depth.partitions if depth else [])]
        span = session_span(events, opts.symbol, hours)
        frame, parts = compact_book(book_files, skipped, depth, opts=opts, windows=w, span=span)
        results.append(_store(conn, store, opts, dataset_id=f"live.order_book_snapshots.{base}.{opts.date}",
                              kind="order_book_snapshots", frame=frame, parts=parts,
                              sort_by=["receive_time", "snapshot_id"], time_column="receive_time", timeframe=None,
                              checked_at=checked_at, extra_checks=[frames_check]))  # fmt: skip
    return results


__all__ = [
    "CompactionOptions",
    "DatasetResult",
    "Window",
    "agg_trade_row",
    "collector_windows",
    "compact_day",
    "depth_sequence_gaps",
    "kline_row",
]
