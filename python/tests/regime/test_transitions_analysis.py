"""Transition detector, stability metrics and the performance analyzer (SYNTHETIC frames)."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import polars as pl
import pytest

from quantlab.regime.analysis import (
    add_forward_outcomes,
    by_period,
    compare_models,
    evaluate,
    forward_stats,
    newey_west_tstat,
    vol_separation,
)
from quantlab.regime.transitions import detect_transitions, stability, transition_matrix
from tests.regime.synthetic import T0, UTC_US

LABELS = [
    "unknown",
    "unknown",
    "bullish_low_vol",
    "bullish_low_vol",
    "bullish_low_vol",
    "unknown",
    "bullish_low_vol",
    "bearish_high_vol",
    "bearish_high_vol",
    "sideways_low_vol",
]


def frame(
    labels: list[str], closes: list[float] | None = None, skip: set[int] | None = None
) -> pl.DataFrame:
    idx = [i for i in range(len(labels)) if i not in (skip or set())]
    ot = [T0 + timedelta(hours=i) for i in idx]
    return pl.DataFrame(
        {
            "open_time": ot,
            "close_time": [t + timedelta(hours=1) for t in ot],
            "regime_label": [labels[i] for i in idx],
            "trend_state": ["neutral" if labels[i] != "unknown" else "unknown" for i in idx],
            "volatility_state": ["low" if labels[i] != "unknown" else "unknown" for i in idx],
            "confidence": [None if labels[i] == "unknown" else 0.5 for i in idx],
            "close": [(closes or [100.0 * 1.01**k for k in range(len(labels))])[i] for i in idx],
        }
    ).with_columns(pl.col("open_time").cast(UTC_US), pl.col("close_time").cast(UTC_US))


def test_detect_transitions() -> None:
    tr = detect_transitions(frame(LABELS), "1h")
    assert tr["from_label"].to_list() == ["bullish_low_vol", "bearish_high_vol"]
    assert tr["to_label"].to_list() == ["bearish_high_vol", "sideways_low_vol"]
    first = tr.row(0, named=True)
    assert first["previous_dwell_bars"] == 4  # unknown row 5 skipped, run continues
    assert first["previous_started_at"] == T0 + timedelta(hours=3)
    assert first["transition_time"] == T0 + timedelta(hours=8)
    assert first["gap_bars"] == 0
    # a missing bar + unknown between runs is counted in gap_bars
    tr2 = detect_transitions(
        frame(["bullish_low_vol", "unknown", "x", "bearish_low_vol"], skip={2}), "1h"
    )
    assert tr2.row(0, named=True)["gap_bars"] == 2


def test_stability_metrics() -> None:
    st = stability(frame(LABELS))
    assert st["rows"] == 10 and st["known_rows"] == 7 and st["switches"] == 2 and st["runs"] == 3
    assert st["mean_dwell_bars"] == pytest.approx(7 / 3, abs=1e-3)
    assert st["switches_per_1000_bars"] == pytest.approx(1000 * 2 / 7, rel=1e-4)
    assert st["label_distribution"]["bullish_low_vol"] == pytest.approx(4 / 7, rel=1e-5)
    empty = stability(frame(["unknown"] * 3))
    assert empty["switches"] == 0 and empty["mean_dwell_bars"] is None


def test_transition_matrix_adjacent_known_only() -> None:
    tm = transition_matrix(frame(LABELS), "1h")
    pairs = {(r["from_label"], r["to_label"]): r["count"] for r in tm.iter_rows(named=True)}
    # 4->5 (unknown) and 5->6 are excluded; 6->7 counted
    assert pairs[("bullish_low_vol", "bullish_low_vol")] == 2
    assert pairs[("bullish_low_vol", "bearish_high_vol")] == 1
    probs = tm.group_by("from_label").agg(pl.col("probability").sum())
    assert probs["probability"].to_list() == pytest.approx([1.0] * probs.height)


def test_forward_outcomes_never_fill_gaps() -> None:
    f = add_forward_outcomes(frame(LABELS, skip={6}), "1h", (1, 2))
    r5 = f.filter(pl.col("open_time") == T0 + timedelta(hours=5)).row(0, named=True)
    assert r5["fwd_ret_1"] is None and r5["fwd_ret_2"] == pytest.approx(2 * np.log(1.01))
    r2 = f.filter(pl.col("open_time") == T0 + timedelta(hours=2)).row(0, named=True)
    assert r2["fwd_ret_1"] == pytest.approx(np.log(1.01))
    assert f["fwd_vol_24"].null_count() == f.height  # fewer than 24 future bars


def test_newey_west_tstat() -> None:
    rng = np.random.default_rng(0)
    y = rng.normal(0.5, 1, 2000)
    t = newey_west_tstat(y, 0)
    assert t == pytest.approx(y.mean() / (y.std() / np.sqrt(y.size)), rel=1e-6)
    assert newey_west_tstat(y[:5], 3) is None
    # overlapping sums inflate the naive t-stat; NW corrects towards the iid value
    x = rng.normal(0, 1, 5000)
    ov = np.convolve(x, np.ones(24), "valid")
    naive = ov.mean() / (ov.std() / np.sqrt(ov.size))
    assert abs(newey_west_tstat(ov, 24) or 0) < abs(naive) or abs(naive) < 1


def _synthetic_labelled(n: int = 3000, seed: int = 0) -> pl.DataFrame:
    """SYNTHETIC: volatility label known in advance -> high-vol labels precede high vol."""
    rng = np.random.default_rng(seed)
    hi = (np.arange(n) // 200) % 2 == 1
    r = rng.normal(0, np.where(hi, 0.02, 0.005))
    labels = np.where(hi, "sideways_high_vol", "sideways_low_vol").tolist()
    return frame(labels, (100 * np.exp(np.cumsum(r))).tolist())


def test_forward_stats_and_vol_separation() -> None:
    f = _synthetic_labelled()
    fs = forward_stats(f, "1h")
    assert set(fs["regime_label"].to_list()) == {"sideways_high_vol", "sideways_low_vol"}
    assert {"mean_bps_24", "nw_t_24", "hit_rate_1", "mean_fwd_vol_24"} <= set(fs.columns)
    vs = vol_separation(f, "1h")
    assert vs["ratio"] > 2


def test_evaluate_by_period_and_compare() -> None:
    f = _synthetic_labelled(9000)
    rep = evaluate(f, "1h")
    assert [p["period"] for p in rep["by_year"]] == ["2023", "2024"]
    assert {"stability", "forward_stats", "transition_matrix", "vol_separation"} <= set(rep)
    q = by_period(f, "1h", "quarter")
    assert q[0]["period"] == "2023Q1"
    other = f.with_columns(
        pl.when(pl.col("open_time") < T0 + timedelta(hours=500))
        .then(pl.lit("unknown"))
        .otherwise(pl.col("regime_label"))
        .alias("regime_label")
    )
    cmp = compare_models({"rules": f, "other": other}, "1h")
    assert cmp["common_window"]["bars"] == 9000 - 500
    assert cmp["models"]["rules"]["agreement_with_rules"] == 1.0
    assert cmp["models"]["other"]["agreement_with_rules"] == 1.0
    assert cmp["models"]["other"]["full_sample_stability"]["known_rows"] == 8500
