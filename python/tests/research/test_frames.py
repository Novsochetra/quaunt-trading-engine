"""Analysis frames: point-in-time features, forward labels, HTF / derivatives alignment."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from quantlab.research import conditions
from quantlab.research.features import UnknownFeatureError, resolve_feature
from quantlab.research.frames import (
    FrameError,
    MarketInputs,
    add_forward_labels,
    align_last_closed,
    build_analysis_frame,
    build_feature_frame,
    parse_label,
)
from tests.research.synthetic import T0, synthetic_candles, synthetic_funding, synthetic_oi, to_4h

FEATS = [
    "realized_vol_24@1",
    "roc_24@1",
    "vol_compression_flag@1",
    "h4_dist_sma_50@1",
    "h4_sma_slope_50@1",
    "oi_base_change_24@1",
    "funding_rate_last@1",
]


def _inputs(c: pl.DataFrame, n_hours: int) -> MarketInputs:
    return MarketInputs(
        "1h",
        c,
        {"4h": to_4h(c)},
        synthetic_oi(T0, n_hours * 12, seed=3),
        synthetic_funding(T0, n_hours // 8 + 1, seed=4),
    )


def _perturb_after(frame: pl.DataFrame, cut: datetime, seed: int) -> pl.DataFrame:
    rng = np.random.default_rng(seed)
    later = frame["open_time"] >= cut
    k = int(later.sum())
    factor = pl.Series(np.where(later.to_numpy(), rng.uniform(0.5, 1.5, frame.height), 1.0))
    out = frame.with_columns(
        [(pl.col(c) * factor).alias(c) for c in ("open", "high", "low", "close", "volume")]
    )
    assert k > 0
    return out


@settings(max_examples=12, deadline=None)
@given(cut_bar=st.integers(min_value=900, max_value=1300), seed=st.integers(0, 10_000))
def test_perturbing_future_bars_never_changes_features_at_t(cut_bar: int, seed: int) -> None:
    n = 1400
    c = synthetic_candles(n, seed=7)
    cut = T0 + timedelta(hours=cut_bar)
    base = build_feature_frame(_inputs(c, n), FEATS)
    c2 = _perturb_after(c, cut, seed)
    inp2 = _inputs(c2, n)
    oi = inp2.open_interest
    assert oi is not None
    oi2 = oi.with_columns(
        pl.when(pl.col("observed_at") > cut)
        .then(pl.col("open_interest_base") * 3)
        .otherwise(pl.col("open_interest_base"))
        .alias("open_interest_base")
    )
    pert = build_feature_frame(MarketInputs("1h", c2, {"4h": to_4h(c2)}, oi2, inp2.funding), FEATS)
    names = [resolve_feature(f).name for f in FEATS]
    # a bar closing at or before the cut only depends on information known by then
    known = pl.col("close_time") <= cut
    a = base.filter(known).select(names)
    b = pert.filter(known).select(names)
    assert a.equals(b)
    # sanity: something after the cut did change
    assert not base.filter(~known).select("close").equals(pert.filter(~known).select("close"))


def test_htf_alignment_uses_only_last_closed_4h_bar() -> None:
    base = pl.DataFrame(
        {
            "open_time": [T0 + timedelta(hours=h) for h in range(10)],
            "close_time": [T0 + timedelta(hours=h + 1) for h in range(10)],
        }
    ).with_columns(pl.col("*").cast(pl.Datetime("us", "UTC")))
    htf = pl.DataFrame(
        {
            "close_time": [T0 + timedelta(hours=4), T0 + timedelta(hours=8)],
            "v": [1.0, 2.0],
        }
    ).with_columns(pl.col("close_time").cast(pl.Datetime("us", "UTC")))
    out = align_last_closed(base, htf, "4h", ["v"])
    # 1h bars closing at 01..03 -> no closed 4h bar (00-04 still open): null
    # closing 04..07 -> 4h bar closing 04; closing 08..10 -> bar closing 08
    assert out["v"].to_list() == [None, None, None, 1.0, 1.0, 1.0, 1.0, 2.0, 2.0, 2.0]


def test_htf_missing_bar_is_null_not_stale() -> None:
    base = pl.DataFrame(
        {
            "open_time": [T0 + timedelta(hours=h) for h in range(8, 12)],
            "close_time": [T0 + timedelta(hours=h + 1) for h in range(8, 12)],
        }
    ).with_columns(pl.col("*").cast(pl.Datetime("us", "UTC")))
    htf = pl.DataFrame({"close_time": [T0 + timedelta(hours=4)], "v": [1.0]}).with_columns(
        pl.col("close_time").cast(pl.Datetime("us", "UTC"))
    )
    out = align_last_closed(base, htf, "4h", ["v"])
    assert out["v"].to_list() == [None, None, None, None]  # 4h bar closing 08 missing


def test_forward_labels_use_only_future_bars() -> None:
    r = np.array([0.0, 0.01, -0.02, 0.03, 0.01, -0.01, 0.02, 0.0])
    c = synthetic_candles(8, returns=r)
    frame = build_feature_frame(MarketInputs("1h", c), [])
    out, cols = add_forward_labels(frame, "1h", parse_label("log_return"), [1, 3])
    lr1 = out[cols[1]].to_list()
    lr3 = out[cols[3]].to_list()
    assert lr1[0] == pytest.approx(0.01) and lr1[2] == pytest.approx(0.03)
    assert lr3[0] == pytest.approx(0.01 - 0.02 + 0.03)
    assert lr1[-1] is None and lr3[-3] is None
    out, cols = add_forward_labels(frame, "1h", parse_label("realized_vol"), [3])
    expected = np.std([0.01, -0.02, 0.03], ddof=1) * math.sqrt(8760)
    assert out[cols[3]][0] == pytest.approx(expected)
    out, cols = add_forward_labels(frame, "1h", parse_label("realized_vol_log_ratio"), [2])
    fwd = np.std([0.03, 0.01], ddof=1)
    trail = np.std([0.01, -0.02], ddof=1)
    assert out[cols[2]][2] == pytest.approx(math.log(fwd / trail))


def test_missing_bar_nulls_labels_and_is_never_filled() -> None:
    c = synthetic_candles(60, seed=1)
    gap = c.filter(pl.col("open_time") != T0 + timedelta(hours=30))
    af = build_analysis_frame(MarketInputs("1h", gap), [], "realized_vol", [4])
    f = af.frame
    assert T0 + timedelta(hours=30) not in f["open_time"].to_list()
    # windows covering the missing bar (t = 26..29) have a null label
    nulls = f.filter(pl.col("fwd_realized_vol_4").is_null())["open_time"].to_list()
    for h in range(26, 30):
        assert T0 + timedelta(hours=h) in nulls


def test_time_range_truncates_future_data_for_labels() -> None:
    c = synthetic_candles(100, seed=2)
    end = T0 + timedelta(hours=50)
    af = build_analysis_frame(
        MarketInputs("1h", c), [], "log_return", [5], start=T0 + timedelta(hours=10), end=end
    )
    f = af.frame
    assert f["open_time"].min() == T0 + timedelta(hours=10)
    assert f["open_time"].max() == T0 + timedelta(hours=49)
    # label of the bar opening at 44 would need the close of bar 49 (closes at 50 <= end): ok;
    # bar 45 needs bar 50 which closes after end -> null
    lab = dict(zip(f["open_time"].to_list(), f["fwd_log_return_5"].to_list(), strict=True))
    assert lab[T0 + timedelta(hours=44)] is not None
    assert lab[T0 + timedelta(hours=45)] is None


def test_oi_asof_and_tolerance() -> None:
    c = synthetic_candles(48, seed=1)
    times = [T0 + timedelta(minutes=5 * i) for i in range(48 * 12)]
    vals = np.arange(len(times), dtype=float) + 1
    oi = pl.DataFrame(
        {"observed_at": times, "open_interest_base": vals, "open_interest_quote": vals}
    ).with_columns(pl.col("observed_at").cast(pl.Datetime("us", "UTC")))
    # drop observations in hours 30..31 -> stale -> null
    oi = oi.filter(
        (pl.col("observed_at") < T0 + timedelta(hours=30))
        | (pl.col("observed_at") >= T0 + timedelta(hours=32))
    )
    f = build_feature_frame(MarketInputs("1h", c, open_interest=oi), ["oi_base_change_24@1"])
    row = f.filter(pl.col("close_time") == T0 + timedelta(hours=26))
    # OI at close 26h = obs index 26*12 (value 313); 24h earlier at close 2h: index 24 (25)
    assert row["oi_base_change_24"][0] == pytest.approx(math.log(313 / 25))
    stale = f.filter(pl.col("close_time") == T0 + timedelta(hours=31))
    assert stale["oi_base_change_24"][0] is None


def test_funding_asof_uses_calc_time() -> None:
    c = synthetic_candles(30, seed=1)
    fu = synthetic_funding(T0, 4, seed=1)
    f = build_feature_frame(MarketInputs("1h", c, funding=fu), ["funding_rate_last@1"])
    rates = fu["funding_rate"].to_list()
    by_close = dict(zip(f["close_time"].to_list(), f["funding_rate_last"].to_list(), strict=True))
    # settlement at 08:00:00.007 is not known at the 08:00 close, only at 09:00
    assert by_close[T0 + timedelta(hours=8)] == pytest.approx(rates[0])
    assert by_close[T0 + timedelta(hours=9)] == pytest.approx(rates[1])


def test_feature_resolution() -> None:
    assert resolve_feature("h4_dist_sma_50@1").htf_timeframe == "4h"
    assert resolve_feature("h4_dist_sma_50@1").lookback_base_bars("1h") == 50 * 4 + 3
    assert resolve_feature("oi_base_change_24@1").kind == "open_interest"
    for bad in ("roc_24@2", "nope@1", "roc_24", "h4_nope@1"):
        with pytest.raises(UnknownFeatureError):
            resolve_feature(bad)
    with pytest.raises(FrameError, match="need 4h candles"):
        build_feature_frame(MarketInputs("1h", synthetic_candles(10)), ["h4_roc_24@1"])


def test_conditions_are_safe_and_correct() -> None:
    df = pl.DataFrame({"a": [1.0, -1.0, None], "b": [2.0, 2.0, 2.0]})
    expr = conditions.to_expr("a > 0 and not b < 1 or a * 2 == -2")
    assert df.select(expr.alias("x"))["x"].to_list() == [True, True, None]
    assert conditions.identifiers("0 < a <= b") == ["a", "b"]
    valid = df.select(conditions.condition_valid("a > 0").alias("v"))["v"].to_list()
    assert valid == [True, True, False]
    for bad in ("__import__('os')", "a.b > 1", "a[0] > 1", "lambda: 1", "a if b else 1", ""):
        with pytest.raises(conditions.ConditionError):
            conditions.to_expr(bad)


def test_feature_frame_contains_all_requested_columns() -> None:
    n = 900
    c = synthetic_candles(n, seed=5)
    f = build_feature_frame(_inputs(c, n), FEATS)
    for ref in FEATS:
        name = resolve_feature(ref).name
        assert name in f.columns
        assert f[name].drop_nulls().len() > 0, name
    assert f["open_time"].is_sorted()
    assert datetime(2023, 1, 1, tzinfo=UTC) == f["open_time"][0]
