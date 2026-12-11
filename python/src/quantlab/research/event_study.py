"""Event study analyzer (point-in-time safe).

Alignment on the *availability* time ``T`` of an event (``EventStudyRequest.event_time``):

* **bar 0** (reaction bar) = the bar containing ``T`` (``open_time <= T < close_time``); an
  event exactly on a bar boundary falls into the bar that opens at ``T``.
* **reference close** = close of bar -1, the last bar closed at or before ``T`` (known
  before the event).
* **first tradable price** = open of bar 1 (the next bar open after the event bar) - the
  first price a system reacting to the information could trade at, even when ``T`` is exactly
  on a boundary (conservative).

Per event and horizon ``h`` (bars):

* ``car_h``      = ln(close_{h-1} / close_{-1})        (bars 0..h-1, includes the reaction)
* ``tradable_h`` = ln(close_{h} / open_{1})            (bars 1..h, from the first tradable open)
* ``pre_drift``  = ln(close_{-1} / close_{-1-pre})     ("priced in before publication?")
* ``volume_change_h`` = ln(mean volume bars 0..h-1 / mean volume bars -pre..-1)
* ``rv_change_h``     = ln(std log-returns bars 0..h-1 / std log-returns bars -pre..-1)

Windows touching a missing bar are excluded (never filled). Abnormal values subtract a baseline
computed from pseudo-event anchors that exclude every real event window:
``unconditional`` (all eligible anchors), ``matched_random_times`` (``n_random`` seeded random
anchors per event), ``same_hour_of_week`` (seeded random anchors at the same bar-of-week).
The primary test per horizon is a one-sample t-test of the abnormal CARs (events assumed
independent; overlapping event windows are reported as a warning); with a single event only
descriptive statistics (percentile of the event within its baseline distribution) are produced.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import numpy.typing as npt
import polars as pl

from quantlab.common.timeutils import ensure_utc, interval_ms, to_iso_z
from quantlab.market.metrics import to_grid
from quantlab.research import stats
from quantlab.research.analysis import MetricRow, apply_correction, test_record
from quantlab.research.stats import Alternative, Correction, FloatArray

BASELINES = ("unconditional", "matched_random_times", "same_hour_of_week")
WINDOW_METRICS = ("car", "tradable", "volume_change", "rv_change")


class EventStudyError(ValueError):
    pass


@dataclass(frozen=True)
class EventStudyConfig:
    pre_bars: int
    horizons: tuple[int, ...]
    baseline: str = "matched_random_times"
    seed: int = 0
    n_random: int = 50
    alpha: float = 0.05
    alternative: Alternative = "two-sided"
    correction: Correction = "holm"
    ci_level: float = 0.95


@dataclass
class EventStudyOutput:
    events: pl.DataFrame
    tests: list[dict[str, Any]] = field(default_factory=list)
    metrics: list[MetricRow] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    sample_size: int = 0


@dataclass(frozen=True)
class _Grid:
    open_us: npt.NDArray[np.int64]
    open_: FloatArray
    close: FloatArray
    volume: FloatArray
    logret: FloatArray
    missing: npt.NDArray[np.bool_]
    step_us: int


def _grid(candles: pl.DataFrame, timeframe: str) -> _Grid:
    g = to_grid(candles, timeframe)
    if g.height == 0:
        raise EventStudyError("no candles")
    close = g["close"].cast(pl.Float64).fill_null(np.nan).to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        logret = np.concatenate([[np.nan], np.log(close[1:] / close[:-1])])
    return _Grid(
        g["open_time"].cast(pl.Int64).to_numpy(),
        g["open"].cast(pl.Float64).fill_null(np.nan).to_numpy(),
        close,
        g["volume"].cast(pl.Float64).fill_null(np.nan).to_numpy(),
        logret,
        g["is_missing"].to_numpy().astype(bool),
        interval_ms(timeframe) * 1000,
    )


def event_bar_index(grid_start_us: int, step_us: int, event_us: int) -> int:
    """Grid index of bar 0 (the bar containing the event time)."""
    return (event_us - grid_start_us) // step_us


def _windows(
    g: _Grid, idx: npt.NDArray[np.int64], pre: int, horizons: tuple[int, ...]
) -> tuple[npt.NDArray[np.bool_], dict[str, FloatArray]]:
    """Vectorised window metrics for bar-0 positions ``idx``; ``valid`` marks complete
    windows (bars ``idx-1-pre .. idx+max(h)`` all present)."""
    n = g.close.size
    hmax = max(horizons)
    lo, hi = idx - 1 - pre, idx + hmax
    inside = (lo >= 0) & (hi < n)
    cm = np.concatenate([[0], np.cumsum(g.missing.astype(np.int64))])
    safe_lo = np.clip(lo, 0, n - 1)
    safe_hi = np.clip(hi, 0, n - 1)
    valid = inside & ((cm[safe_hi + 1] - cm[safe_lo]) == 0)
    i = np.where(valid, idx, pre + 1)  # dummy in-range index for invalid rows
    close, open_ = g.close, g.open_
    vol = np.nan_to_num(g.volume)
    r = np.nan_to_num(g.logret)
    cv = np.concatenate([[0.0], np.cumsum(vol)])
    c1 = np.concatenate([[0.0], np.cumsum(r)])
    c2 = np.concatenate([[0.0], np.cumsum(r * r)])

    def seg_mean(cs: FloatArray, a: npt.NDArray[np.int64], m: int) -> FloatArray:
        out: FloatArray = (cs[a + m] - cs[a]) / m
        return out

    def seg_std(a: npt.NDArray[np.int64], m: int) -> FloatArray:
        if m < 2:
            return np.full(a.size, np.nan)
        s1 = c1[a + m] - c1[a]
        s2 = c2[a + m] - c2[a]
        var = np.clip((s2 - s1 * s1 / m) / (m - 1), 0, None)
        out: FloatArray = np.sqrt(var)
        return out

    i_safe = np.clip(i, pre + 1, n - hmax - 1)
    out: dict[str, FloatArray] = {}
    with np.errstate(divide="ignore", invalid="ignore"):
        out["pre_drift"] = np.log(close[i_safe - 1] / close[i_safe - 1 - pre])
        pre_vol = seg_mean(cv, i_safe - pre, pre)
        pre_rv = seg_std(i_safe - pre, pre)
        for h in horizons:
            out[f"car_{h}"] = np.log(close[i_safe + h - 1] / close[i_safe - 1])
            out[f"tradable_{h}"] = np.log(close[i_safe + h] / open_[i_safe + 1])
            post_vol = seg_mean(cv, i_safe, h)
            out[f"volume_change_{h}"] = np.where(
                (pre_vol > 0) & (post_vol > 0), np.log(post_vol / pre_vol), np.nan
            )
            post_rv = seg_std(i_safe, h)
            out[f"rv_change_{h}"] = np.where(
                (pre_rv > 0) & (post_rv > 0), np.log(post_rv / pre_rv), np.nan
            )
    return valid, {k: np.where(valid, v, np.nan) for k, v in out.items()}


def _bar_of_week(open_us: int, step_us: int) -> int:
    week_us = 7 * 86_400_000_000
    # 1970-01-01 was a Thursday; offset so that 0 = Monday 00:00 UTC
    return int(((open_us + 3 * 86_400_000_000) % week_us) // step_us)


def run_event_study(
    candles: pl.DataFrame,
    timeframe: str,
    event_times: list[datetime],
    cfg: EventStudyConfig,
    event_ids: list[str] | None = None,
) -> EventStudyOutput:
    """Aggregate event study over ``event_times`` (availability times, UTC)."""
    if cfg.baseline not in BASELINES:
        raise EventStudyError(f"unknown event-study baseline {cfg.baseline!r}; {BASELINES}")
    if not event_times:
        raise EventStudyError("no events")
    if cfg.pre_bars < 2:
        raise EventStudyError("pre_bars must be >= 2 (pre-event volatility needs 2 returns)")
    horizons = tuple(sorted(set(cfg.horizons)))
    g = _grid(candles, timeframe)
    start = int(g.open_us[0])
    ids = event_ids or [to_iso_z(t) for t in event_times]
    rows: list[dict[str, Any]] = []
    warnings: list[str] = []
    event_idx: list[int] = []
    ordered = sorted(zip(ids, event_times, strict=True), key=lambda x: x[1])
    cand = []
    for eid, t_raw in ordered:
        t = ensure_utc(t_raw)
        us = int(t.timestamp()) * 1_000_000 + t.microsecond
        cand.append((eid, t, event_bar_index(start, g.step_us, us)))
    cand_idx = np.array([c[2] for c in cand], dtype=np.int64)
    ok, ev_vals = _windows(g, cand_idx, cfg.pre_bars, horizons)
    for j, (eid, t, i0) in enumerate(cand):
        if not ok[j]:
            warnings.append(f"event {eid} at {to_iso_z(t)} excluded: incomplete window")
            continue
        event_idx.append(i0)
        w = {k: float(v[j]) for k, v in ev_vals.items()}
        rows.append({"event_id": eid, "event_time": t, "bar0_open_us": int(g.open_us[i0]), **w})
    if not rows:
        raise EventStudyError("no event has a complete window")
    span = cfg.pre_bars + 1 + max(horizons)
    if any(b - a < span for a, b in itertools.pairwise(event_idx)):
        warnings.append("event windows overlap; events are not independent")
    # pseudo-event anchors: every bar with a complete window, away from real event windows
    blocked = np.zeros(g.close.size, dtype=bool)
    for i0 in event_idx:
        blocked[max(0, i0 - span) : i0 + span + 1] = True
    all_idx = np.arange(g.close.size, dtype=np.int64)
    ok_all, all_vals = _windows(g, all_idx, cfg.pre_bars, horizons)
    keep = ok_all & ~blocked
    anchors = all_idx[keep]
    if anchors.size < 10:
        raise EventStudyError("too few baseline anchors")
    keys = ["pre_drift"] + [f"{m}_{h}" for m in WINDOW_METRICS for h in horizons]
    anchor_vals = {k: all_vals[k][keep] for k in keys}
    rng = np.random.default_rng(cfg.seed)
    bow = np.array([_bar_of_week(int(g.open_us[i]), g.step_us) for i in anchors])
    expected: list[dict[str, float]] = []
    pctiles: list[dict[str, float]] = []
    for r, i0 in zip(rows, event_idx, strict=True):
        if cfg.baseline == "unconditional":
            pick = np.arange(anchors.size)
        elif cfg.baseline == "matched_random_times":
            pick = rng.choice(anchors.size, size=min(cfg.n_random, anchors.size), replace=False)
        else:
            pool = np.flatnonzero(bow == _bar_of_week(int(g.open_us[i0]), g.step_us))
            if pool.size == 0:
                pool = np.arange(anchors.size)
                warnings.append(f"event {r['event_id']}: no same-hour-of-week anchors")
            pick = rng.choice(pool, size=min(cfg.n_random, pool.size), replace=False)
        exp: dict[str, float] = {}
        pct: dict[str, float] = {}
        for k in keys:
            vals = anchor_vals[k][pick]
            vals = vals[np.isfinite(vals)]
            exp[k] = float(vals.mean()) if vals.size else math.nan
            pct[k] = float((vals <= r[k]).mean()) if vals.size and math.isfinite(r[k]) else math.nan
        expected.append(exp)
        pctiles.append(pct)
    out = EventStudyOutput(events=pl.DataFrame())
    out.warnings = warnings
    out.sample_size = len(rows)
    ev_rows = []
    for r, exp, pct in zip(rows, expected, pctiles, strict=True):
        row = {"event_id": r["event_id"], "event_time": r["event_time"]}
        row["bar0_open_time"] = r["bar0_open_us"]
        for k in keys:
            row[k] = r[k]
            row[f"abnormal_{k}"] = r[k] - exp[k] if math.isfinite(exp[k]) else math.nan
            row[f"pctile_{k}"] = pct[k]
        ev_rows.append(row)
    out.events = pl.DataFrame(ev_rows).with_columns(
        pl.col("bar0_open_time").cast(pl.Datetime("us", "UTC"))
    )
    n = len(rows)
    single = n == 1
    if single:
        out.warnings.append("single event: descriptive statistics only (no significance test)")
    for h in horizons:
        ab = stats.finite(out.events[f"abnormal_car_{h}"].to_numpy())
        res = stats.one_sample_t_test(ab, cfg.alternative, cfg.ci_level)
        out.tests.append(
            test_record(
                "event_t:abnormal_car", h, res, stats.one_sample_d(ab), "cohens_d_one_sample"
            )
        )
        sd = float(ab.std(ddof=1)) if ab.size > 1 else 0.0
        if sd > 0 and res.ci_low is not None and res.ci_high is not None:
            out.metrics += [
                MetricRow("effect_ci_low", h, "", res.ci_low / sd),
                MetricRow("effect_ci_high", h, "", res.ci_high / sd),
            ]
    for k in keys:
        h = int(k.rsplit("_", 1)[1]) if k != "pre_drift" else 0
        name = k.rsplit("_", 1)[0] if k != "pre_drift" else k
        vals = stats.finite(out.events[k].to_numpy())
        ab = stats.finite(out.events[f"abnormal_{k}"].to_numpy())
        pc = stats.finite(out.events[f"pctile_{k}"].to_numpy())
        base = stats.finite(anchor_vals[k])
        out.metrics += [
            MetricRow(f"event.mean_{name}", h, "", float(vals.mean()) if vals.size else None),
            MetricRow(f"event.mean_abnormal_{name}", h, "", float(ab.mean()) if ab.size else None),
            MetricRow(f"event.mean_pctile_{name}", h, "", float(pc.mean()) if pc.size else None),
            MetricRow(f"baseline.mean_{name}", h, "", float(base.mean()) if base.size else None),
        ]
        if not single and ab.size >= 2:
            tt = stats.one_sample_t_test(ab, "two-sided", cfg.ci_level)
            out.metrics += [
                MetricRow(f"event.abnormal_{name}_p", h, "", tt.p_value),
                MetricRow(f"event.abnormal_{name}_ci_low", h, "", tt.ci_low),
                MetricRow(f"event.abnormal_{name}_ci_high", h, "", tt.ci_high),
            ]
    out.metrics += [
        MetricRow("event.n_events", 0, "", float(n)),
        MetricRow("baseline.n_anchors", 0, "", float(anchors.size)),
    ]
    out.warnings += stats.sample_size_warnings(n, 0, alpha=cfg.alpha, label="events")
    apply_correction(out.tests, cfg.correction, cfg.alpha)
    return out


def condition_onsets(frame: pl.DataFrame, condition_col: str, min_gap_bars: int) -> list[datetime]:
    """Event times for condition-defined events: the ``close_time`` of each bar where the
    condition becomes true (was false/null on the previous grid bar), at least
    ``min_gap_bars`` after the previous onset. The information is available at that close."""
    f = frame.sort("open_time")
    cond = f[condition_col].fill_null(False).to_numpy().astype(bool)
    pos = f["bar_number"].to_numpy()
    closes = f["close_time"].to_list()
    out: list[datetime] = []
    last = -(10**12)
    prev_pos = None
    prev_val = False
    for i in range(f.height):
        contiguous = prev_pos is not None and pos[i] == prev_pos + 1
        onset = cond[i] and not (contiguous and prev_val)
        if onset and pos[i] - last >= min_gap_bars:
            out.append(closes[i])
            last = int(pos[i])
        prev_pos, prev_val = int(pos[i]), bool(cond[i])
    return out
