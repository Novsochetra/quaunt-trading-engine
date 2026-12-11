"""Registry of every metric Engine 01 derives (``FeatureDefinition`` ``name@version``).

Any formula change requires a new version; :func:`register_features` refuses to re-register an
existing ``name@version`` with a different definition.

Conventions used in formulas: ``c_t, h_t, l_t, v_t`` are close/high/low/base volume of the
closed bar ``t``; ``r_t = ln(c_t / c_{t-1})``; windows end at and include bar ``t`` unless stated
("previous n bars" = ``t-n .. t-1``). ``B`` = bars per 365-day year = 31,536,000 / interval
seconds (8760 for 1h, 2190 for 4h; crypto trades 24/7). Bars are placed on the regular
interval grid; a missing bar is null (never filled) and any window touching it is null.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.provenance import provenance
from quantlab.contracts import from_payload
from quantlab.contracts.generated.feature_definition_schema import FeatureDefinition
from quantlab.market.instruments import PRODUCER_VERSION

CODE_REF_METRICS = "quantlab.market.metrics:compute_metrics"
CODE_REF_BOOK = "quantlab.market.orderbook:book_metrics"
CODE_REF_BOOK_DEPTH = "quantlab.market.orderbook:book_depth_metrics"
CODE_REF_TRADES = "quantlab.market.trades:aggregate_trade_bars"
CODE_REF_DERIV = "quantlab.market.derivatives:compute_basis"

RV_WINDOWS = (24, 72, 168, 720)
SMA_WINDOWS = (20, 50, 200)
EMA_WINDOWS = (20, 50)
ROC_WINDOWS = (24, 168)
RELVOL_WINDOWS = (24, 168)
ATR_N = 14
PCTILE_RV = 24
PCTILE_LOOKBACK = 720
COMPRESSION_PCTILE = 0.2
EXPANSION_PCTILE = 0.8


@dataclass(frozen=True)
class FeatureSpec:
    name: str
    version: int
    description: str
    formula: str
    inputs: tuple[str, ...]
    unit: str
    lookback_bars: int | None
    code_ref: str = CODE_REF_METRICS

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"

    def payload(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0.0",
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "formula": self.formula,
            "inputs": list(self.inputs),
            "unit": self.unit,
            "lookback_bars": self.lookback_bars,
            "uses_only_closed_bars": True,
            "code_ref": self.code_ref,
        }


def _candle_features() -> list[FeatureSpec]:
    f: list[FeatureSpec] = [
        FeatureSpec(
            "return_1",
            1,
            "Simple close-to-close return of the bar.",
            "c_t / c_{t-1} - 1",
            ("close",),
            "ratio",
            2,
        ),
        FeatureSpec(
            "log_return_1",
            1,
            "Log close-to-close return of the bar.",
            "r_t = ln(c_t / c_{t-1})",
            ("close",),
            "log_ratio",
            2,
        ),
        FeatureSpec(
            "hl_range_pct",
            1,
            "High-low range of the bar relative to its close.",
            "(h_t - l_t) / c_t",
            ("high", "low", "close"),
            "ratio",
            1,
        ),
        FeatureSpec(
            "true_range",
            1,
            "Wilder true range.",
            "TR_t = max(h_t - l_t, |h_t - c_{t-1}|, |l_t - c_{t-1}|)",
            ("high", "low", "close"),
            "quote_price",
            2,
        ),
        FeatureSpec(
            f"atr_{ATR_N}",
            1,
            f"Wilder average true range over {ATR_N} bars (recursive; seeded with the simple "
            f"mean of the first {ATR_N} TRs of each gap-free segment; restarts after a gap).",
            f"ATR_t = ATR_(t-1) + (TR_t - ATR_(t-1)) / {ATR_N}; "
            f"seed = mean(TR over first {ATR_N} bars of segment)",
            ("high", "low", "close"),
            "quote_price",
            ATR_N + 1,
        ),
        FeatureSpec(
            f"atr_pct_{ATR_N}",
            1,
            f"ATR({ATR_N}) relative to close.",
            f"atr_{ATR_N}_t / c_t",
            ("high", "low", "close"),
            "ratio",
            ATR_N + 1,
        ),
        FeatureSpec(
            "taker_buy_ratio",
            1,
            "Share of base volume bought by takers (aggressor = buyer). Null if volume = 0.",
            "taker_buy_base_t / v_t",
            ("taker_buy_base", "volume"),
            "ratio",
            1,
        ),
    ]
    for n in RV_WINDOWS:
        f.append(
            FeatureSpec(
                f"realized_vol_{n}",
                1,
                f"Annualised realized volatility: sample std (ddof=1) of the last {n} log "
                "returns times sqrt(B).",
                f"sqrt(B) * std_{{ddof=1}}(r_(t-{n - 1}) .. r_t)",
                ("close",),
                "annualized_ratio",
                n + 1,
            )
        )
    for n in SMA_WINDOWS:
        f.append(
            FeatureSpec(
                f"sma_{n}",
                1,
                f"Simple moving average of close over {n} bars.",
                f"mean(c_(t-{n - 1}) .. c_t)",
                ("close",),
                "quote_price",
                n,
            )
        )
        f.append(
            FeatureSpec(
                f"dist_sma_{n}",
                1,
                f"Distance of close from its {n}-bar SMA.",
                f"c_t / sma_{n}_t - 1",
                ("close",),
                "ratio",
                n,
            )
        )
    for n in EMA_WINDOWS:
        f.append(
            FeatureSpec(
                f"ema_{n}",
                1,
                f"Exponential moving average of close, alpha = 2/({n}+1), seeded with the SMA "
                f"of the first {n} closes of each gap-free segment.",
                f"EMA_t = EMA_(t-1) + 2/({n}+1) * (c_t - EMA_(t-1))",
                ("close",),
                "quote_price",
                n,
            )
        )
    f += [
        FeatureSpec(
            "sma_slope_50",
            1,
            "Relative change of the 50-bar SMA over 10 bars (trend slope).",
            "sma_50_t / sma_50_(t-10) - 1",
            ("close",),
            "ratio",
            60,
        ),
        FeatureSpec(
            "ema_slope_20",
            1,
            "Relative change of the 20-bar EMA over 5 bars.",
            "ema_20_t / ema_20_(t-5) - 1",
            ("close",),
            "ratio",
            25,
        ),
    ]
    for n in ROC_WINDOWS:
        f.append(
            FeatureSpec(
                f"roc_{n}",
                1,
                f"Rate of change (momentum) over {n} bars.",
                f"c_t / c_(t-{n}) - 1",
                ("close",),
                "ratio",
                n + 1,
            )
        )
    for n in RELVOL_WINDOWS:
        f.append(
            FeatureSpec(
                f"relative_volume_{n}",
                1,
                f"Bar volume relative to the mean volume of the previous {n} bars.",
                f"v_t / mean(v_(t-{n}) .. v_(t-1))",
                ("volume",),
                "ratio",
                n + 1,
            )
        )
    f += [
        FeatureSpec(
            "volume_zscore_168",
            1,
            "Z-score of bar volume vs the previous 168 bars (ddof=1).",
            "(v_t - mean(v_(t-168)..v_(t-1))) / std(v_(t-168)..v_(t-1))",
            ("volume",),
            "zscore",
            169,
        ),
        FeatureSpec(
            f"realized_vol_{PCTILE_RV}_pctile_{PCTILE_LOOKBACK}",
            1,
            f"Percentile of the current realized_vol_{PCTILE_RV} within its previous "
            f"{PCTILE_LOOKBACK} values (past only; null unless all {PCTILE_LOOKBACK} exist).",
            f"(1/{PCTILE_LOOKBACK}) * #{{k in 1..{PCTILE_LOOKBACK}: "
            f"rv{PCTILE_RV}_(t-k) <= rv{PCTILE_RV}_t}}",
            ("close",),
            "fraction",
            PCTILE_RV + 1 + PCTILE_LOOKBACK,
        ),
        FeatureSpec(
            "vol_compression_flag",
            1,
            f"1 when realized_vol_{PCTILE_RV} is in the bottom {COMPRESSION_PCTILE:.0%} of its "
            f"trailing {PCTILE_LOOKBACK}-bar history (compression), else 0; null if unknown.",
            f"1[realized_vol_{PCTILE_RV}_pctile_{PCTILE_LOOKBACK}_t <= {COMPRESSION_PCTILE}]",
            ("close",),
            "flag",
            PCTILE_RV + 1 + PCTILE_LOOKBACK,
        ),
        FeatureSpec(
            "vol_expansion_flag",
            1,
            f"1 when realized_vol_{PCTILE_RV} is in the top {1 - EXPANSION_PCTILE:.0%} of its "
            f"trailing {PCTILE_LOOKBACK}-bar history (expansion), else 0; null if unknown.",
            f"1[realized_vol_{PCTILE_RV}_pctile_{PCTILE_LOOKBACK}_t >= {EXPANSION_PCTILE}]",
            ("close",),
            "flag",
            PCTILE_RV + 1 + PCTILE_LOOKBACK,
        ),
    ]
    return f


BOOK_BANDS_BPS = (10, 50)


def _book_features() -> list[FeatureSpec]:
    f = [
        FeatureSpec(
            "mid_price",
            1,
            "Order book mid price.",
            "(best_bid + best_ask) / 2",
            ("order_book",),
            "quote_price",
            0,
            CODE_REF_BOOK,
        ),
        FeatureSpec(
            "spread_bps",
            1,
            "Quoted bid-ask spread relative to mid.",
            "(best_ask - best_bid) / mid * 1e4",
            ("order_book",),
            "bps",
            0,
            CODE_REF_BOOK,
        ),
    ]
    for b in BOOK_BANDS_BPS:
        f.append(
            FeatureSpec(
                f"depth_imbalance_{b}bps",
                1,
                f"Notional order book imbalance within {b} bps of mid.",
                f"(bid_notional_{b} - ask_notional_{b}) / (bid_notional_{b} + ask_notional_{b}); "
                f"x_notional_{b} = sum(price*qty) over levels with |price/mid - 1| <= {b}e-4",
                ("order_book",),
                "ratio",
                0,
                CODE_REF_BOOK,
            )
        )
        f.append(
            FeatureSpec(
                f"depth_notional_{b}bps",
                1,
                f"Total (bid + ask) quote notional resting within {b} bps of mid.",
                f"bid_notional_{b} + ask_notional_{b}",
                ("order_book",),
                "quote",
                0,
                CODE_REF_BOOK,
            )
        )
    f.append(
        FeatureSpec(
            "book_depth_imbalance_1pct",
            1,
            "Imbalance of cumulative notional within 1% of price from Binance bookDepth "
            "archive (USD-M), per published observation.",
            "(notional(-1%) - notional(+1%)) / (notional(-1%) + notional(+1%))",
            ("bookDepth",),
            "ratio",
            0,
            CODE_REF_BOOK_DEPTH,
        )
    )
    return f


def _flow_features() -> list[FeatureSpec]:
    return [
        FeatureSpec(
            "trade_flow_imbalance",
            1,
            "Aggressor imbalance of a bar from aggTrades: taker-buy minus taker-sell base "
            "volume over total (is_buyer_maker=false -> buyer is aggressor).",
            "(buy_volume - sell_volume) / (buy_volume + sell_volume)",
            ("agg_trades",),
            "ratio",
            1,
            CODE_REF_TRADES,
        ),
        FeatureSpec(
            "basis_bps",
            1,
            "Perpetual-minus-spot basis at the same bar close (point-in-time aligned).",
            "(perp_close_t - spot_close_t) / spot_close_t * 1e4",
            ("perp_close", "spot_close"),
            "bps",
            1,
            CODE_REF_DERIV,
        ),
    ]


CANDLE_FEATURES: tuple[FeatureSpec, ...] = tuple(_candle_features())
BOOK_FEATURES: tuple[FeatureSpec, ...] = tuple(_book_features())
FLOW_FEATURES: tuple[FeatureSpec, ...] = tuple(_flow_features())
ALL_FEATURES: tuple[FeatureSpec, ...] = CANDLE_FEATURES + BOOK_FEATURES + FLOW_FEATURES
FEATURES_BY_NAME: dict[str, FeatureSpec] = {f.name: f for f in ALL_FEATURES}


class FeatureVersionConflictError(RuntimeError):
    pass


_SEMANTIC = ("description", "formula", "inputs", "unit", "lookback_bars", "code_ref")


def register_features(
    conn: psycopg.Connection[Any], specs: tuple[FeatureSpec, ...] = ALL_FEATURES
) -> list[str]:
    """Register feature definitions (table ``feature_definitions`` + contract store).

    Idempotent; raises :class:`FeatureVersionConflictError` if ``name@version`` exists with a
    different definition (bump the version instead). Returns newly registered refs.
    """
    added: list[str] = []
    for spec in specs:
        existing = contract_store.get(conn, FeatureDefinition, spec.ref)
        body = spec.payload()
        if existing is not None:
            old = existing.model_dump(mode="json")
            diff = [k for k in _SEMANTIC if old.get(k) != body.get(k)]
            if diff:
                raise FeatureVersionConflictError(
                    f"{spec.ref} already registered with different {diff}; bump the version"
                )
            continue
        model = from_payload(
            FeatureDefinition,
            {**body, "provenance": provenance("engine01.market.features", PRODUCER_VERSION)},
        )
        contract_store.publish(conn, model)
        conn.execute(
            """INSERT INTO feature_definitions (name, version, payload) VALUES (%s, %s, %s)
               ON CONFLICT (name, version) DO NOTHING""",
            (spec.name, spec.version, Jsonb(model.model_dump(mode="json"))),
        )
        added.append(spec.ref)
    return added
