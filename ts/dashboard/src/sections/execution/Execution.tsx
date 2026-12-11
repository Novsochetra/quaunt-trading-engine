import { type Json, validPayloads } from "../../data/api";
import { ApiCard } from "../../ui/Card";
import { LineChart } from "../../ui/Chart";
import { DataTable } from "../../ui/DataTable";
import { StatStrip, StatTile } from "../../ui/StatTile";
import { KillSwitchCard } from "../risk/KillSwitchCard";
import { KillSwitchStat } from "../shared/KillSwitchStat";
import { cumulativePnl, OUTCOMES_PATH } from "../shared/pnl";
import {
  FEEDBACK_COLUMNS,
  HEALTH_COLUMNS,
  ORDER_COLUMNS,
  POSITION_COLUMNS,
  QUALITY_COLUMNS,
  TRADE_COLUMNS,
} from "./executionColumns";
import { describeClosedTrades, describeNetPnl, describeOpenPositions } from "./executionStats";

const POSITIONS_PATH = "/execution/positions";

const byExitTime = (first: Json, second: Json) => Date.parse(first.exit_time) - Date.parse(second.exit_time);

function PaperTradingStats() {
  return (
    <StatStrip label="Paper trading at a glance">
      <StatTile label="Net PnL (derived)" href="#execution" path={OUTCOMES_PATH} describe={describeNetPnl} />
      <StatTile label="Closed trades" href="#execution" path={OUTCOMES_PATH} describe={describeClosedTrades} />
      <StatTile label="Open positions" href="#execution" path={POSITIONS_PATH} describe={describeOpenPositions} />
      <KillSwitchStat />
    </StatStrip>
  );
}

function TradeJournal({ response }: { response: Json }) {
  const trades = validPayloads(response).toSorted(byExitTime);

  return (
    <>
      {trades.length >= 2 ? (
        <>
          <h3>Cumulative net PnL (quote, after fees, slippage, funding)</h3>
          <LineChart points={cumulativePnl(trades)} label="Cumulative net PnL" height={180} />
        </>
      ) : null}
      <DataTable columns={TRADE_COLUMNS} rows={trades.toReversed()} emptyText="No TradeOutcome records exist." />
    </>
  );
}

export function Execution() {
  return (
    <>
      <PaperTradingStats />
      <ApiCard title="Paper positions" path={POSITIONS_PATH}>
        {({ items }) => (
          <DataTable
            columns={POSITION_COLUMNS}
            rows={items}
            emptyText="No PositionSnapshot records exist (Engine 07 paper trading has not run)."
          />
        )}
      </ApiCard>
      <ApiCard title="Orders and fills" path="/execution/orders?limit=100">
        {({ items }) => <DataTable columns={ORDER_COLUMNS} rows={items} emptyText="No OrderRecord exists." />}
      </ApiCard>
      <ApiCard title="Trade journal" path={OUTCOMES_PATH}>
        {(response) => <TradeJournal response={response} />}
      </ApiCard>
      <ApiCard title="Strategy health" path="/execution/health?limit=50">
        {({ items }) => <DataTable columns={HEALTH_COLUMNS} rows={items} emptyText="No StrategyHealthReport exists." />}
      </ApiCard>
      <KillSwitchCard span={4} />
      <ApiCard title="Execution quality" path="/execution/quality?limit=50" span={4}>
        {({ items }) => (
          <DataTable columns={QUALITY_COLUMNS} rows={items} emptyText="No ExecutionQualityReport exists." />
        )}
      </ApiCard>
      <ApiCard title="Research feedback tasks" path="/execution/feedback?limit=50" span={4}>
        {({ items }) => (
          <DataTable columns={FEEDBACK_COLUMNS} rows={items} emptyText="No ResearchFeedbackTask exists." />
        )}
      </ApiCard>
    </>
  );
}
