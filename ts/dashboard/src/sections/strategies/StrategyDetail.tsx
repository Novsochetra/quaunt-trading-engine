import type { Json } from "../../data/api";
import { formatNumber, formatUtc, humanize, metricsSummary } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { ApiCard } from "../../ui/Card";
import { type Column, DataTable } from "../../ui/DataTable";
import { Empty } from "../../ui/Text";
import { ApprovalsTable } from "../shared/ApprovalsTable";
import { BacktestTable } from "./BacktestTable";

const parametersText = (parameters: Json[] = []) =>
  parameters.map(({ name, value }) => `${name}=${value}`).join(", ") || "—";

const gatesText = (gates: Json[] = []) => `${gates.filter((gate) => gate.passed).length}/${gates.length} passed`;

const VERSION_COLUMNS: Column[] = [
  ["Version", ({ payload, record_key }) => payload?.version ?? record_key],
  ["Stage", ({ payload }) => (payload ? <Badge status={payload.stage} tone="neutral" /> : <Badge status="invalid" />)],
  ["Parent", ({ payload }) => payload?.parent_version ?? "—"],
  ["Change reason", ({ payload }) => payload?.change_reason ?? "—"],
  ["Parameters", ({ payload }) => parametersText(payload?.parameters)],
  ["Recorded", (record) => formatUtc(record.created_at)],
];

const CANDIDATE_COLUMNS: Column[] = [
  ["Candidate", (record) => <code>{record.record_key}</code>],
  ["Version", ({ payload }) => payload?.strategy.strategy_version ?? "—"],
  ["Requested stage", ({ payload }) => humanize(payload?.requested_stage)],
  ["Backtest runs", ({ payload }) => (payload?.backtest_run_ids ?? []).join(", ")],
  ["Parameter trials", ({ payload }) => formatNumber(payload?.parameter_trials, 0)],
  ["In-sample", ({ payload }) => metricsSummary(payload?.in_sample_metrics)],
];

const REJECTION_COLUMNS: Column[] = [
  ["When", (rejection) => formatUtc(rejection.created_at)],
  ["Version", (rejection) => rejection.version],
  ["Reason", (rejection) => rejection.reason],
  ["Actor", (rejection) => rejection.actor],
];

const VALIDATION_COLUMNS: Column[] = [
  ["Version", ({ payload }) => payload?.strategy.strategy_version ?? "—"],
  ["Target stage", ({ payload }) => humanize(payload?.target_stage)],
  ["Decision", ({ payload }) => <Badge status={payload?.decision ?? "invalid"} />],
  ["Gates", ({ payload }) => gatesText(payload?.gates)],
  ["Out-of-sample", ({ payload }) => metricsSummary(payload?.out_of_sample_metrics)],
];

function Backtests({ runs }: { runs: Json[] | null }) {
  if (!runs) {
    return <Empty>The backtest_runs table does not exist in this database (Engine 05 migration not applied).</Empty>;
  }

  return <BacktestTable runs={runs} />;
}

function Rejections({ rejections }: { rejections: Json[] | null }) {
  if (!rejections?.length) {
    return null;
  }

  return (
    <>
      <h3>Research rejections (retained)</h3>
      <DataTable columns={REJECTION_COLUMNS} rows={rejections} />
    </>
  );
}

export function StrategyDetail({ strategyId }: { strategyId: string }) {
  return (
    <ApiCard
      title={`Strategy ${strategyId}: versions, backtests and validation`}
      path={`/strategies/${encodeURIComponent(strategyId)}/versions`}
    >
      {(detail) => (
        <>
          <h3>Versions and parameters</h3>
          <DataTable columns={VERSION_COLUMNS} rows={detail.versions} />
          <h3>Candidates (in-sample backtest metrics)</h3>
          <DataTable
            columns={CANDIDATE_COLUMNS}
            rows={detail.candidates}
            emptyText="No StrategyCandidate published for this strategy."
          />
          <h3>Backtest runs</h3>
          <Backtests runs={detail.backtest_runs} />
          <Rejections rejections={detail.rejections} />
          <h3>Validation reports</h3>
          <DataTable
            columns={VALIDATION_COLUMNS}
            rows={detail.validation_reports}
            emptyText="No ValidationReport for this strategy."
          />
          <h3>Approvals</h3>
          <ApprovalsTable approvals={detail.approvals} />
        </>
      )}
    </ApiCard>
  );
}
