import {
  formatDate,
  formatDecimal,
  formatNumber,
  formatPercent,
  formatUtc,
  humanize,
  instrumentLabel,
  metricsSummary,
  strategyLabel,
} from "../../lib/format";
import { Badge } from "../../ui/Badge";
import type { Column } from "../../ui/DataTable";
import { Side, SignedNumber } from "../../ui/Signed";

export const POSITION_COLUMNS: Column[] = [
  ["Mode", ({ payload }) => payload?.mode],
  ["Instrument", ({ payload }) => instrumentLabel(payload?.instrument)],
  ["Strategy", ({ payload }) => strategyLabel(payload?.strategy)],
  ["Quantity", ({ payload }) => formatDecimal(payload?.quantity)],
  [
    "Entry / mark",
    ({ payload }) => `${formatDecimal(payload?.avg_entry_price)} / ${formatDecimal(payload?.mark_price)}`,
  ],
  ["Unrealized PnL", ({ payload }) => <SignedNumber value={payload?.unrealized_pnl_quote} />],
  ["Realized PnL", ({ payload }) => <SignedNumber value={payload?.realized_pnl_quote} />],
  [
    "Reconciled",
    ({ payload }) => (payload?.reconciled ? <Badge status="ok" /> : <Badge status="unreconciled" tone="serious" />),
  ],
  ["As of", ({ payload }) => formatUtc(payload?.as_of)],
];

export const ORDER_COLUMNS: Column[] = [
  ["Updated", ({ payload }) => formatUtc(payload?.updated_at)],
  ["Mode", ({ payload }) => payload?.mode],
  ["Instrument", ({ payload }) => instrumentLabel(payload?.instrument)],
  [
    "Side / type",
    ({ payload }) => (
      <>
        <Side side={payload?.side} /> {payload?.order_type}
      </>
    ),
  ],
  ["Qty (filled)", ({ payload }) => `${formatDecimal(payload?.quantity)} (${formatDecimal(payload?.filled_quantity)})`],
  ["Avg fill", ({ payload }) => formatDecimal(payload?.avg_fill_price)],
  ["Fills", ({ payload }) => payload?.fills.length ?? 0],
  ["Status", ({ payload }) => <Badge status={payload?.status ?? "invalid"} />],
  ["Client order id", ({ payload, record_key }) => <code>{payload?.client_order_id ?? record_key}</code>],
];

export const TRADE_COLUMNS: Column[] = [
  ["Exit", (trade) => formatUtc(trade.exit_time)],
  ["Strategy", (trade) => strategyLabel(trade.strategy)],
  ["Mode", (trade) => trade.mode],
  ["Direction", (trade) => <Side side={trade.direction} />],
  ["Entry → exit", (trade) => `${formatDecimal(trade.entry_price)} → ${formatDecimal(trade.exit_price)}`],
  ["Net PnL", (trade) => <SignedNumber value={trade.net_pnl_quote} />],
  [
    "Costs (fee/slip/fund)",
    (trade) =>
      [trade.fees_quote, trade.slippage_quote, trade.funding_quote].map((cost) => formatNumber(cost)).join(" / "),
  ],
  ["Exit reason", (trade) => humanize(trade.exit_reason)],
  ["Regime at entry", (trade) => humanize(trade.regime_label_at_entry ?? "unknown")],
];

export const HEALTH_COLUMNS: Column[] = [
  ["Strategy", ({ payload }) => strategyLabel(payload?.strategy)],
  ["Mode", ({ payload }) => payload?.mode],
  [
    "Period",
    ({ payload }) => (payload ? `${formatDate(payload.period.start)} → ${formatDate(payload.period.end)}` : "—"),
  ],
  ["Status", ({ payload }) => <Badge status={payload?.status ?? "invalid"} />],
  ["Action", ({ payload }) => humanize(payload?.recommended_action)],
  ["Observed", ({ payload }) => metricsSummary(payload?.observed_metrics)],
  ["Deviations", ({ payload }) => payload?.deviations.length ?? 0],
];

export const QUALITY_COLUMNS: Column[] = [
  ["Strategy", ({ payload }) => strategyLabel(payload?.strategy)],
  ["Mode", ({ payload }) => payload?.mode],
  ["Orders", ({ payload }) => formatNumber(payload?.order_count, 0)],
  ["Fill rate", ({ payload }) => formatPercent(payload?.fill_rate)],
  [
    "Slippage bps (exp.)",
    ({ payload }) => `${formatNumber(payload?.avg_slippage_bps)} (${formatNumber(payload?.expected_slippage_bps)})`,
  ],
  ["Rejections", ({ payload }) => formatNumber(payload?.rejections, 0)],
];

export const FEEDBACK_COLUMNS: Column[] = [
  ["Task", ({ payload }) => payload?.title],
  ["Target", ({ payload }) => payload?.target_engine],
  ["Priority", ({ payload }) => payload?.priority],
  ["Status", ({ payload }) => <Badge status={payload?.status ?? "invalid"} tone="neutral" />],
];
