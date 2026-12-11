"""Feature references usable in research experiments (``name@version``).

Three families resolve to columns of an analysis frame:

* **Base-timeframe candle features** - every Engine 01 candle feature
  (:data:`quantlab.market.features.CANDLE_FEATURES`), computed on the experiment timeframe by
  :func:`quantlab.market.metrics.compute_metrics`.
* **Higher-timeframe context** ``h4_<feature>`` / ``d1_<feature>`` - the same Engine 01 feature
  computed on 4h / 1d candles and aligned to the base bar by the *last closed* higher-timeframe
  bar (``htf.close_time <= base.close_time``); null if that bar is missing (never filled).
* **Research derivatives features** (owned by Engine 03, registered under producer
  ``engine03.research.features``) - point-in-time as-of joins of open interest / funding.

``lookback_bars`` is always expressed in *base-timeframe* bars and is what the Research Critic
uses for its static look-ahead check (labels use bars strictly after ``t``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import INTERVAL_SECONDS
from quantlab.contracts import from_payload
from quantlab.contracts.generated.feature_definition_schema import FeatureDefinition
from quantlab.market.features import CANDLE_FEATURES, FeatureSpec

PRODUCER = "engine03.research.features"
PRODUCER_VERSION = "1.0.0"
CODE_REF_RESEARCH = "quantlab.research.frames:build_feature_frame"

HTF_PREFIXES: dict[str, str] = {"h4_": "4h", "d1_": "1d"}
OI_TOLERANCE_MINUTES = 15
OI_CHANGE_BARS = 24

ResearchFeatureKind = Literal["candle", "htf", "open_interest", "funding"]


def _research_specs() -> list[FeatureSpec]:
    return [
        FeatureSpec(
            "oi_base_change_24",
            1,
            "Log change of USD-M open interest in base units (BTC) over the last 24 base bars. "
            "OI at a bar = latest 5-minute observation with observed_at <= bar close_time and "
            f"at most {OI_TOLERANCE_MINUTES} minutes old (else null, never filled).",
            "ln(OI_base(asof close_t) / OI_base(asof close_(t-24)))",
            ("open_interest_base",),
            "log_ratio",
            OI_CHANGE_BARS + 1,
            CODE_REF_RESEARCH,
        ),
        FeatureSpec(
            "oi_quote_change_24",
            1,
            "Log change of USD-M open interest notional (USDT) over the last 24 base bars "
            "(same as-of rule as oi_base_change_24; mixes position and price changes).",
            "ln(OI_quote(asof close_t) / OI_quote(asof close_(t-24)))",
            ("open_interest_quote",),
            "log_ratio",
            OI_CHANGE_BARS + 1,
            CODE_REF_RESEARCH,
        ),
        FeatureSpec(
            "funding_rate_last",
            1,
            "Most recent settled USD-M funding rate known at the bar close (calc_time <= "
            "close_t and within one funding interval + 1h; else null).",
            "funding_rate(argmax calc_time <= close_t)",
            ("funding_rate",),
            "fraction_per_interval",
            1,
            CODE_REF_RESEARCH,
        ),
    ]


RESEARCH_SPECS: tuple[FeatureSpec, ...] = tuple(_research_specs())
_CANDLE_BY_NAME: dict[str, FeatureSpec] = {f.name: f for f in CANDLE_FEATURES}
_RESEARCH_BY_NAME: dict[str, FeatureSpec] = {f.name: f for f in RESEARCH_SPECS}


@dataclass(frozen=True)
class ResolvedFeature:
    ref: str
    name: str  # column name in the analysis frame
    version: int
    kind: ResearchFeatureKind
    base_feature: str  # Engine 01 column name (candle/htf) or research feature name
    htf_timeframe: str | None
    spec: FeatureSpec

    def lookback_base_bars(self, timeframe: str) -> int | None:
        """Bars of the experiment timeframe needed (including the current bar)."""
        lb = self.spec.lookback_bars
        if lb is None:
            return None
        if self.kind != "htf" or self.htf_timeframe is None:
            return lb
        ratio = INTERVAL_SECONDS[self.htf_timeframe] // INTERVAL_SECONDS[timeframe]
        # The last closed HTF bar may end up to (ratio - 1) base bars before the base close.
        return lb * ratio + ratio - 1


class UnknownFeatureError(KeyError):
    pass


def parse_ref(ref: str) -> tuple[str, int]:
    name, sep, version = ref.partition("@")
    if not sep or not version.isdigit() or not name:
        raise UnknownFeatureError(f"invalid feature ref {ref!r} (expected name@version)")
    return name, int(version)


def resolve_feature(ref: str) -> ResolvedFeature:
    """Resolve ``name@version``; raises :class:`UnknownFeatureError` for unknown refs or
    versions (a formula change is a new version - old versions are not silently remapped)."""
    name, version = parse_ref(ref)
    for prefix, tf in HTF_PREFIXES.items():
        if name.startswith(prefix):
            base = name[len(prefix) :]
            spec = _CANDLE_BY_NAME.get(base)
            if spec is None or spec.version != version:
                break
            htf_spec = FeatureSpec(
                name,
                version,
                f"{spec.description} Computed on {tf} candles; value of the last closed {tf} "
                f"bar at the base bar close (null if that {tf} bar is missing).",
                f"{spec.formula} on {tf}; aligned: last {tf} bar with close_time <= close_t",
                spec.inputs,
                spec.unit,
                spec.lookback_bars,
                CODE_REF_RESEARCH,
            )
            return ResolvedFeature(ref, name, version, "htf", base, tf, htf_spec)
    if name in _CANDLE_BY_NAME and _CANDLE_BY_NAME[name].version == version:
        return ResolvedFeature(ref, name, version, "candle", name, None, _CANDLE_BY_NAME[name])
    if name in _RESEARCH_BY_NAME and _RESEARCH_BY_NAME[name].version == version:
        kind: ResearchFeatureKind = "funding" if name.startswith("funding") else "open_interest"
        return ResolvedFeature(ref, name, version, kind, name, None, _RESEARCH_BY_NAME[name])
    raise UnknownFeatureError(f"unknown feature ref {ref!r}")


def is_known(ref: str) -> bool:
    try:
        resolve_feature(ref)
    except UnknownFeatureError:
        return False
    return True


def register_research_features(conn: psycopg.Connection[Any], refs: list[str]) -> list[str]:
    """Register the research-owned definitions (``htf``/derivatives kinds) among ``refs`` in
    ``feature_definitions`` + contract store. Idempotent; returns newly registered refs."""
    added: list[str] = []
    for ref in refs:
        rf = resolve_feature(ref)
        if rf.kind == "candle":
            continue  # registered by Engine 01
        if contract_store.get(conn, FeatureDefinition, rf.ref) is not None:
            continue
        model = from_payload(
            FeatureDefinition,
            {**rf.spec.payload(), "provenance": provenance(PRODUCER, PRODUCER_VERSION)},
        )
        contract_store.publish(conn, model)
        conn.execute(
            """INSERT INTO feature_definitions (name, version, payload) VALUES (%s, %s, %s)
               ON CONFLICT (name, version) DO NOTHING""",
            (rf.name, rf.version, Jsonb(model.model_dump(mode="json"))),
        )
        added.append(ref)
    return added
