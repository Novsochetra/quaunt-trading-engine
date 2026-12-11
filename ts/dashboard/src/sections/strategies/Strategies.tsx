import { useState } from "react";
import { formatNumber, humanize, instrumentLabel } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { ApiCard } from "../../ui/Card";
import { type Column, DataTable } from "../../ui/DataTable";
import { BacktestTable } from "./BacktestTable";
import { StrategyDetail } from "./StrategyDetail";

function strategyColumns(onSelect: (strategyId: string) => void): Column[] {
  return [
    [
      "Strategy",
      ({ strategy_id: id }) => (
        <button className="link" type="button" onClick={() => onSelect(id)}>
          {id}
        </button>
      ),
    ],
    ["Name", ({ latest }) => latest.payload?.name ?? "—"],
    ["Family", ({ latest }) => humanize(latest.payload?.family)],
    ["Latest version", ({ latest }) => latest.payload?.version ?? "—"],
    ["Stage", ({ latest }) => <Badge status={latest.payload?.stage ?? "invalid"} tone="neutral" />],
    ["Versions", (strategy) => formatNumber(strategy.version_count, 0)],
    ["Candidates", (strategy) => formatNumber(strategy.candidate_count, 0)],
    ["Validation reports", (strategy) => formatNumber(strategy.validation_report_count, 0)],
    ["Instrument", ({ latest }) => `${instrumentLabel(latest.payload?.instrument)} ${latest.payload?.timeframe ?? ""}`],
  ];
}

export function Strategies() {
  const [selectedId, setSelectedId] = useState<string | null>(null);

  return (
    <>
      <ApiCard title="Strategy specifications" path="/strategies">
        {({ items }) => (
          <DataTable
            columns={strategyColumns(setSelectedId)}
            rows={items}
            emptyText="No StrategySpecification has been published (Engine 05)."
          />
        )}
      </ApiCard>
      {selectedId ? <StrategyDetail key={selectedId} strategyId={selectedId} /> : null}
      <ApiCard title="Recent backtests (all strategies)" path="/strategies/backtests?limit=50">
        {({ items }) => <BacktestTable runs={items} />}
      </ApiCard>
    </>
  );
}
