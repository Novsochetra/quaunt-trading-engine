"""Point-in-time feature normalization (SYNTHETIC data generated in-process)."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import polars as pl
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from polars.testing import assert_frame_equal

from quantlab.market.candles import resample_candles
from quantlab.market.metrics import compute_metrics
from quantlab.regime.features import (
    FEATURE_COLUMNS,
    FUNDING,
    FUNDING_Z,
    OI_CHANGE,
    REGIME_FEATURES,
    TREND_CTX,
    FeatureConfig,
    build_features,
    trailing_percentile,
)
from tests.regime.synthetic import (
    FAST_FEATURES,
    T0,
    perturb_after,
    synthetic_book_depth,
    synthetic_candles,
    synthetic_funding,
    synthetic_open_interest,
)

N = 1500
CANDLES = synthetic_candles(N, seed=3)


def _features(c: pl.DataFrame, **kw: object) -> pl.DataFrame:
    return build_features(c, "1h", config=FAST_FEATURES, **kw)  # type: ignore[arg-type]


def test_warmup_documented_and_flagged() -> None:
    f = _features(CANDLES)
    warm = FAST_FEATURES.warmup_bars("1h", "4h")
    assert warm == (169 + 1) * 4  # context SMA/vol windows dominate in the fast config
    assert FeatureConfig().warmup_bars("1h", "4h") == 72 + 1 + 2160
    assert f["in_warmup"].sum() == warm
    assert (
        not f.filter(~pl.col("in_warmup"))
        .select("trend_score_base", TREND_CTX, "rv_pctile")
        .null_count()
        .sum_horizontal()
        .item()
    )


@settings(max_examples=12, deadline=None)
@given(cut=st.integers(min_value=50, max_value=N - 5))
def test_features_have_no_look_ahead(cut: int) -> None:
    """Changing bars at/after `cut` never changes feature rows that closed before it."""
    cut_time = T0 + timedelta(hours=cut)
    kw = {
        "funding": synthetic_funding(T0, N // 8 + 2),
        "open_interest": synthetic_open_interest(T0, N * 12),
        "book_depth": synthetic_book_depth(T0, N),
    }
    base = _features(CANDLES, **kw)
    alt = _features(perturb_after(CANDLES, cut_time), **kw)
    before = pl.col("close_time") <= cut_time
    assert_frame_equal(base.filter(before), alt.filter(before))
    # Truncation equivalence: features computed on data up to `cut` equal the full run's prefix.
    trunc = _features(CANDLES.filter(pl.col("open_time") < cut_time), **kw)
    assert_frame_equal(trunc, base.filter(before))


def test_context_uses_last_closed_bar_only() -> None:
    f = _features(CANDLES).filter(pl.col("ctx_close_time").is_not_null())
    assert (f["ctx_close_time"] <= f["close_time"]).all()
    assert ((f["close_time"] - f["ctx_close_time"]) < timedelta(hours=4)).all()
    # the 1h bar closing 13:00 must see the 4h bar closing 12:00, not the one closing 16:00
    row = f.filter(pl.col("close_time").dt.hour() == 13).row(0, named=True)
    assert row["ctx_close_time"].hour == 12


def test_native_context_equals_resampled_context() -> None:
    ctx = resample_candles(CANDLES, "1h", "4h")
    assert_frame_equal(_features(CANDLES), _features(CANDLES, context=ctx))


def test_trend_and_momentum_formulas() -> None:
    f = _features(CANDLES)
    m = compute_metrics(CANDLES, "1h")
    j = f.join(m, on="open_time").filter(~pl.col("in_warmup")).row(200, named=True)
    sigma = j["realized_vol_168"] / np.sqrt(8760)
    assert j["trend_score_base"] == pytest.approx(
        np.log(j["close"] / j["sma_200"]) / (sigma * np.sqrt(200 / 3))
    )
    assert j["momentum_score_24"] == pytest.approx(np.log1p(j["roc_24"]) / (sigma * np.sqrt(24)))
    assert j["rv_72"] == pytest.approx(j["realized_vol_72"])


def test_trailing_percentile_matches_bruteforce_and_is_past_only() -> None:
    rng = np.random.default_rng(0)
    x = rng.normal(size=400)
    x[[50, 51, 300]] = np.nan
    out = trailing_percentile(x, 100, min_valid=95)
    for t in (100, 150, 250, 399):
        w = x[t - 100 : t]
        w = w[np.isfinite(w)]
        expected = np.nan if not np.isfinite(x[t]) or w.size < 95 else (w <= x[t]).mean()
        assert out[t] == pytest.approx(expected, nan_ok=True)
    assert np.isnan(out[:100]).all()
    assert np.isnan(out[300])


def test_missing_bar_never_filled() -> None:
    gap = CANDLES.filter(pl.col("open_time") != T0 + timedelta(hours=900))
    f = _features(gap)
    row = f.filter(pl.col("open_time") == T0 + timedelta(hours=900)).row(0, named=True)
    assert row["is_missing"] is True
    assert all(row[c] is None for c in FEATURE_COLUMNS)
    # windows touching the gap are null as well (e.g. 72-bar realized vol right after it)
    after = f.filter(pl.col("open_time") == T0 + timedelta(hours=910)).row(0, named=True)
    assert after["rv_72"] is None and after["trend_score_base"] is None


def test_missing_derivatives_and_liquidity_are_null() -> None:
    f = _features(CANDLES)
    for c in ("depth_1pct_quote", "depth_pctile", FUNDING, FUNDING_Z, OI_CHANGE):
        assert f[c].null_count() == f.height


def test_funding_point_in_time_and_stale_unavailable() -> None:
    fund = synthetic_funding(T0, 100)
    f = _features(CANDLES, funding=fund)
    # bar closing exactly at 08:00 cannot see the funding computed at 08:00:00.007
    r = f.filter(pl.col("close_time") == T0 + timedelta(hours=8)).row(0, named=True)
    assert r[FUNDING] == pytest.approx(fund["funding_rate"][0])
    r = f.filter(pl.col("close_time") == T0 + timedelta(hours=9)).row(0, named=True)
    assert r[FUNDING] == pytest.approx(fund["funding_rate"][1])
    # after the last event + 9h the value is stale -> null (never carried forward)
    last = fund["calc_time"].max()
    stale = f.filter(pl.col("close_time") > last + timedelta(hours=9))  # type: ignore[operator]
    assert stale.height > 0 and stale[FUNDING].null_count() == stale.height
    # z-score of event i uses the previous `funding_lookback` events only
    i = 40
    prev = fund["funding_rate"][i - 20 : i].to_numpy()
    z = (fund["funding_rate"][i] - prev.mean()) / prev.std(ddof=1)
    r = f.filter(pl.col("close_time") == T0 + timedelta(hours=8 * i + 1)).row(0, named=True)
    assert r[FUNDING_Z] == pytest.approx(z)


def test_open_interest_change() -> None:
    oi = synthetic_open_interest(T0, N * 12)
    f = _features(CANDLES, open_interest=oi)
    t = T0 + timedelta(hours=100)
    r = f.filter(pl.col("close_time") == t).row(0, named=True)
    now = oi.filter(pl.col("observed_at") == t)["open_interest_base"][0]
    prev = oi.filter(pl.col("observed_at") == t - timedelta(hours=24))["open_interest_base"][0]
    assert r[OI_CHANGE] == pytest.approx((now / prev - 1) * 100)
    early = f.filter(pl.col("close_time") < T0 + timedelta(hours=24))
    assert early[OI_CHANGE].null_count() == early.height  # no observation 24h earlier


def test_liquidity_depth_percentile() -> None:
    book = synthetic_book_depth(T0, N)
    f = _features(CANDLES, book_depth=book)
    assert f["depth_1pct_quote"].null_count() == 0  # observation at hh:59 is within one bar
    assert f["depth_pctile"].null_count() == FAST_FEATURES.liquidity_lookback
    vals = f["depth_pctile"].drop_nulls()
    assert vals.min() >= 0 and vals.max() <= 1  # type: ignore[operator]


def test_feature_specs_cover_all_columns() -> None:
    assert set(REGIME_FEATURES) == set(FEATURE_COLUMNS)
    for spec in REGIME_FEATURES.values():
        assert spec.ref.startswith("regime_") and spec.ref.endswith("@1")


def test_invalid_context_timeframe() -> None:
    with pytest.raises(ValueError, match="context timeframe"):
        build_features(CANDLES, "1h", context_timeframe="1h")
