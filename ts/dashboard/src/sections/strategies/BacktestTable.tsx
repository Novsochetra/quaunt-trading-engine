import type { Json } from "../../data/api";
import { formatDate, formatUtc, humanize, metricsSummary } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { type Column, DataTable } from "../../ui/DataTable";

function costsText(costs: Json): string {
  if (!costs) {
    return "—";
  }

  const funding = costs.include_funding ? ", funding" : "";

  return `taker ${costs.taker_fee_bps} bps, slip ${costs.slippage_bps} bps${funding}`;
}

const COLUMNS: Column[] = [
  ["Run", (run) => <code>{run.run_id}</code>],
  ["Strategy", (run) => `${run.strategy_id}@${run.version}`],
  ["Engine / purpose", (run) => `${run.engine} / ${humanize(run.purpose)}`],
  ["Period", (run) => `${formatDate(run.time_start)} → ${formatDate(run.time_end)}`],
  ["Status", (run) => <Badge status={run.status} />],
  ["Metrics (after costs)", (run) => (run.metrics ? metricsSummary(run.metrics) : (run.error ?? "—"))],
  ["Costs", (run) => costsText(run.cost_assumptions)],
  ["Seed", (run) => run.random_seed ?? "—"],
  ["Recorded", (run) => formatUtc(run.created_at)],
];

export function BacktestTable({ runs }: { runs: Json[] }) {
  return <DataTable columns={COLUMNS} rows={runs} emptyText="No backtest runs recorded." />;
}
