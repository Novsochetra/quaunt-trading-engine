"""Pure transformations of :class:`~quantlab.strategy.data.StrategyData` used by the validators.

* :func:`truncate_data` - keep only what was *available* at ``as_of`` (candles / context with
  ``close_time <= as_of``, funding with ``funding_time <= as_of``, regime labels with
  ``close_time <= as_of``). Used so that in-sample work and walk-forward parameter selection
  physically cannot read later data.
* :func:`perturb_future` - randomly perturb every observation that becomes available strictly
  after ``cut`` (seeded). The leakage checker re-runs the strategy on the perturbed data: any
  feature or decision at a bar closing at or before ``cut`` that changes is look-ahead.
* :func:`scale_costs` / :func:`scale_funding` - cost stress.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime

import numpy as np
import polars as pl

from quantlab.common.timeutils import ensure_utc
from quantlab.sim import CostModel, SlippageParams
from quantlab.strategy.data import StrategyData, classify_regime

PRICE_COLS = ("open", "high", "low", "close")
VOLUME_COLS = ("volume", "quote_volume", "taker_buy_base", "taker_buy_quote")


def truncate_data(data: StrategyData, as_of: datetime) -> StrategyData:
    t = ensure_utc(as_of)
    return dataclasses.replace(
        data,
        candles=data.candles.filter(pl.col("close_time") <= t),
        context=None if data.context is None else data.context.filter(pl.col("close_time") <= t),
        funding=None if data.funding is None else data.funding.filter(pl.col("funding_time") <= t),
        regime=None if data.regime is None else data.regime.filter(pl.col("close_time") <= t),
    )


def _perturb_bars(frame: pl.DataFrame, mask: np.ndarray, rng: np.random.Generator) -> pl.DataFrame:
    k = int(mask.sum())
    if k == 0:
        return frame
    price_f = np.ones(frame.height)
    price_f[mask] = np.exp(np.cumsum(rng.normal(0.0, 0.03, k)))
    vol_f = np.ones(frame.height)
    vol_f[mask] = rng.uniform(0.3, 3.0, k)
    pf, vf = pl.Series(price_f), pl.Series(vol_f)
    cols = [(pl.col(c) * pf).alias(c) for c in PRICE_COLS if c in frame.columns]
    cols += [(pl.col(c) * vf).alias(c) for c in VOLUME_COLS if c in frame.columns]
    return frame.with_columns(cols)


def _rotate_labels(regime: pl.DataFrame, cut: datetime) -> pl.DataFrame:
    labels = sorted({str(x) for x in regime["regime_label"].drop_nulls().to_list()} | {"unknown"})
    nxt = {a: labels[(i + 1) % len(labels)] for i, a in enumerate(labels)}
    after = regime["close_time"] > cut
    rotated = [
        (nxt[str(v) if v is not None else "unknown"] if a else v)
        for v, a in zip(regime["regime_label"].to_list(), after.to_list(), strict=True)
    ]
    return regime.with_columns(pl.Series("regime_label", rotated, dtype=pl.String))


def recompute_regime(data: StrategyData) -> StrategyData:
    """Labels recomputed from ``data``'s own candles via Engine 04 (same inputs every time)."""
    frame, _, note = classify_regime(
        data.candles,
        data.timeframe,
        context=data.context,
        context_timeframe=data.context_timeframe,
        funding=data.funding,
    )
    if note is not None:
        raise RuntimeError(note)
    return dataclasses.replace(data, regime=frame)


def perturb_future(
    data: StrategyData, cut: datetime, seed: int, *, regime_from_engine04: bool = False
) -> StrategyData:
    """Copy of ``data`` with every observation available strictly after ``cut`` perturbed.

    Candles with ``open_time >= cut`` (i.e. closing after ``cut``) get a multiplicative random
    walk on OHLC (bars stay internally consistent) and random volume factors; context bars
    closing after ``cut`` likewise; funding rates after ``cut`` are sign-flipped and tripled;
    regime labels after ``cut`` are rotated to another label - or, with
    ``regime_from_engine04``, recomputed by Engine 04 from the perturbed candles (this also
    tests the regime model's causality).
    """
    cut = ensure_utc(cut)
    rng = np.random.default_rng(seed)
    candles = _perturb_bars(data.candles, (data.candles["open_time"] >= cut).to_numpy(), rng)
    context = data.context
    if context is not None:
        context = _perturb_bars(context, (context["close_time"] > cut).to_numpy(), rng)
    funding = data.funding
    if funding is not None and funding.height:
        funding = funding.with_columns(
            pl.when(pl.col("funding_time") > cut)
            .then(pl.col("funding_rate") * -3.0)
            .otherwise(pl.col("funding_rate"))
            .alias("funding_rate")
        )
    out = dataclasses.replace(data, candles=candles, context=context, funding=funding)
    if regime_from_engine04:
        return recompute_regime(out)
    if data.regime is not None:
        out = dataclasses.replace(out, regime=_rotate_labels(data.regime, cut))
    return out


def scale_costs(costs: CostModel, m: float) -> CostModel:
    """Fees (positive ones), base slippage and the slippage model coefficients times ``m``.
    A maker rebate (negative maker fee) is not enlarged."""
    return CostModel(
        taker_fee_bps=costs.taker_fee_bps * m,
        maker_fee_bps=costs.maker_fee_bps * m if costs.maker_fee_bps > 0 else costs.maker_fee_bps,
        slippage_model=costs.slippage_model,
        slippage_bps=costs.slippage_bps * m,
        include_funding=costs.include_funding,
        params=SlippageParams(costs.params.vol_coeff * m, costs.params.impact_coeff * m),
        notes=f"cost stress x{m:g} of: {costs.notes or 'spec cost assumptions'}",
    )


def scale_funding(data: StrategyData, m: float) -> StrategyData:
    """Funding rates times ``m`` (payments and receipts alike)."""
    if data.funding is None or data.funding.height == 0:
        return data
    return dataclasses.replace(data, funding=data.funding.with_columns(pl.col("funding_rate") * m))
