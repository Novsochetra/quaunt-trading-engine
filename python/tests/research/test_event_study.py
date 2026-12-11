"""Event study alignment and statistics on SYNTHETIC candles."""

from __future__ import annotations

import math
from datetime import timedelta

import numpy as np
import polars as pl
import pytest

from quantlab.research.event_study import (
    EventStudyConfig,
    EventStudyError,
    condition_onsets,
    run_event_study,
)
from tests.research.synthetic import T0, synthetic_candles


def _cfg(**kw: object) -> EventStudyConfig:
    base: dict[str, object] = {"pre_bars": 6, "horizons": (1, 4), "seed": 3, "n_random": 30}
    base.update(kw)
    return EventStudyConfig(**base)  # type: ignore[arg-type]


def test_alignment_event_inside_bar_and_on_boundary() -> None:
    c = synthetic_candles(400, seed=1)
    close = c["close"].to_numpy()
    open_ = c["open"].to_numpy()
    inside = T0 + timedelta(hours=100, minutes=30)  # inside bar 100
    boundary = T0 + timedelta(hours=200)  # exactly at the open of bar 200
    out = run_event_study(c, "1h", [inside, boundary], _cfg())
    ev = out.events.sort("event_time")
    assert ev["bar0_open_time"].to_list() == [T0 + timedelta(hours=100), boundary]
    # reference close = last bar closed at/before the event (bar 99 / bar 199)
    assert ev["car_1"][0] == pytest.approx(math.log(close[100] / close[99]))
    assert ev["car_4"][1] == pytest.approx(math.log(close[203] / close[199]))
    # first tradable price = open of the bar after the event bar
    assert ev["tradable_4"][0] == pytest.approx(math.log(close[104] / open_[101]))
    assert ev["pre_drift"][0] == pytest.approx(math.log(close[99] / close[93]))


def test_planted_post_event_jump_detected_and_pre_drift_measured() -> None:
    n = 3000
    rng = np.random.default_rng(5)
    r = rng.normal(0, 0.003, n)
    idx = np.arange(100, 2900, 70)
    r[idx] += 0.01  # reaction in the event bar (bar 0)
    r[idx - 3] += 0.006  # information leaks 3 bars before publication
    c = synthetic_candles(n, returns=r)
    times = [T0 + timedelta(hours=int(i), minutes=15) for i in idx]
    out = run_event_study(c, "1h", times, _cfg())
    t1 = next(t for t in out.tests if t["horizon_bars"] == 1)
    assert t1["significant_after_correction"] is True
    assert t1["treatment_mean"] == pytest.approx(0.01, abs=0.002)
    pre = next(m for m in out.metrics if m.metric == "event.mean_abnormal_pre_drift")
    assert pre.value is not None and pre.value > 0.004
    pre_p = next(m for m in out.metrics if m.metric == "event.abnormal_pre_drift_p")
    assert pre_p.value is not None and pre_p.value < 0.01


def test_no_effect_events_not_significant_and_seeded() -> None:
    c = synthetic_candles(4000, seed=9)
    times = [T0 + timedelta(hours=int(h)) for h in range(60, 3900, 97)]
    a = run_event_study(c, "1h", times, _cfg(baseline="same_hour_of_week"))
    b = run_event_study(c, "1h", times, _cfg(baseline="same_hour_of_week"))
    assert a.tests == b.tests and a.metrics == b.metrics
    assert not any(t["significant_after_correction"] for t in a.tests)
    u = run_event_study(c, "1h", times, _cfg(baseline="unconditional"))
    assert u.sample_size == len(times)


def test_incomplete_windows_excluded_and_single_event_descriptive() -> None:
    c = synthetic_candles(300, seed=2)
    gap = c.filter(pl.col("open_time") != T0 + timedelta(hours=150))
    times = [T0 + timedelta(hours=152), T0 + timedelta(hours=250), T0 + timedelta(hours=3)]
    out = run_event_study(gap, "1h", times, _cfg())
    assert out.sample_size == 1
    assert sum("excluded" in w for w in out.warnings) == 2
    assert any("single event" in w for w in out.warnings)
    assert all(t["p_value"] is None for t in out.tests)
    with pytest.raises(EventStudyError):
        run_event_study(c, "1h", [T0 + timedelta(hours=1)], _cfg())
    with pytest.raises(EventStudyError):
        run_event_study(c, "1h", times, _cfg(baseline="bogus"))


def test_condition_onsets() -> None:
    f = pl.DataFrame(
        {
            "open_time": [T0 + timedelta(hours=i) for i in range(10)],
            "close_time": [T0 + timedelta(hours=i + 1) for i in range(10)],
            "bar_number": list(range(10)),
            "c": [False, True, True, False, True, None, True, True, False, True],
        }
    )
    on = condition_onsets(f, "c", min_gap_bars=1)
    assert on == [T0 + timedelta(hours=h) for h in (2, 5, 7, 10)]
    assert condition_onsets(f, "c", min_gap_bars=4) == [
        T0 + timedelta(hours=2),
        T0 + timedelta(hours=7),
    ]
