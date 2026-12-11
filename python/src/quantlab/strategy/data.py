"""Strategy input data: Engine 01 candles / context / funding + Engine 04 regime labels.

:func:`load_strategy_data` reads immutable dataset versions through the public
``quantlab.market.loader`` API **as of** ``end`` (only rows available at ``end``) and from the
start of the stored history, so feature warm-up is identical for any backtest window. The exact
dataset refs (id, version, SHA-256) are kept for reproducibility.

Regime labels come from :func:`quantlab.regime.classify.classify_candles` (rules model, point in
time). If Engine 04 is unavailable or fails, labels are null and the reason is recorded in
``unavailable`` - never substituted (entries of strategies with regime constraints are then
blocked, because a missing label is treated as ``'unknown'``).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from typing import Any

import polars as pl
import psycopg

from quantlab.common.datasets import DatasetStore, StoredDataset
from quantlab.common.log import get_logger, log_event
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.market import loader
from quantlab.sim import FundingEvent, to_decimal
from quantlab.strategy.base import FeatureInputs
from quantlab.strategy.features import base_frame

log = get_logger(__name__)


def instrument_id_of(spec: StrategySpecification) -> str:
    i = spec.instrument
    return f"{i.venue}:{i.market_type}:{i.symbol}"


@dataclass(frozen=True)
class StrategyData:
    instrument_id: str
    timeframe: str
    candles: pl.DataFrame  # canonical candles, base timeframe, full history available
    context_timeframe: str | None = None
    context: pl.DataFrame | None = None
    funding: pl.DataFrame | None = None  # funding_time, funding_rate (+ calc_time)
    regime: pl.DataFrame | None = None  # close_time, regime_label
    dataset_refs: list[dict[str, Any]] = field(default_factory=list)  # DatasetRef payloads
    regime_model: dict[str, Any] | None = None
    unavailable: list[str] = field(default_factory=list)

    @cached_property
    def base(self) -> pl.DataFrame:
        """Parameter-independent base frame (computed once per data object)."""
        return base_frame(
            self.candles,
            self.timeframe,
            context=self.context,
            context_timeframe=self.context_timeframe,
            regime=self.regime,
        )

    def inputs(self) -> FeatureInputs:
        return FeatureInputs(self.context, self.context_timeframe)

    def funding_events(self) -> list[FundingEvent]:
        if self.funding is None or self.funding.height == 0:
            return []
        return [
            FundingEvent(t, to_decimal(float(r)))
            for t, r in self.funding.select("funding_time", "funding_rate").iter_rows()
            if r is not None
        ]

    def funding_coverage_end(self) -> datetime | None:
        if self.funding is None or self.funding.height == 0:
            return None
        v = self.funding["funding_time"].max()
        return v if isinstance(v, datetime) else None

    def source_refs(self) -> list[dict[str, Any]]:
        return [
            {
                "kind": "dataset",
                "ref": f"{r['dataset_id']}@v{r['dataset_version']}",
                "content_hash": r["content_hash"],
                "retrieved_at": None,
            }
            for r in self.dataset_refs
        ]


def classify_regime(
    candles: pl.DataFrame,
    timeframe: str,
    *,
    context: pl.DataFrame | None,
    context_timeframe: str | None,
    funding: pl.DataFrame | None,
) -> tuple[pl.DataFrame | None, dict[str, Any] | None, str | None]:
    """(labels frame, model ref, unavailability note) via Engine 04's public API."""
    try:
        from quantlab.regime.classify import classify_candles  # noqa: PLC0415 - optional dep

        res = classify_candles(
            candles,
            timeframe,
            "rules",
            context=context,
            context_timeframe=context_timeframe,
            funding=funding,
        )
    except Exception as exc:  # Engine 04 in progress / failing: report, never substitute
        log_event(log, "regime_unavailable", level=logging.WARNING, error=str(exc))
        return None, None, f"regime_labels: {type(exc).__name__}: {exc}"
    frame = res.frame.select("close_time", pl.col("regime_label").cast(pl.String))
    return frame, {**res.model.ref(), "params_hash": res.model.params_hash}, None


def _ref(ds: StoredDataset) -> dict[str, Any]:
    return ds.ref()


def load_strategy_data(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    spec: StrategySpecification,
    *,
    end: datetime | None = None,
    with_regime: bool = True,
    pinned: Mapping[str, int] | None = None,
) -> StrategyData:
    """Load everything ``spec`` needs (see module docstring). ``pinned`` maps dataset_id ->
    dataset_version (e.g. from a ``BacktestRequest``); otherwise the latest versions are used."""
    pins = dict(pinned or {})

    def resolve(kind: str, instrument_id: str, tf: str | None = None) -> StoredDataset:
        ref = loader.resolve_dataset(conn, store, kind, instrument_id, tf)
        if ref.dataset_id in pins and pins[ref.dataset_id] != ref.dataset_version:
            ref = loader.resolve_dataset(
                conn, store, kind, instrument_id, tf, version=pins[ref.dataset_id]
            )
        return ref

    inst = instrument_id_of(spec)
    refs: list[dict[str, Any]] = []
    unavailable: list[str] = []
    cref = resolve("candles", inst, spec.timeframe)
    candles = loader.load_candles(
        conn, store, inst, spec.timeframe, version=cref.dataset_version, as_of=end
    )
    refs.append(_ref(cref))
    context = None
    ctx_tf = spec.context_timeframe
    if ctx_tf is not None:
        xref = resolve("candles", inst, ctx_tf)
        context = loader.load_candles(
            conn, store, inst, ctx_tf, version=xref.dataset_version, as_of=end
        )
        refs.append(_ref(xref))
    funding = None
    if spec.instrument.market_type == "usdm_perp":
        try:
            fref = resolve("funding_rates", inst)
            funding = loader.load_funding(
                conn, store, inst, version=fref.dataset_version, as_of=end
            )
            refs.append(_ref(fref))
        except loader.DatasetNotFoundError:
            unavailable.append("funding_rates")
    regime = model = None
    if with_regime:
        regime_ctx = context
        regime_ctx_tf = ctx_tf
        if regime_ctx is None and spec.timeframe == "1h":
            try:
                xref = resolve("candles", inst, "4h")
                regime_ctx = loader.load_candles(
                    conn, store, inst, "4h", version=xref.dataset_version, as_of=end
                )
                regime_ctx_tf = "4h"
                refs.append(_ref(xref))
            except loader.DatasetNotFoundError:
                pass
        regime, model, note = classify_regime(
            candles,
            spec.timeframe,
            context=regime_ctx,
            context_timeframe=regime_ctx_tf,
            funding=funding,
        )
        if note:
            unavailable.append(note)
    return StrategyData(
        instrument_id=inst,
        timeframe=spec.timeframe,
        candles=candles,
        context_timeframe=ctx_tf,
        context=context,
        funding=funding,
        regime=regime,
        dataset_refs=refs,
        regime_model=model,
        unavailable=unavailable,
    )
