"""Historical regime store (Engine 04, module 6) and ``MarketRegime`` contract publication.

* ``regime_models``: immutable model registry; re-registering ``model_id@version`` with different
  parameters raises :class:`RegimeConflictError` (bump the version instead).
* ``regime_observations`` / ``regime_transitions``: append-only. Writes are idempotent: an
  identical row is a no-op; a row whose content differs from the stored one (same instrument,
  timeframe, model, version and ``feature_timestamp``) raises :class:`RegimeConflictError` -
  history is never silently rewritten. The content hash covers only what is derived from the
  candle history (labels, trend/volatility/momentum states, confidence, core features).
  Provenance (run id, classified_at, dataset versions) and optional measurements that may arrive
  late (liquidity, funding, open interest) are excluded: re-running on a newer dataset version
  that only *appends* data is a no-op for existing rows, which keep the values known when they
  were first classified (point-in-time record, never back-filled).
* ``MarketRegime`` contracts (``contract_records``) are published once per observation, keyed by
  the deterministic ``regime_id``; already-published ids are skipped.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

import polars as pl
import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.hashing import deterministic_id, sha256_json
from quantlab.common.provenance import code_commit, provenance
from quantlab.common.timeutils import ensure_utc, to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.market_regime_schema import MarketRegime
from quantlab.market.instruments import parse_instrument_id
from quantlab.regime.features import (
    CORE_FEATURES,
    FEATURE_COLUMNS,
    FEATURE_UNITS,
    FUNDING,
    feature_ref,
)
from quantlab.regime.labels import ModelSpec
from quantlab.regime.transitions import detect_transitions

PRODUCER = "engine04.regime"
PRODUCER_VERSION = "1.0.0"

# Fields that are a pure function of the candle history (+ model). Only these are covered by
# the idempotency hash: optional measurements (liquidity, derivatives) may legitimately arrive
# later (monthly funding archive, daily bookDepth files); stored rows keep the values known when
# they were first classified and are not rewritten.
_CORE_FIELDS = (
    "regime_label",
    "raw_label",
    "trend_state",
    "volatility_state",
    "momentum_state",
    "confidence_calibrated",
    "in_warmup",
)


class RegimeConflictError(RuntimeError):
    """Stored regime data differs from newly computed data for the same key."""


def regime_id(
    instrument_id: str, timeframe: str, model: ModelSpec, feature_timestamp: datetime
) -> str:
    return deterministic_id(
        "regime",
        instrument_id,
        timeframe,
        model.model_id,
        model.model_version,
        to_iso_z(feature_timestamp),
    )


def _num(x: Any) -> float | None:
    if x is None:
        return None
    v = float(x)
    return v if math.isfinite(v) else None


def _round(x: float | None, digits: int = 12) -> float | None:
    return None if x is None else round(x, digits)


def _content(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "confidence": _round(_num(row["confidence"])),
        "features": {c: _round(_num(row[c])) for c in FEATURE_COLUMNS},
    }


def content_hash(row: dict[str, Any]) -> str:
    """Idempotency hash over the candle-derived content of a row (see ``_CORE_FIELDS``)."""
    body: dict[str, Any] = {k: row[k] for k in _CORE_FIELDS}
    body["confidence"] = _round(_num(row["confidence"]))
    body["features"] = {c: _round(_num(row[c])) for c in CORE_FEATURES}
    return sha256_json(body)


# -- models ------------------------------------------------------------------------------------
def register_model(
    conn: psycopg.Connection[Any], model: ModelSpec, feature_refs: list[str]
) -> bool:
    """Insert ``model`` into ``regime_models``. Returns True if newly registered."""
    row = conn.execute(
        """INSERT INTO regime_models (model_id, model_version, model_type, params, params_hash,
               feature_refs, description, code_commit)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (model_id, model_version) DO NOTHING RETURNING model_id""",
        (
            model.model_id,
            model.model_version,
            model.model_type,
            Jsonb(model.params),
            model.params_hash,
            Jsonb(feature_refs),
            model.description,
            code_commit(),
        ),
    ).fetchone()
    if row is not None:
        return True
    existing = conn.execute(
        "SELECT params_hash, model_type FROM regime_models WHERE model_id=%s AND model_version=%s",
        (model.model_id, model.model_version),
    ).fetchone()
    assert existing is not None
    if existing["params_hash"] != model.params_hash or existing["model_type"] != model.model_type:
        raise RegimeConflictError(
            f"model {model.model_id}@{model.model_version} already registered with different "
            "parameters; bump model_version"
        )
    return False


def list_models(conn: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT model_id, model_version, model_type, params_hash, description, created_at
           FROM regime_models ORDER BY model_id, model_version"""
    ).fetchall()
    return [dict(r) for r in rows]


# -- observations ------------------------------------------------------------------------------
def store_observations(
    conn: psycopg.Connection[Any],
    frame: pl.DataFrame,
    *,
    instrument_id: str,
    timeframe: str,
    model: ModelSpec,
    run_id: str,
    classified_at: datetime,
) -> int:
    """Idempotently store classification rows. Returns the number of new rows."""
    if frame.height == 0:
        return 0
    records: list[tuple[Any, ...]] = []
    hashes: dict[datetime, str] = {}
    for r in frame.iter_rows(named=True):
        content = _content(r)
        digest = content_hash(r)
        ts = r["close_time"]
        hashes[ts] = digest
        records.append(
            (
                instrument_id,
                timeframe,
                model.model_id,
                model.model_version,
                ts,
                r["open_time"],
                regime_id(instrument_id, timeframe, model, ts),
                r["regime_label"],
                r["raw_label"],
                r["trend_state"],
                r["volatility_state"],
                r["momentum_state"],
                r["liquidity_state"],
                content["features"]["funding_rate_zscore"],
                content["features"]["open_interest_change_pct"],
                r["derivatives_status"],
                content["confidence"],
                bool(r["confidence_calibrated"]),
                bool(r["in_warmup"]),
                Jsonb(content["features"]),
                digest,
                run_id,
                ensure_utc(classified_at),
            )
        )
    conn.execute(
        """CREATE TEMP TABLE IF NOT EXISTS _regime_obs_stage
           (LIKE regime_observations INCLUDING DEFAULTS) ON COMMIT DROP"""
    )
    conn.execute("TRUNCATE _regime_obs_stage")
    cols = (
        "instrument_id, timeframe, model_id, model_version, feature_timestamp, open_time, regime_id, "
        "regime_label, raw_label, trend_state, volatility_state, momentum_state, liquidity_state, "
        "funding_rate_zscore, open_interest_change_pct, derivatives_status, confidence, "
        "confidence_calibrated, in_warmup, features, content_hash, run_id, classified_at"
    )
    with conn.cursor() as cur, cur.copy(f"COPY _regime_obs_stage ({cols}) FROM STDIN") as copy:
        for rec in records:
            copy.write_row(rec)
    inserted = conn.execute(
        f"""INSERT INTO regime_observations ({cols})
            SELECT {cols} FROM _regime_obs_stage
            ON CONFLICT (instrument_id, timeframe, model_id, model_version, feature_timestamp)
            DO NOTHING RETURNING feature_timestamp"""
    ).fetchall()
    mismatch = conn.execute(
        """SELECT o.feature_timestamp FROM regime_observations o
           JOIN _regime_obs_stage s USING (instrument_id, timeframe, model_id, model_version,
                                           feature_timestamp)
           WHERE o.content_hash <> s.content_hash ORDER BY 1 LIMIT 5"""
    ).fetchall()
    if mismatch:
        times = [to_iso_z(m["feature_timestamp"]) for m in mismatch]
        raise RegimeConflictError(
            f"{model.model_id}@{model.model_version} {instrument_id} {timeframe}: stored "
            f"observations differ from recomputed ones at {times} (history is immutable; check "
            "for revised input data or bump the model version)"
        )
    return len(inserted)


def store_transitions(
    conn: psycopg.Connection[Any],
    frame: pl.DataFrame,
    *,
    instrument_id: str,
    timeframe: str,
    model: ModelSpec,
    run_id: str,
    start: datetime | None = None,
) -> int:
    """Detect transitions on ``frame`` (full history) and store those at/after ``start``."""
    tr = detect_transitions(frame, timeframe)
    if start is not None:
        tr = tr.filter(pl.col("transition_time") > ensure_utc(start))
    new = 0
    for r in tr.iter_rows(named=True):
        row = conn.execute(
            """INSERT INTO regime_transitions (instrument_id, timeframe, model_id, model_version,
                   transition_time, from_label, to_label, previous_started_at,
                   previous_dwell_bars, gap_bars, confidence, run_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (instrument_id, timeframe, model_id, model_version, transition_time)
               DO NOTHING RETURNING transition_time""",
            (
                instrument_id,
                timeframe,
                model.model_id,
                model.model_version,
                r["transition_time"],
                r["from_label"],
                r["to_label"],
                r["previous_started_at"],
                r["previous_dwell_bars"],
                r["gap_bars"],
                _round(_num(r["confidence"])),
                run_id,
            ),
        ).fetchone()
        if row is not None:
            new += 1
            continue
        old = conn.execute(
            """SELECT from_label, to_label, previous_started_at, previous_dwell_bars
               FROM regime_transitions WHERE instrument_id=%s AND timeframe=%s AND model_id=%s
               AND model_version=%s AND transition_time=%s""",
            (instrument_id, timeframe, model.model_id, model.model_version, r["transition_time"]),
        ).fetchone()
        assert old is not None
        if (
            old["from_label"],
            old["to_label"],
            old["previous_started_at"],
            old["previous_dwell_bars"],
        ) != (
            r["from_label"],
            r["to_label"],
            r["previous_started_at"],
            r["previous_dwell_bars"],
        ):
            raise RegimeConflictError(
                f"transition at {r['transition_time']} differs from stored one"
            )
    return new


# -- contracts ---------------------------------------------------------------------------------
def build_contract(
    row: dict[str, Any],
    *,
    instrument_id: str,
    timeframe: str,
    model: ModelSpec,
    sources: list[dict[str, Any]],
    classified_at: datetime,
) -> MarketRegime:
    """``MarketRegime`` for one classification row (validated against the canonical schema)."""
    ts: datetime = row["close_time"]
    features = []
    for c in FEATURE_COLUMNS:
        v = _num(row[c])
        status = "unavailable" if v is None else ("observed" if c == FUNDING else "derived")
        features.append(
            {
                "name": c,
                "value": v,
                "unit": FEATURE_UNITS[c],
                "status": status,
                "feature_ref": feature_ref(c),
                "observed_at": to_iso_z(ts),
            }
        )
    fz, oi = _num(row["funding_rate_zscore"]), _num(row["open_interest_change_pct"])
    payload = {
        "schema_version": "1.0.0",
        "regime_id": regime_id(instrument_id, timeframe, model, ts),
        "instrument": parse_instrument_id(instrument_id).ref(),
        "timeframe": timeframe,
        "feature_timestamp": to_iso_z(ts),
        "classified_at": to_iso_z(classified_at),
        "regime_label": row["regime_label"],
        "trend_state": row["trend_state"],
        "volatility_state": row["volatility_state"],
        "momentum_state": row["momentum_state"],
        "liquidity_state": row["liquidity_state"],
        "derivatives_positioning": {
            "funding_rate_zscore": fz,
            "open_interest_change_pct": oi,
            "status": "unavailable" if fz is None and oi is None else "derived",
        },
        "confidence": _num(row["confidence"]),
        "confidence_calibrated": bool(row["confidence_calibrated"]),
        "model": model.ref(),
        "features": features,
        "provenance": provenance(
            PRODUCER,
            PRODUCER_VERSION,
            sources=sources,
            created_at=classified_at,
            notes=(
                f"params_hash={model.params_hash}; confidence is "
                + (
                    "a posterior probability"
                    if model.model_type in ("gmm", "hmm")
                    else "a distance/margin score"
                )
                + " and NOT calibrated"
                + ("; in warm-up" if row["in_warmup"] else "")
            ),
        ),
    }
    return from_payload(MarketRegime, payload)


def publish_contracts(
    conn: psycopg.Connection[Any],
    frame: pl.DataFrame,
    *,
    instrument_id: str,
    timeframe: str,
    model: ModelSpec,
    sources: list[dict[str, Any]],
    classified_at: datetime,
) -> int:
    """Publish one ``MarketRegime`` per row not yet published. Returns the number published."""
    if frame.height == 0:
        return 0
    ids = [regime_id(instrument_id, timeframe, model, t) for t in frame["close_time"].to_list()]
    existing = {
        r["record_key"]
        for r in conn.execute(
            "SELECT record_key FROM contract_records WHERE contract_type='MarketRegime' AND record_key = ANY(%s)",
            (ids,),
        ).fetchall()
    }
    n = 0
    for rid, row in zip(ids, frame.iter_rows(named=True), strict=True):
        if rid in existing:
            continue
        contract = build_contract(
            row,
            instrument_id=instrument_id,
            timeframe=timeframe,
            model=model,
            sources=sources,
            classified_at=classified_at,
        )
        contract_store.publish(conn, contract)
        n += 1
    return n


# -- runs --------------------------------------------------------------------------------------
def record_run(
    conn: psycopg.Connection[Any],
    *,
    run_id: str,
    model: ModelSpec,
    instrument_id: str,
    timeframe: str,
    context_timeframe: str,
    start: datetime,
    end: datetime,
    status: str,
    started_at: datetime,
    finished_at: datetime,
    counts: dict[str, int] | None = None,
    sources: list[dict[str, Any]] | None = None,
    summary: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    c = counts or {}
    conn.execute(
        """INSERT INTO regime_runs (run_id, model_id, model_version, instrument_id, timeframe,
               context_timeframe, time_start, time_end, status, observations, observations_new,
               transitions_new, contracts_new, dataset_refs, summary, error, code_commit,
               started_at, finished_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            run_id,
            model.model_id,
            model.model_version,
            instrument_id,
            timeframe,
            context_timeframe,
            ensure_utc(start),
            ensure_utc(end),
            status,
            c.get("observations", 0),
            c.get("observations_new", 0),
            c.get("transitions_new", 0),
            c.get("contracts_new", 0),
            Jsonb(sources or []),
            Jsonb(summary or {}),
            error,
            code_commit(),
            ensure_utc(started_at),
            ensure_utc(finished_at),
        ),
    )


# -- reads -------------------------------------------------------------------------------------
OBS_COLUMNS = (
    "feature_timestamp, open_time, model_id, model_version, regime_id, regime_label, raw_label, "
    "trend_state, volatility_state, momentum_state, liquidity_state, derivatives_status, "
    "confidence, confidence_calibrated, in_warmup, features"
)


def _resolve_version(
    conn: psycopg.Connection[Any], model_id: str, model_version: str | None
) -> str | None:
    if model_version is not None:
        return model_version
    row = conn.execute(
        """SELECT model_version FROM regime_models WHERE model_id=%s
           ORDER BY string_to_array(model_version, '.')::int[] DESC LIMIT 1""",
        (model_id,),
    ).fetchone()
    return None if row is None else str(row["model_version"])


def load_observations(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    instrument_id: str,
    timeframe: str,
    model_id: str = "regime_rules",
    model_version: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    *,
    as_of: datetime | None = None,
) -> pl.DataFrame:
    """Stored regime observations (latest model version unless pinned), sorted by time.

    ``start``/``end`` filter ``open_time`` half-open; ``as_of`` keeps rows whose
    ``feature_timestamp <= as_of`` (what was knowable at ``as_of``). Columns: ``close_time``
    (= feature_timestamp), ``open_time``, label/state columns, ``confidence``, derivatives
    values and one column per feature.
    """
    version = _resolve_version(conn, model_id, model_version)
    if version is None:
        return pl.DataFrame()
    q = f"SELECT {OBS_COLUMNS} FROM regime_observations WHERE instrument_id=%s AND timeframe=%s AND model_id=%s AND model_version=%s"
    params: list[Any] = [instrument_id, timeframe, model_id, version]
    if start is not None:
        q += " AND open_time >= %s"
        params.append(ensure_utc(start))
    if end is not None:
        q += " AND open_time < %s"
        params.append(ensure_utc(end))
    if as_of is not None:
        q += " AND feature_timestamp <= %s"
        params.append(ensure_utc(as_of))
    rows = conn.execute(q + " ORDER BY feature_timestamp", params).fetchall()
    if not rows:
        return pl.DataFrame()
    feats = [r.pop("features") for r in rows]
    frame = pl.DataFrame(rows, infer_schema_length=None).rename({"feature_timestamp": "close_time"})
    fcols = pl.DataFrame(
        {c: [f.get(c) for f in feats] for c in FEATURE_COLUMNS},
        schema=dict.fromkeys(FEATURE_COLUMNS, pl.Float64),
    )
    frame = pl.concat([frame, fcols], how="horizontal")
    return frame.with_columns(
        pl.col("close_time").dt.convert_time_zone("UTC").cast(pl.Datetime("us", "UTC")),
        pl.col("open_time").dt.convert_time_zone("UTC").cast(pl.Datetime("us", "UTC")),
    )


def load_transitions(
    conn: psycopg.Connection[Any],
    instrument_id: str,
    timeframe: str,
    model_id: str = "regime_rules",
    model_version: str | None = None,
) -> pl.DataFrame:
    version = _resolve_version(conn, model_id, model_version)
    rows = conn.execute(
        """SELECT transition_time, from_label, to_label, previous_started_at, previous_dwell_bars,
                  gap_bars, confidence FROM regime_transitions
           WHERE instrument_id=%s AND timeframe=%s AND model_id=%s AND model_version=%s
           ORDER BY transition_time""",
        (instrument_id, timeframe, model_id, version),
    ).fetchall()
    return pl.DataFrame(rows) if rows else pl.DataFrame()


def latest_regime(
    conn: psycopg.Connection[Any],
    instrument_id: str,
    timeframe: str = "1h",
    model_id: str = "regime_rules",
    model_version: str | None = None,
    *,
    as_of: datetime | None = None,
) -> MarketRegime | None:
    """Latest published ``MarketRegime`` (``feature_timestamp <= as_of`` if given)."""
    version = _resolve_version(conn, model_id, model_version)
    if version is None:
        return None
    q = """SELECT regime_id FROM regime_observations WHERE instrument_id=%s AND timeframe=%s
           AND model_id=%s AND model_version=%s"""
    params: list[Any] = [instrument_id, timeframe, model_id, version]
    if as_of is not None:
        q += " AND feature_timestamp <= %s"
        params.append(ensure_utc(as_of))
    row = conn.execute(q + " ORDER BY feature_timestamp DESC LIMIT 1", params).fetchone()
    if row is None:
        return None
    return contract_store.get(conn, MarketRegime, str(row["regime_id"]))
