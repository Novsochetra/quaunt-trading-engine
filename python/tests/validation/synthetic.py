"""SYNTHETIC strategies, specifications and market data for Engine 06 validation tests.

Nothing here is real market data or a real strategy. The data are seeded random walks generated
inside the tests; the strategies are deliberately simple test doubles:

* ``SynSmaTrend`` - honest, causal SMA-crossover trend follower.
* ``SynLeakyNextClose`` - DELIBERATELY LEAKY: trades on the *next* bar's close
  (``close.shift(-1)``); the leakage checker must catch it.
* ``SynHourSeasonal`` - overfitting bait: long for ``hold_bars`` bars after the bar of hour
  ``entry_hour``; its hour is picked by an in-sample search over pure noise.

Engine 05 only loads implementations under ``quantlab.strategy.`` (spec ``code_ref`` rule), so the
test module is registered in ``sys.modules`` under :data:`MODULE` (test-only; nothing is written
into the source tree).
"""

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import numpy as np
import polars as pl
import psycopg

from quantlab.common.datasets import DatasetStore
from quantlab.market.candles import resample_candles
from quantlab.strategy.base import (
    HOLD,
    Decision,
    FeatureInputs,
    Params,
    PositionView,
    Row,
    SignalFeature,
    p_float,
    p_int,
)
from quantlab.strategy.data import StrategyData
from quantlab.strategy.spec import spec_from_document

MODULE = "quantlab.strategy.zz_synthetic_validation_tests"
UTC_US = pl.Datetime("us", "UTC")
START = datetime(2024, 1, 1, tzinfo=UTC)
PERP_ID = "binance:usdm_perp:BTCUSDT"


# ----------------------------------------------------------------------------- strategies
class SynSmaTrend:
    required_params: ClassVar[tuple[str, ...]] = ("fast_bars", "slow_bars", "exposure")
    signal_features: ClassVar[tuple[SignalFeature, ...]] = (
        SignalFeature("sma_fast", "quote_price", "syn_sma@1"),
        SignalFeature("sma_slow", "quote_price", "syn_sma@1"),
    )

    def features(self, frame: pl.DataFrame, params: Params, inputs: FeatureInputs) -> pl.DataFrame:
        return frame.with_columns(
            pl.col("close").rolling_mean(p_int(params, "fast_bars")).alias("sma_fast"),
            pl.col("close").rolling_mean(p_int(params, "slow_bars")).alias("sma_slow"),
        )

    def decide(self, row: Row, pos: PositionView, params: Params) -> Decision:
        if not row.ready("sma_fast", "sma_slow"):
            return HOLD
        up = row.f("sma_fast") > row.f("sma_slow")
        x = p_float(params, "exposure")
        if pos.side > 0 and not up:
            return Decision("exit_long", 0.0, "cross down")
        if pos.side < 0 and up:
            return Decision("exit_short", 0.0, "cross up")
        if pos.side == 0:
            return Decision("enter_long", x, "up") if up else Decision("enter_short", -x, "down")
        return HOLD


class SynLeakyNextClose:
    """DELIBERATELY LEAKY test double: reads the next bar's close."""

    required_params: ClassVar[tuple[str, ...]] = ("exposure",)
    signal_features: ClassVar[tuple[SignalFeature, ...]] = (
        SignalFeature("next_ret", "ratio", "syn_leak@1"),
    )

    def features(self, frame: pl.DataFrame, params: Params, inputs: FeatureInputs) -> pl.DataFrame:
        return frame.with_columns(
            (pl.col("close").shift(-1) / pl.col("close") - 1).alias("next_ret")
        )

    def decide(self, row: Row, pos: PositionView, params: Params) -> Decision:
        if not row.ready("next_ret"):
            return HOLD
        up = row.f("next_ret") > 0
        if pos.side > 0 and not up:
            return Decision("exit_long", 0.0, "future down")
        if pos.side == 0 and up:
            return Decision("enter_long", p_float(params, "exposure"), "future up")
        return HOLD


class SynHourSeasonal:
    required_params: ClassVar[tuple[str, ...]] = ("entry_hour", "hold_bars")
    signal_features: ClassVar[tuple[SignalFeature, ...]] = (
        SignalFeature("hour", "hour", "syn_hour@1"),
    )

    def features(self, frame: pl.DataFrame, params: Params, inputs: FeatureInputs) -> pl.DataFrame:
        return frame.with_columns(pl.col("open_time").dt.hour().cast(pl.Float64).alias("hour"))

    def decide(self, row: Row, pos: PositionView, params: Params) -> Decision:
        if pos.side > 0:
            if pos.bars_held >= p_int(params, "hold_bars"):
                return Decision("exit_long", 0.0, "hold done", exit_reason="max_holding")
            return HOLD
        if row.f("hour") == float(p_int(params, "entry_hour") % 24):
            return Decision("enter_long", 1.0, "seasonal hour")
        return HOLD


def install_module() -> None:
    mod = types.ModuleType(MODULE)
    mod.SynSmaTrend = SynSmaTrend  # type: ignore[attr-defined]
    mod.SynLeakyNextClose = SynLeakyNextClose  # type: ignore[attr-defined]
    mod.SynHourSeasonal = SynHourSeasonal  # type: ignore[attr-defined]
    sys.modules[MODULE] = mod


install_module()

COSTS = {
    "taker_fee_bps": 5.0,
    "maker_fee_bps": 2.0,
    "slippage_model": "fixed_bps",
    "slippage_bps": 2.0,
    "include_funding": True,
    "notes": "SYNTHETIC test cost assumptions",
}
ZERO_COSTS = {**COSTS, "taker_fee_bps": 0.0, "maker_fee_bps": 0.0, "slippage_bps": 0.0}


def spec_doc(
    strategy_id: str,
    entrypoint: str,
    params: dict[str, Any],
    *,
    version: str = "1.0.0",
    costs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "strategy_id": strategy_id,
        "version": version,
        "name": f"SYNTHETIC {entrypoint}",
        "family": "trend_following",
        "stage": "research_candidate",
        "instrument": {
            "symbol": "BTCUSDT",
            "base_asset": "BTC",
            "quote_asset": "USDT",
            "venue": "binance",
            "market_type": "usdm_perp",
        },
        "timeframe": "1h",
        "context_timeframe": None,
        "required_data": ["candles:1h", "funding_rates"],
        "features": [{"name": "synthetic", "feature_ref": None, "definition": "test double"}],
        "entry_rules": [
            {"rule_id": "E1", "description": "synthetic", "expression": "see code", "side": "long"}
        ],
        "exit_rules": [{"rule_id": "X1", "description": "synthetic", "expression": "see code"}],
        "stop_loss": None,
        "take_profit": None,
        "position_sizing": {"method": "fixed_fraction", "params": {}},
        "max_holding_bars": None,
        "cost_assumptions": costs or COSTS,
        "regime_constraints": {"allowed_regimes": [], "blocked_regimes": []},
        "invalidating_conditions": ["synthetic test strategy"],
        "parameters": [
            {"name": k, "value": v, "rationale": "SYNTHETIC test value", "research_ref": None}
            for k, v in params.items()
        ],
        "code_ref": {"module": MODULE, "entrypoint": entrypoint, "code_commit": "synthetic"},
        "research_finding_ids": [],
        "parent_version": None,
        "change_reason": None,
    }


def make_spec(strategy_id: str, entrypoint: str, params: dict[str, Any], **kw: Any) -> Any:
    return spec_from_document(spec_doc(strategy_id, entrypoint, params, **kw), notes="SYNTHETIC")


# ----------------------------------------------------------------------------- data
def synthetic_candles(
    n: int, seed: int, *, drift: float = 0.0, vol: float = 0.006, trend_len: int = 0
) -> pl.DataFrame:
    """SYNTHETIC 1h candles: GBM; with ``trend_len`` alternating up/down trend segments."""
    rng = np.random.default_rng(seed)
    mu = np.full(n, drift)
    if trend_len:
        seg = (np.arange(n) // trend_len) % 2
        mu = mu + np.where(seg == 0, 0.0025, -0.0025)
    r = mu + vol * rng.standard_normal(n)
    close = 40_000.0 * np.exp(np.cumsum(r))
    open_ = np.concatenate([[40_000.0], close[:-1]])
    wig = np.abs(rng.standard_normal(n)) * vol * close * 0.5
    high = np.maximum(open_, close) + wig
    low = np.minimum(open_, close) - wig
    vol_base = 500 + 200 * rng.random(n)
    times = [START + timedelta(hours=i) for i in range(n)]
    return pl.DataFrame(
        {
            "open_time": times,
            "close_time": [t + timedelta(hours=1) for t in times],
            "open": np.round(open_, 1),
            "high": np.round(high, 1),
            "low": np.round(low, 1),
            "close": np.round(close, 1),
            "volume": vol_base,
            "quote_volume": vol_base * close,
            "trade_count": np.full(n, 1000, dtype=np.int64),
            "taker_buy_base": vol_base * 0.5,
            "taker_buy_quote": vol_base * 0.5 * close,
            "source": ["synthetic"] * n,
            "source_uri": ["synthetic://validation-tests"] * n,
            "ingested_at": times,
        }
    ).with_columns(pl.col("open_time", "close_time", "ingested_at").cast(UTC_US))


def synthetic_funding(candles: pl.DataFrame, rate: float = 0.0001) -> pl.DataFrame:
    times = [t for t in candles["open_time"].to_list() if t.hour % 8 == 0]
    return pl.DataFrame(
        {
            "funding_time": times,
            "calc_time": [t + timedelta(milliseconds=5) for t in times],
            "funding_interval_hours": [8] * len(times),
            "funding_rate": [rate] * len(times),
            "source_uri": ["synthetic://validation-tests"] * len(times),
        }
    ).with_columns(pl.col("funding_time", "calc_time").cast(UTC_US))


def synthetic_regime(candles: pl.DataFrame, seg: int = 500) -> pl.DataFrame:
    names = np.array(["bullish_low_vol", "bearish_high_vol", "sideways_low_vol"])
    idx = (np.arange(candles.height) // seg) % 3
    return pl.DataFrame({"close_time": candles["close_time"], "regime_label": names[idx].tolist()})


def strategy_data(candles: pl.DataFrame) -> StrategyData:
    """In-memory SYNTHETIC StrategyData (pure-function tests, no DB)."""
    return StrategyData(
        instrument_id=PERP_ID,
        timeframe="1h",
        candles=candles,
        funding=synthetic_funding(candles),
        regime=synthetic_regime(candles),
        dataset_refs=[
            {
                "dataset_id": "synthetic.candles",
                "dataset_version": 1,
                "content_hash": "0" * 64,
                "uri": "synthetic",
            }
        ],
    )


def write_datasets(
    conn: psycopg.Connection[Any], store: DatasetStore, candles: pl.DataFrame
) -> None:
    """Store SYNTHETIC candles (1h + 4h) and funding in the (temporary) test DB / data dir."""
    store.write(
        conn,
        dataset_id="candles.binance.usdm_perp.BTCUSDT.1h",
        dataset_kind="candles",
        layer="normalized",
        frame=candles,
        schema_version="candles/1",
        sort_by=["open_time"],
        time_column="open_time",
        instrument_id=PERP_ID,
        timeframe="1h",
        metadata={"synthetic": True},
    )
    store.write(
        conn,
        dataset_id="candles.binance.usdm_perp.BTCUSDT.4h",
        dataset_kind="candles",
        layer="normalized",
        frame=resample_candles(candles, "1h", "4h"),
        schema_version="candles/1",
        sort_by=["open_time"],
        time_column="open_time",
        instrument_id=PERP_ID,
        timeframe="4h",
        metadata={"synthetic": True},
    )
    store.write(
        conn,
        dataset_id="funding_rates.binance.usdm_perp.BTCUSDT",
        dataset_kind="funding_rates",
        layer="normalized",
        frame=synthetic_funding(candles),
        schema_version="funding/1",
        sort_by=["funding_time"],
        time_column="funding_time",
        instrument_id=PERP_ID,
        metadata={"synthetic": True},
    )


def hours(h: int) -> datetime:
    return START + timedelta(hours=h)


# ----------------------------------------------------------------------------- paper evidence
def _prov(t: datetime) -> dict[str, Any]:
    from quantlab.common.provenance import provenance  # noqa: PLC0415

    return provenance("engine07.synthetic_test", "1.0.0", created_at=t, notes="SYNTHETIC")


def _perf(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        k: None
        for k in (
            "net_return",
            "gross_return",
            "cagr",
            "profit_factor",
            "max_drawdown",
            "sharpe",
            "sortino",
            "win_rate",
            "avg_win",
            "avg_loss",
            "expectancy",
            "exposure",
            "turnover",
            "fees_paid",
            "slippage_paid",
            "funding_paid",
        )
    }
    return {**base, "trade_count": 0, "bars": 0, **kw}


def paper_trade(
    strategy_id: str, version: str, i: int, entry: datetime, pnl: float, *, mode: str = "paper"
) -> Any:
    """SYNTHETIC paper TradeOutcome (what Engine 07 must publish)."""
    from quantlab.common.timeutils import to_iso_z  # noqa: PLC0415
    from quantlab.contracts import from_payload  # noqa: PLC0415
    from quantlab.contracts.generated.trade_outcome_schema import TradeOutcome  # noqa: PLC0415

    exit_ = entry + timedelta(hours=3)
    return from_payload(
        TradeOutcome,
        {
            "schema_version": "1.0.0",
            "outcome_id": f"to_syn_{strategy_id}_{version}_{mode}_{i}",
            "strategy": {"strategy_id": strategy_id, "strategy_version": version},
            "mode": mode,
            "instrument": {
                "symbol": "BTCUSDT",
                "base_asset": "BTC",
                "quote_asset": "USDT",
                "venue": "binance",
                "market_type": "usdm_perp",
            },
            "direction": "long",
            "entry_time": to_iso_z(entry),
            "exit_time": to_iso_z(exit_),
            "entry_price": "40000.0",
            "exit_price": "40010.0",
            "quantity": "0.010",
            "gross_pnl_quote": pnl + 0.5,
            "fees_quote": 0.4,
            "slippage_quote": 0.1,
            "funding_quote": 0.0,
            "net_pnl_quote": pnl,
            "return_pct": pnl / 4.0,
            "holding_bars": 3,
            "regime_label_at_entry": None,
            "exit_reason": "signal",
            "signal_ids": [],
            "order_ids": [],
            "provenance": _prov(exit_),
        },
    )


def health_report(
    strategy_id: str,
    version: str,
    i: int,
    start: datetime,
    end: datetime,
    *,
    status: str = "healthy",
    action: str = "none",
    max_dd: float = 0.03,
    z: float = 0.5,
) -> Any:
    """SYNTHETIC paper StrategyHealthReport (what Engine 07 must publish)."""
    from quantlab.common.timeutils import to_iso_z  # noqa: PLC0415
    from quantlab.contracts import from_payload  # noqa: PLC0415
    from quantlab.contracts.generated.strategy_health_report_schema import (  # noqa: PLC0415
        StrategyHealthReport,
    )

    return from_payload(
        StrategyHealthReport,
        {
            "schema_version": "1.0.0",
            "report_id": f"shr_syn_{strategy_id}_{version}_{i}",
            "strategy": {"strategy_id": strategy_id, "strategy_version": version},
            "mode": "paper",
            "period": {"start": to_iso_z(start), "end": to_iso_z(end)},
            "observed_metrics": _perf(max_drawdown=max_dd),
            "expected_metrics": None,
            "status": status,
            "deviations": [
                {
                    "metric": "net_return",
                    "expected": 0.01,
                    "observed": 0.0,
                    "z_score": z,
                    "message": "SYNTHETIC",
                }
            ],
            "recommended_action": action,
            "provenance": _prov(end),
        },
    )
