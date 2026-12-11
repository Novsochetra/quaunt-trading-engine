"""Strategy implementations (research candidates, not assumptions of profitability).

Every threshold is a *parameter of the versioned specification* (``strategy/specs/*.json``,
each with a rationale and research reference); nothing here has a default value. Entry and
exit rules below are the executable form of the spec's ``entry_rules`` / ``exit_rules``
(rule ids match). One action per bar: a reversal is an exit, then an entry decided at a later
bar close.

* ``RegimeAwareTrend`` (BTC-001) - EMA trend + 4h context trend + 24h momentum, regime
  direction agreement, ATR stop, max holding, volatility-targeted size.
* ``BollingerMeanReversion`` (BTC-002) - fade +/- z standard deviations from the SMA.
* ``DonchianBreakout`` (BTC-003) - close beyond the previous n-bar channel; exit on the
  shorter opposite channel.
* ``TimeSeriesMomentum`` (BTC-004) - sign of the n-bar return.
* ``BuyAndHold`` (BENCH-001) - long from the first decision bar to the end (benchmark).
"""

from __future__ import annotations

from typing import ClassVar

import polars as pl

from quantlab.strategy.base import (
    HOLD,
    Decision,
    FeatureInputs,
    Params,
    PositionView,
    Row,
    SignalFeature,
    max_holding_exit,
    p_bool,
    p_float,
    p_int,
)
from quantlab.strategy.features import (
    attach_context_trend,
    bollinger_z,
    donchian,
    ema,
    roc,
    vol_target_exposure,
)

ATR = SignalFeature("atr_14", "quote_price", "atr_14@1")
RV = SignalFeature("realized_vol_168", "annualized_vol", "realized_vol_168@1")


def _optional_int(params: Params, name: str) -> int | None:
    v = params.get(name)
    if v is None or (isinstance(v, int | float) and not isinstance(v, bool) and v <= 0):
        return None
    return p_int(params, name)


class RegimeAwareTrend:
    """BTC-001. Rules (spec rule ids):

    * ``L1`` ema_fast > ema_slow, ``L2`` ctx_trend == +1 (last closed 4h close above its
      SMA), ``L3`` momentum (roc over ``momentum_bars``) > 0, ``L4`` regime label is
      ``bullish_*`` (if ``require_regime_direction``) -> enter long.
    * ``S1..S4`` mirror image -> enter short (if ``allow_short``).
    * ``C1`` no entry within ``reentry_cooldown_bars`` after a stop-loss exit.
    * Exits: ``X1`` ema_fast crosses back (long: fast < slow), ``X2`` context trend flips
      against the position, ``X3`` max holding; protective stop ``atr_stop_mult`` x ATR(14)
      of the signal bar from the entry fill (simulated intrabar).
    * Size: ``min(max_leverage, target_vol_annual / realized_vol_168)`` of equity.
    """

    required_params: ClassVar[tuple[str, ...]] = (
        "ema_fast_bars",
        "ema_slow_bars",
        "ctx_sma_bars",
        "momentum_bars",
        "atr_stop_mult",
        "max_holding_bars",
        "target_vol_annual",
        "max_leverage",
        "reentry_cooldown_bars",
        "allow_short",
        "require_regime_direction",
    )
    signal_features: ClassVar[tuple[SignalFeature, ...]] = (
        SignalFeature("ema_fast", "quote_price", "strat_ema@1"),
        SignalFeature("ema_slow", "quote_price", "strat_ema@1"),
        SignalFeature("ctx_trend", "sign", "strat_ctx_trend@1"),
        SignalFeature("momentum", "ratio", "strat_roc@1"),
        SignalFeature("size_exposure", "fraction_of_equity", "strat_vol_target_exposure@1"),
        ATR,
        RV,
    )

    def features(self, frame: pl.DataFrame, params: Params, inputs: FeatureInputs) -> pl.DataFrame:
        frame = attach_context_trend(
            frame, inputs.context, inputs.context_timeframe, p_int(params, "ctx_sma_bars")
        )
        return frame.with_columns(
            ema(frame, p_int(params, "ema_fast_bars")).alias("ema_fast"),
            ema(frame, p_int(params, "ema_slow_bars")).alias("ema_slow"),
            roc(frame, p_int(params, "momentum_bars")).alias("momentum"),
            vol_target_exposure(
                frame, p_float(params, "target_vol_annual"), p_float(params, "max_leverage")
            ).alias("size_exposure"),
        )

    def decide(self, row: Row, pos: PositionView, params: Params) -> Decision:
        timeout = max_holding_exit(pos, p_int(params, "max_holding_bars"))
        if timeout is not None:
            return timeout
        if not row.ready(
            "ema_fast", "ema_slow", "ctx_trend", "momentum", "atr_14", "size_exposure"
        ):
            return Decision("hold", pos.exposure, "features unavailable (warm-up or data gap)")
        fast, slow, ctx = row.f("ema_fast"), row.f("ema_slow"), row.f("ctx_trend")
        if pos.side > 0:
            if fast < slow:
                return Decision("exit_long", 0.0, "ema_fast < ema_slow", ("X1",))
            if ctx < 0:
                return Decision("exit_long", 0.0, "4h context trend turned down", ("X2",))
            return Decision("hold", pos.exposure, "long trend intact")
        if pos.side < 0:
            if fast > slow:
                return Decision("exit_short", 0.0, "ema_fast > ema_slow", ("X1",))
            if ctx > 0:
                return Decision("exit_short", 0.0, "4h context trend turned up", ("X2",))
            return Decision("hold", pos.exposure, "short trend intact")
        cooldown = p_int(params, "reentry_cooldown_bars")
        if (
            pos.last_exit_reason == "stop_loss"
            and pos.bars_since_exit is not None
            and pos.bars_since_exit < cooldown
        ):
            return Decision("hold", 0.0, f"cooldown after stop-loss ({cooldown} bars)", ("C1",))
        label = row.s("regime_label") or "unknown"
        need_regime = p_bool(params, "require_regime_direction")
        mom = row.f("momentum")
        size = row.f("size_exposure")
        stop = p_float(params, "atr_stop_mult") * row.f("atr_14")
        if fast > slow and ctx > 0 and mom > 0 and (not need_regime or label.startswith("bullish")):
            return Decision(
                "enter_long",
                size,
                "1h EMA trend up, 4h context up, 24h momentum > 0, regime bullish",
                ("L1", "L2", "L3", "L4"),
                stop_distance=stop,
            )
        if (
            p_bool(params, "allow_short")
            and fast < slow
            and ctx < 0
            and mom < 0
            and (not need_regime or label.startswith("bearish"))
        ):
            return Decision(
                "enter_short",
                -size,
                "1h EMA trend down, 4h context down, 24h momentum < 0, regime bearish",
                ("S1", "S2", "S3", "S4"),
                stop_distance=stop,
            )
        return HOLD


class BollingerMeanReversion:
    """BTC-002 baseline: ``L1`` z <= -entry_z -> long; ``S1`` z >= entry_z -> short;
    exits ``X1`` z crosses back through -/+exit_z toward the mean, ``X2`` max holding;
    ATR stop; fixed fraction of equity."""

    required_params: ClassVar[tuple[str, ...]] = (
        "bb_bars",
        "entry_z",
        "exit_z",
        "atr_stop_mult",
        "max_holding_bars",
        "position_fraction",
        "allow_short",
    )
    signal_features: ClassVar[tuple[SignalFeature, ...]] = (
        SignalFeature("bb_z", "zscore", "strat_bollinger_z@1"),
        ATR,
    )

    def features(self, frame: pl.DataFrame, params: Params, inputs: FeatureInputs) -> pl.DataFrame:
        return frame.with_columns(bollinger_z(frame, p_int(params, "bb_bars")).alias("bb_z"))

    def decide(self, row: Row, pos: PositionView, params: Params) -> Decision:
        timeout = max_holding_exit(pos, _optional_int(params, "max_holding_bars"))
        if timeout is not None:
            return timeout
        if not row.ready("bb_z", "atr_14"):
            return Decision("hold", pos.exposure, "features unavailable (warm-up or data gap)")
        z, entry, exit_z = row.f("bb_z"), p_float(params, "entry_z"), p_float(params, "exit_z")
        if pos.side > 0:
            if z >= -exit_z:
                return Decision("exit_long", 0.0, "z reverted toward the mean", ("X1",))
            return Decision("hold", pos.exposure, "waiting for reversion")
        if pos.side < 0:
            if z <= exit_z:
                return Decision("exit_short", 0.0, "z reverted toward the mean", ("X1",))
            return Decision("hold", pos.exposure, "waiting for reversion")
        frac = p_float(params, "position_fraction")
        stop = p_float(params, "atr_stop_mult") * row.f("atr_14")
        if z <= -entry:
            return Decision("enter_long", frac, f"z <= -{entry}", ("L1",), stop_distance=stop)
        if z >= entry and p_bool(params, "allow_short"):
            return Decision("enter_short", -frac, f"z >= {entry}", ("S1",), stop_distance=stop)
        return HOLD


class DonchianBreakout:
    """BTC-003 baseline: ``L1`` close > highest high of previous ``entry_bars`` -> long;
    ``S1`` close < lowest low -> short; ``X1`` close beyond the opposite ``exit_bars``
    channel; ATR stop; fixed fraction."""

    required_params: ClassVar[tuple[str, ...]] = (
        "entry_bars",
        "exit_bars",
        "atr_stop_mult",
        "position_fraction",
        "allow_short",
    )
    signal_features: ClassVar[tuple[SignalFeature, ...]] = (
        SignalFeature("dc_entry_high", "quote_price", "strat_donchian_high@1"),
        SignalFeature("dc_entry_low", "quote_price", "strat_donchian_low@1"),
        SignalFeature("dc_exit_high", "quote_price", "strat_donchian_high@1"),
        SignalFeature("dc_exit_low", "quote_price", "strat_donchian_low@1"),
        ATR,
    )

    def features(self, frame: pl.DataFrame, params: Params, inputs: FeatureInputs) -> pl.DataFrame:
        eh, el = donchian(frame, p_int(params, "entry_bars"))
        xh, xl = donchian(frame, p_int(params, "exit_bars"))
        return frame.with_columns(
            eh.alias("dc_entry_high"),
            el.alias("dc_entry_low"),
            xh.alias("dc_exit_high"),
            xl.alias("dc_exit_low"),
        )

    def decide(self, row: Row, pos: PositionView, params: Params) -> Decision:
        cols = ("dc_entry_high", "dc_entry_low", "dc_exit_high", "dc_exit_low", "atr_14")
        if not row.ready(*cols):
            return Decision("hold", pos.exposure, "features unavailable (warm-up or data gap)")
        c = row.f("close")
        if pos.side > 0:
            if c < row.f("dc_exit_low"):
                return Decision("exit_long", 0.0, "close below exit channel low", ("X1",))
            return Decision("hold", pos.exposure, "breakout intact")
        if pos.side < 0:
            if c > row.f("dc_exit_high"):
                return Decision("exit_short", 0.0, "close above exit channel high", ("X1",))
            return Decision("hold", pos.exposure, "breakdown intact")
        frac = p_float(params, "position_fraction")
        stop = p_float(params, "atr_stop_mult") * row.f("atr_14")
        if c > row.f("dc_entry_high"):
            return Decision(
                "enter_long", frac, "close above entry channel high", ("L1",), stop_distance=stop
            )
        if c < row.f("dc_entry_low") and p_bool(params, "allow_short"):
            return Decision(
                "enter_short", -frac, "close below entry channel low", ("S1",), stop_distance=stop
            )
        return HOLD


class TimeSeriesMomentum:
    """BTC-004 baseline: ``L1`` roc(lookback) > 0 -> long, ``S1`` < 0 -> short; ``X1`` exit
    when the sign flips (re-entry on the opposite side at a later bar). No stop."""

    required_params: ClassVar[tuple[str, ...]] = (
        "lookback_bars",
        "position_fraction",
        "allow_short",
    )
    signal_features: ClassVar[tuple[SignalFeature, ...]] = (
        SignalFeature("tsmom", "ratio", "strat_roc@1"),
    )

    def features(self, frame: pl.DataFrame, params: Params, inputs: FeatureInputs) -> pl.DataFrame:
        return frame.with_columns(roc(frame, p_int(params, "lookback_bars")).alias("tsmom"))

    def decide(self, row: Row, pos: PositionView, params: Params) -> Decision:
        if not row.ready("tsmom"):
            return Decision("hold", pos.exposure, "features unavailable (warm-up or data gap)")
        m = row.f("tsmom")
        if pos.side > 0:
            return (
                Decision("exit_long", 0.0, "momentum <= 0", ("X1",))
                if m <= 0
                else Decision("hold", pos.exposure, "momentum > 0")
            )
        if pos.side < 0:
            return (
                Decision("exit_short", 0.0, "momentum >= 0", ("X1",))
                if m >= 0
                else Decision("hold", pos.exposure, "momentum < 0")
            )
        frac = p_float(params, "position_fraction")
        if m > 0:
            return Decision("enter_long", frac, "lookback return > 0", ("L1",))
        if m < 0 and p_bool(params, "allow_short"):
            return Decision("enter_short", -frac, "lookback return < 0", ("S1",))
        return HOLD


class BuyAndHold:
    """BENCH-001 benchmark: ``L1`` enter long at the first decision bar; never exits (the
    engine closes it at the end of the window, ``end_of_data``)."""

    required_params: ClassVar[tuple[str, ...]] = ("position_fraction",)
    signal_features: ClassVar[tuple[SignalFeature, ...]] = ()

    def features(self, frame: pl.DataFrame, params: Params, inputs: FeatureInputs) -> pl.DataFrame:
        return frame

    def decide(self, row: Row, pos: PositionView, params: Params) -> Decision:
        if pos.side != 0:
            return Decision("hold", pos.exposure, "benchmark holds")
        if pos.bars_since_exit is not None:
            return HOLD  # never re-enter after a forced exit
        return Decision(
            "enter_long", p_float(params, "position_fraction"), "benchmark entry", ("L1",)
        )
