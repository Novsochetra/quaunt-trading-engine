"""Market metrics: hand-checked formulas, gap handling and no-look-ahead property tests.

All candles here are SYNTHETIC (generated in the test), never presented as market data.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import numpy as np
import polars as pl
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from quantlab.common.provenance import provenance
from quantlab.contracts import from_payload
from quantlab.contracts.generated.feature_definition_schema import FeatureDefinition
from quantlab.market.features import ALL_FEATURES, CANDLE_FEATURES, FEATURES_BY_NAME
from quantlab.market.metrics import (
    METRIC_COLUMNS,
    compute_metrics,
    seeded_recursive_mean,
    trailing_percentile,
)

from .conftest import synthetic_candles


def test_every_metric_has_a_registered_definition() -> None:
    m = compute_metrics(synthetic_candles(50), "1h")
    for col in METRIC_COLUMNS:
        assert col in m.columns and col in FEATURES_BY_NAME
    names = [f.name for f in ALL_FEATURES]
    assert len(names) == len(set(names))
    for f in ALL_FEATURES:  # valid contract payloads with formula + version
        p = {**f.payload(), "provenance": provenance("engine01.market.features", "1.0.0")}
        fd = from_payload(FeatureDefinition, p)
        assert fd.formula and fd.version >= 1 and fd.uses_only_closed_bars is True


def test_returns_and_realized_vol_formula() -> None:
    c = synthetic_candles(200)
    m = compute_metrics(c, "1h")
    close = c["close"].to_numpy()
    r = np.diff(np.log(close))
    assert m["return_1"][5] == pytest.approx(close[5] / close[4] - 1)
    assert m["log_return_1"][5] == pytest.approx(r[4])
    # realized_vol_24 at row 30 uses log returns r_7..r_30 (rows 7..30), ddof=1, sqrt(8760)
    expected = np.std(r[6:30], ddof=1) * math.sqrt(8760)
    assert m["realized_vol_24"][30] == pytest.approx(expected)
    assert m["realized_vol_24"][23] is None and m["realized_vol_24"][24] is not None
    m4 = compute_metrics(synthetic_candles(200, step_h=4), "4h")
    r4 = np.diff(np.log(synthetic_candles(200, step_h=4)["close"].to_numpy()))
    assert m4["realized_vol_24"][30] == pytest.approx(np.std(r4[6:30], ddof=1) * math.sqrt(2190))


def test_atr_wilder_matches_manual_recursion() -> None:
    c = synthetic_candles(60)
    m = compute_metrics(c, "1h")
    h, lo, cl = (c[x].to_numpy() for x in ("high", "low", "close"))
    tr = [max(h[i] - lo[i], abs(h[i] - cl[i - 1]), abs(lo[i] - cl[i - 1])) for i in range(1, 60)]
    atr = sum(tr[:14]) / 14  # seed at row 14
    assert m["atr_14"][14] == pytest.approx(atr)
    for i in range(15, 60):
        atr = atr + (tr[i - 1] - atr) / 14
    assert m["atr_14"][59] == pytest.approx(atr)
    assert m["atr_14"][13] is None
    assert m["atr_pct_14"][59] == pytest.approx(atr / cl[59])


def test_sma_ema_roc_relative_volume() -> None:
    c = synthetic_candles(300)
    m = compute_metrics(c, "1h")
    cl, v = c["close"].to_numpy(), c["volume"].to_numpy()
    assert m["sma_20"][100] == pytest.approx(cl[81:101].mean())
    assert m["dist_sma_20"][100] == pytest.approx(cl[100] / cl[81:101].mean() - 1)
    assert m["roc_24"][100] == pytest.approx(cl[100] / cl[76] - 1)
    assert m["relative_volume_24"][100] == pytest.approx(
        v[100] / v[76:100].mean()
    )  # excludes bar t
    ema = cl[:20].mean()
    for i in range(20, 101):
        ema += 2 / 21 * (cl[i] - ema)
    assert m["ema_20"][100] == pytest.approx(ema)
    assert m["sma_slope_50"][100] == pytest.approx(m["sma_50"][100] / m["sma_50"][90] - 1)


def test_trailing_percentile_uses_past_only() -> None:
    x = np.array([1.0, 2.0, 3.0, 0.5, 2.5, np.nan, 4.0, 1.0])
    p = trailing_percentile(x, 3)
    assert np.isnan(p[:3]).all()
    assert p[3] == pytest.approx(0.0)  # 0.5 vs [1,2,3]
    assert p[4] == pytest.approx(2 / 3)  # 2.5 vs [2,3,0.5]
    assert np.isnan(p[5]) and np.isnan(p[6]) and np.isnan(p[7])  # NaN current / in window


def test_seeded_recursive_restarts_after_gap() -> None:
    x = np.array([1.0, 2.0, 3.0, np.nan, 10.0, 20.0, 30.0])
    out = seeded_recursive_mean(x, 2, 0.5)
    assert np.isnan(out[0]) and out[1] == 1.5 and out[2] == pytest.approx(2.25)
    assert np.isnan(out[3]) and np.isnan(out[4]) and out[5] == 15.0


def test_missing_bars_null_windows_never_filled() -> None:
    c = synthetic_candles(100)
    gapped = c.filter(pl.col("open_time") != c["open_time"][50])
    m = compute_metrics(gapped, "1h")
    assert m.height == 99 and "is_missing" in m.columns
    row51 = m.filter(pl.col("open_time") == c["open_time"][51]).row(0, named=True)
    assert row51["return_1"] is None and row51["log_return_1"] is None
    row60 = m.filter(pl.col("open_time") == c["open_time"][60]).row(0, named=True)
    assert row60["realized_vol_24"] is None and row60["sma_20"] is None  # window touches gap
    full = compute_metrics(gapped, "1h", include_missing_rows=True)
    assert full.height == 100 and full.filter(pl.col("is_missing"))["close"][0] is None


def test_compression_and_expansion_flags() -> None:
    n = 900
    c = synthetic_candles(n)
    # SYNTHETIC: calm last 60 bars -> compression relative to trailing history
    calm = c["close"].to_numpy().copy()
    calm[-60:] = calm[-61] * np.exp(np.cumsum(np.full(60, 1e-5)))
    c2 = c.with_columns(
        pl.Series("close", calm),
        pl.Series("open", np.concatenate(([calm[0]], calm[:-1]))),
    ).with_columns(high=pl.max_horizontal("open", "close"), low=pl.min_horizontal("open", "close"))
    m = compute_metrics(c2, "1h")
    last = m.row(-1, named=True)
    assert last["realized_vol_24_pctile_720"] < 0.1  # only earlier calm bars rank below
    assert last["vol_compression_flag"] == 1.0 and last["vol_expansion_flag"] == 0.0
    assert m["realized_vol_24_pctile_720"].head(744).null_count() == 744


candle_counts = st.integers(min_value=30, max_value=260)


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    n=candle_counts, cut=st.floats(0.2, 0.9), seed=st.integers(0, 10_000), scale=st.floats(0.5, 3.0)
)
def test_no_look_ahead_changing_future_bars_never_changes_past(
    n: int, cut: float, seed: int, scale: float
) -> None:
    """Property: metrics at bars <= k are identical whatever happens after k."""
    base = synthetic_candles(n, seed=seed)
    k = int(n * cut)
    rng = np.random.default_rng(seed + 1)
    future = base.slice(k + 1).with_columns(
        (pl.col(x) * float(scale) * pl.Series(rng.uniform(0.9, 1.1, n - k - 1))).alias(x)
        for x in ("open", "high", "low", "close", "volume")
    )
    altered = pl.concat([base.slice(0, k + 1), future])
    a = compute_metrics(base, "1h").slice(0, k + 1)
    b = compute_metrics(altered, "1h").slice(0, k + 1)
    assert a.equals(b)
    # dropping the future entirely also leaves the past unchanged (prefix invariance)
    c = compute_metrics(base.slice(0, k + 1), "1h")
    assert a.equals(c)


@settings(max_examples=20, deadline=None)
@given(seed=st.integers(0, 10_000), drop=st.lists(st.integers(1, 150), max_size=10))
def test_no_look_ahead_with_gaps(seed: int, drop: list[int]) -> None:
    base = synthetic_candles(160, seed=seed)
    keep = base.filter(~pl.int_range(pl.len()).is_in(drop))
    k = 100
    cutoff: datetime = base["open_time"][k]
    full = compute_metrics(keep, "1h").filter(pl.col("open_time") <= cutoff)
    prefix = compute_metrics(keep.filter(pl.col("open_time") <= cutoff), "1h")
    assert full.equals(prefix)


def test_candle_feature_lookbacks_documented() -> None:
    for f in CANDLE_FEATURES:
        assert f.lookback_bars is not None and f.lookback_bars >= 1
    assert FEATURES_BY_NAME["realized_vol_24"].lookback_bars == 25
    assert datetime(2024, 1, 1, tzinfo=UTC)  # tz-aware convention in tests
