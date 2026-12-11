"""Data quality monitor: produces and persists ``DataQualityReport`` records.

Checks (each reported with status pass/warn/fail, severity, count and examples):

* ``missing_intervals``  - expected grid points absent in ``[start, end)`` (gaps listed).
  warn if any are missing, fail above ``missing_fail_ratio`` (default 5 %). Never filled.
* ``duplicates`` / ``out_of_order`` - in the *stored* series (must be 0 -> else fail).
* ``source_duplicates`` / ``source_out_of_order`` / ``malformed_rows`` / ``source_conflicts`` /
  ``unclosed_dropped`` - observed in the received batch during ingestion (deduplicated, sorted,
  rejected or first-write-wins; reported, never hidden).
* ``ohlc_consistency`` - ``high >= max(open, close)``, ``low <= min(open, close)``, prices > 0.
* ``outliers`` - robust z-score of log changes vs the trailing ``outlier_window`` values
  (median / IQR, excluding the current value); flagged, never removed.
* ``stale_feed`` - ``now - last observation end > stale_after``.
* ``timestamp_drift`` - max deviation (ms) of exchange timestamps from their nominal grid /
  candle boundary, or of the exchange clock from ours when measured.
* ``api_errors`` - adapter errors during the job (retried ones are info, final ones warn).
* ``resample_consistency`` - native coarse candles vs resampled fine candles (4h vs 1h).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import polars as pl
import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.datasets import StoredDataset
from quantlab.common.hashing import new_id
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import ensure_utc, interval_delta, to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.data_quality_report_schema import DataQualityReport
from quantlab.market.adapters.http import ApiError
from quantlab.market.candles import UTC_US, BatchStats, to_us
from quantlab.market.instruments import PRODUCER_VERSION, Instrument

_RANK = {"pass": 0, "warn": 1, "fail": 2}
_SEVERITY = {"pass": "info", "warn": "warning", "fail": "error"}


@dataclass
class Check:
    check: str
    status: str
    observed_count: int
    details: str | None = None
    examples: list[str] = field(default_factory=list)
    severity: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "status": self.status,
            "severity": self.severity or _SEVERITY[self.status],
            "observed_count": int(self.observed_count),
            "details": self.details,
            "examples": [str(e) for e in self.examples[:10]],
        }


@dataclass(frozen=True)
class QualityConfig:
    missing_fail_ratio: float = 0.05
    malformed_fail_ratio: float = 0.01
    outlier_z: float = 10.0
    outlier_window: int = 720
    outlier_warn_ratio: float = 0.01  # flagged outliers above this share of rows -> warn
    drift_tolerance_ms: int = 1000


def grid_missing(
    times: pl.Series, start: datetime, end: datetime, step: timedelta, anchor_us: int = 0
) -> tuple[int, list[tuple[datetime, datetime]]]:
    """(expected count, gaps) for a regular grid ``anchor + k*step`` within ``[start, end)``."""
    step_us = int(step.total_seconds() * 1_000_000)
    s, e = to_us(start), to_us(end)
    first = anchor_us + -(-(s - anchor_us) // step_us) * step_us
    if first >= e:
        return 0, []
    grid = np.arange(first, e, step_us, dtype=np.int64)
    present = np.unique(times.cast(UTC_US).cast(pl.Int64).drop_nulls().to_numpy())
    missing = grid[~np.isin(grid, present)]
    gaps: list[tuple[datetime, datetime]] = []
    if missing.size:
        breaks = np.where(np.diff(missing) != step_us)[0]
        starts = np.concatenate(([missing[0]], missing[breaks + 1]))
        ends = np.concatenate((missing[breaks], [missing[-1]])) + step_us
        conv = pl.Series(np.concatenate((starts, ends))).cast(UTC_US).to_list()
        n = starts.size
        gaps = list(zip(conv[:n], conv[n:], strict=True))
    return int(grid.size), gaps


def robust_outliers(
    values: pl.Series, times: pl.Series, *, window: int, z: float
) -> tuple[int, list[str]]:
    """Robust z of log changes vs the trailing ``window`` changes (current value excluded).

    ``z_t = |x_t - median(x_{t-w..t-1})| / (IQR(x_{t-w..t-1}) / 1.349)``; needs at least
    ``max(w/4, 20)`` past values. Point-in-time (no future data) and O(n) via rolling quantiles.
    """
    v = values.cast(pl.Float64).to_numpy()
    if v.size < 3:
        return 0, []
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.diff(np.log(v))
    r = np.where(np.isfinite(r), r, np.nan)
    series = pl.Series(r, nan_to_null=True)
    past = series.shift(1)
    min_samples = max(window // 4, 20)
    med = past.rolling_median(window, min_samples=min_samples)
    q75 = past.rolling_quantile(0.75, "linear", window, min_samples=min_samples)
    q25 = past.rolling_quantile(0.25, "linear", window, min_samples=min_samples)
    scale = (q75 - q25) / 1.349
    score = ((series - med).abs() / scale).fill_null(np.nan).to_numpy()
    with np.errstate(invalid="ignore"):
        flags = np.where(np.isfinite(score) & (score > z))[0]
    t = times.to_list()[1:]
    examples = [
        f"{to_iso_z(t[i])}: log_change={r[i]:.6f} robust_z={score[i]:.1f}" for i in flags[:10]
    ]
    return int(flags.size), examples


def outlier_status(n: int, rows: int, cfg: QualityConfig) -> str:
    """Outliers are flagged (count + examples) but only *warn* when unusually frequent."""
    return "warn" if n and _ratio(n, rows) > cfg.outlier_warn_ratio else "pass"


def _ratio(n: int, d: int | None) -> float:
    return n / d if d else 0.0


def missing_check(
    expected: int, gaps: list[tuple[datetime, datetime]], step: timedelta, cfg: QualityConfig
) -> tuple[Check, int]:
    missing = sum(int((b - a) / step) for a, b in gaps)
    status = "pass"
    if missing:
        status = "fail" if _ratio(missing, expected) > cfg.missing_fail_ratio else "warn"
    examples = [f"[{to_iso_z(a)}, {to_iso_z(b)})" for a, b in gaps[:10]]
    details = f"{missing} of {expected} expected intervals missing in {len(gaps)} gap(s)"
    return Check("missing_intervals", status, missing, details, examples), missing


def batch_checks(batch: BatchStats | None, cfg: QualityConfig) -> list[Check]:
    if batch is None:
        return []
    mal_status = "pass"
    if batch.malformed:
        mal_status = (
            "fail"
            if _ratio(batch.malformed, batch.rows_received) > cfg.malformed_fail_ratio
            else "warn"
        )
    return [
        Check(
            "malformed_rows",
            mal_status,
            batch.malformed,
            f"rejected rows by reason: {batch.malformed_by_reason}" if batch.malformed else None,
            batch.malformed_examples,
        ),
        Check(
            "source_duplicates",
            "warn" if batch.duplicate_conflicts else "pass",
            batch.duplicates,
            f"{batch.duplicates} duplicate rows received ({batch.duplicate_conflicts} with "
            "conflicting values); first occurrence kept",
            severity="warning" if batch.duplicates else "info",
        ),
        Check(
            "source_out_of_order",
            "pass",
            batch.out_of_order,
            f"{batch.out_of_order} rows received out of order; re-sorted on ingestion",
            severity="warning" if batch.out_of_order else "info",
        ),
        Check(
            "unclosed_dropped",
            "pass",
            batch.unclosed_dropped,
            "unclosed candles received and discarded (never stored as final)",
        ),
    ]


def api_error_check(errors: list[ApiError]) -> Check:
    final = [e for e in errors if not e.retried]
    status = "warn" if final else "pass"
    examples = [f"{e.status_code} {e.url}: {e.error[:80]}" for e in (final or errors)[:10]]
    return Check(
        "api_errors",
        status,
        len(errors),
        f"{len(errors)} adapter errors ({len(final)} final, {len(errors) - len(final)} retried)",
        examples,
        severity="warning" if final else "info",
    )


def stored_order_checks(
    frame: pl.DataFrame, key: list[str], time_col: str
) -> tuple[list[Check], int]:
    dups = frame.height - frame.unique(subset=key).height
    ooo = 0
    if frame.height > 1:
        t = frame[time_col].cast(pl.Int64)
        ooo = int((t.diff() < 0).sum())
    return [
        Check(
            "duplicates", "fail" if dups else "pass", dups, f"duplicate keys {key} in stored series"
        ),
        Check("out_of_order", "fail" if ooo else "pass", ooo, "stored series must be sorted"),
    ], dups


def ohlc_check(frame: pl.DataFrame, prices_positive: bool = True) -> Check:
    bad = frame.filter(
        (pl.col("high") < pl.max_horizontal("open", "close"))
        | (pl.col("low") > pl.min_horizontal("open", "close"))
        | (pl.lit(prices_positive) & (pl.min_horizontal("open", "high", "low", "close") <= 0))
    )
    return Check(
        "ohlc_consistency",
        "fail" if bad.height else "pass",
        bad.height,
        "high >= max(open, close), low <= min(open, close), prices > 0",
        [to_iso_z(t) for t in bad["open_time"].head(10).to_list()],
    )


def stale_check(last_end: datetime | None, now: datetime, stale_after: timedelta | None) -> Check:
    if stale_after is None:
        return Check("stale_feed", "pass", 0, "staleness not evaluated for this range")
    if last_end is None:
        return Check("stale_feed", "warn", 1, "no observations at all")
    lag = ensure_utc(now) - last_end
    stale = lag > stale_after
    return Check(
        "stale_feed",
        "warn" if stale else "pass",
        1 if stale else 0,
        f"last observation ends {to_iso_z(last_end)}; lag {lag} vs allowed {stale_after}",
    )


def drift_check(drift_ms: int | None, cfg: QualityConfig, what: str) -> Check:
    if drift_ms is None:
        return Check("timestamp_drift", "pass", 0, f"not measured ({what})")
    bad = drift_ms > cfg.drift_tolerance_ms
    return Check(
        "timestamp_drift",
        "warn" if bad else "pass",
        1 if bad else 0,
        f"max drift {drift_ms} ms ({what}); tolerance {cfg.drift_tolerance_ms} ms",
    )


def overall_status(checks: list[Check]) -> str:
    return max((c.status for c in checks), key=lambda s: _RANK[s], default="pass")


@dataclass
class ReportInputs:
    instrument: Instrument
    dataset_kind: str
    timeframe: str | None
    start: datetime
    end: datetime
    now: datetime
    observed_rows: int
    expected_rows: int | None
    gaps: list[tuple[datetime, datetime]]
    checks: list[Check]
    duplicate_count: int
    missing_count: int
    outlier_count: int
    malformed_count: int
    stale: bool
    max_drift_ms: int | None
    dataset: StoredDataset | None
    sources: list[dict[str, Any]] = field(default_factory=list)


def build_report(inp: ReportInputs, producer: str = "engine01.market.quality") -> DataQualityReport:
    payload = {
        "schema_version": "1.0.0",
        "report_id": new_id("dqr"),
        "instrument": inp.instrument.ref(),
        "dataset_kind": inp.dataset_kind,
        "timeframe": inp.timeframe,
        "time_range": {"start": to_iso_z(inp.start), "end": to_iso_z(inp.end)},
        "checked_at": to_iso_z(inp.now),
        "status": overall_status(inp.checks),
        "checks": [c.payload() for c in inp.checks],
        "gaps": [{"start": to_iso_z(a), "end": to_iso_z(b)} for a, b in inp.gaps[:500]],
        "expected_rows": inp.expected_rows,
        "observed_rows": inp.observed_rows,
        "duplicate_count": inp.duplicate_count,
        "missing_count": inp.missing_count,
        "outlier_count": inp.outlier_count,
        "malformed_count": inp.malformed_count,
        "stale": inp.stale,
        "max_timestamp_drift_ms": inp.max_drift_ms,
        "dataset": inp.dataset.ref() if inp.dataset else None,
        "provenance": provenance(producer, PRODUCER_VERSION, sources=inp.sources),
    }
    return from_payload(DataQualityReport, payload)


def assess_candles(
    frame: pl.DataFrame,
    *,
    instrument: Instrument,
    timeframe: str,
    start: datetime,
    end: datetime,
    now: datetime,
    stale_after: timedelta | None = None,
    batch: BatchStats | None = None,
    api_errors: list[ApiError] | None = None,
    dataset: StoredDataset | None = None,
    resample_mismatches: pl.DataFrame | None = None,
    conflicts: int = 0,
    clock_drift_ms: int | None = None,
    cfg: QualityConfig | None = None,
    prices_positive: bool = True,
    dataset_kind: str = "candles",
) -> DataQualityReport:
    """Quality report for a canonical candle series restricted to ``[start, end)``.

    ``prices_positive=False`` (premium index) skips the positivity part of the OHLC check;
    outliers use log returns and are therefore only meaningful for positive prices.
    """
    cfg = cfg or QualityConfig()
    step = interval_delta(timeframe)
    s, e = ensure_utc(start), ensure_utc(end)
    window = frame.filter((pl.col("open_time") >= s) & (pl.col("open_time") < e))
    expected, gaps = grid_missing(window["open_time"], s, e, step)
    checks: list[Check] = []
    miss, missing = missing_check(expected, gaps, step, cfg)
    checks.append(miss)
    order_checks, dups = stored_order_checks(window, ["open_time"], "open_time")
    checks += order_checks
    checks.append(ohlc_check(window, prices_positive))
    n_out, out_ex = robust_outliers(
        window["close"], window["open_time"], window=cfg.outlier_window, z=cfg.outlier_z
    )
    checks.append(
        Check(
            "outliers",
            outlier_status(n_out, window.height, cfg),
            n_out,
            f"robust z > {cfg.outlier_z} on close log returns vs trailing {cfg.outlier_window}"
            " (flagged, not removed)",
            out_ex,
        )
    )
    last_end = window["close_time"].max() if window.height else None
    stale = stale_check(last_end if isinstance(last_end, datetime) else None, now, stale_after)
    checks.append(stale)
    drifts = [
        d for d in (batch.max_boundary_drift_ms if batch else None, clock_drift_ms) if d is not None
    ]
    max_drift = max(drifts) if drifts else None
    checks.append(drift_check(max_drift, cfg, "candle close-time boundary / exchange clock"))
    checks += batch_checks(batch, cfg)
    checks.append(
        Check(
            "source_conflicts",
            "warn" if conflicts else "pass",
            conflicts,
            "incoming rows differing from already-stored rows (stored rows kept)",
        )
    )
    if api_errors is not None:
        checks.append(api_error_check(api_errors))
    if resample_mismatches is not None:
        n = resample_mismatches.height
        checks.append(
            Check(
                "resample_consistency",
                "warn" if n else "pass",
                n,
                "native candles vs candles resampled from the finer interval",
                [
                    f"{to_iso_z(r['open_time'])}: {','.join(r['mismatch'])}"
                    for r in resample_mismatches.head(10).iter_rows(named=True)
                ],
            )
        )
    return build_report(
        ReportInputs(
            instrument=instrument,
            dataset_kind=dataset_kind,
            timeframe=timeframe,
            start=s,
            end=e,
            now=now,
            observed_rows=window.height,
            expected_rows=expected,
            gaps=gaps,
            checks=checks,
            duplicate_count=dups,
            missing_count=missing,
            outlier_count=n_out,
            malformed_count=batch.malformed if batch else 0,
            stale=stale.status != "pass",
            max_drift_ms=max_drift,
            dataset=dataset,
        )
    )


def assess_series(
    frame: pl.DataFrame,
    *,
    instrument: Instrument,
    dataset_kind: str,
    time_column: str,
    key: list[str],
    start: datetime,
    end: datetime,
    now: datetime,
    step: timedelta | None,
    anchor_us: int = 0,
    value_column: str | None = None,
    stale_after: timedelta | None = None,
    batch: BatchStats | None = None,
    api_errors: list[ApiError] | None = None,
    dataset: StoredDataset | None = None,
    drift_ms: int | None = None,
    drift_what: str = "exchange timestamp vs nominal grid",
    conflicts: int = 0,
    timeframe: str | None = None,
    extra_checks: list[Check] | None = None,
    cfg: QualityConfig | None = None,
) -> DataQualityReport:
    """Quality report for a point-in-time series (funding, open interest, ...)."""
    cfg = cfg or QualityConfig()
    s, e = ensure_utc(start), ensure_utc(end)
    window = frame.filter((pl.col(time_column) >= s) & (pl.col(time_column) < e))
    checks: list[Check] = []
    expected: int | None = None
    gaps: list[tuple[datetime, datetime]] = []
    missing = 0
    if step is not None:
        expected, gaps = grid_missing(window[time_column], s, e, step, anchor_us)
        miss, missing = missing_check(expected, gaps, step, cfg)
        checks.append(miss)
    order_checks, dups = stored_order_checks(window, key, time_column)
    checks += order_checks
    n_out = 0
    if value_column is not None:
        n_out, out_ex = robust_outliers(
            window[value_column], window[time_column], window=cfg.outlier_window, z=cfg.outlier_z
        )
        checks.append(
            Check(
                "outliers",
                outlier_status(n_out, window.height, cfg),
                n_out,
                f"robust z > {cfg.outlier_z} on log changes of {value_column} (flagged only)",
                out_ex,
            )
        )
    last = window[time_column].max() if window.height else None
    stale = stale_check(last if isinstance(last, datetime) else None, now, stale_after)
    checks.append(stale)
    checks.append(drift_check(drift_ms, cfg, drift_what))
    checks += batch_checks(batch, cfg)
    checks.append(
        Check(
            "source_conflicts",
            "warn" if conflicts else "pass",
            conflicts,
            "incoming rows differing from already-stored rows (stored rows kept)",
        )
    )
    if api_errors is not None:
        checks.append(api_error_check(api_errors))
    checks += extra_checks or []
    return build_report(
        ReportInputs(
            instrument=instrument,
            dataset_kind=dataset_kind,
            timeframe=timeframe,
            start=s,
            end=e,
            now=now,
            observed_rows=window.height,
            expected_rows=expected,
            gaps=gaps,
            checks=checks,
            duplicate_count=dups,
            missing_count=missing,
            outlier_count=n_out,
            malformed_count=batch.malformed if batch else 0,
            stale=stale.status != "pass",
            max_drift_ms=drift_ms,
            dataset=dataset,
        )
    )


def persist_report(
    conn: psycopg.Connection[Any],
    report: DataQualityReport,
    *,
    instrument: Instrument,
    job_id: str | None = None,
) -> str:
    """Insert into ``data_quality_reports`` and publish to the contract store."""
    contract_store.publish(conn, report)
    p = report.model_dump(mode="json")
    ds = p["dataset"] or {}
    conn.execute(
        """INSERT INTO data_quality_reports (report_id, instrument_id, dataset_kind, timeframe,
               dataset_id, dataset_version, job_id, status, checked_at, time_start, time_end,
               expected_rows, observed_rows, missing_count, duplicate_count, outlier_count,
               malformed_count, stale, max_timestamp_drift_ms, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            p["report_id"],
            instrument.instrument_id,
            p["dataset_kind"],
            p["timeframe"],
            ds.get("dataset_id"),
            ds.get("dataset_version"),
            job_id,
            p["status"],
            p["checked_at"],
            p["time_range"]["start"],
            p["time_range"]["end"],
            p["expected_rows"],
            p["observed_rows"],
            p["missing_count"],
            p["duplicate_count"],
            p["outlier_count"],
            p["malformed_count"],
            p["stale"],
            p["max_timestamp_drift_ms"],
            Jsonb(p),
        ),
    )
    return str(p["report_id"])


def latest_report(
    conn: psycopg.Connection[Any],
    *,
    instrument_id: str,
    dataset_kind: str,
    timeframe: str | None,
) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT payload FROM data_quality_reports WHERE instrument_id=%s AND dataset_kind=%s
               AND timeframe IS NOT DISTINCT FROM %s ORDER BY checked_at DESC, created_at DESC
               LIMIT 1""",
        (instrument_id, dataset_kind, timeframe),
    ).fetchone()
    return None if row is None else dict(row["payload"])


def finite_or_none(x: float | None) -> float | None:
    return None if x is None or not math.isfinite(x) else float(x)
