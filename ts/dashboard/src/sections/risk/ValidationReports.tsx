import type { Json } from "../../data/api";
import { formatNumber, formatUtc, humanize, metricsSummary, strategyLabel } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { type Column, DataTable } from "../../ui/DataTable";
import { Empty, Provenance, WithheldNote } from "../../ui/Text";

const thresholdText = ({ threshold, comparator }: Json) =>
  threshold === null ? "—" : `${comparator ?? ""} ${formatNumber(threshold, 4)}`;

const GATE_COLUMNS: Column[] = [
  ["Gate", (gate) => gate.gate],
  ["Result", (gate) => <Badge status={gate.passed ? "pass" : "fail"} />],
  ["Metric", (gate) => gate.metric ?? "—"],
  ["Value", (gate) => formatNumber(gate.value, 4)],
  ["Threshold", thresholdText],
  ["Details", (gate) => gate.details ?? ""],
];

function ValidationReport({ record }: { record: Json }) {
  const report = record.payload;

  if (!report) {
    return <WithheldNote items={[record]} />;
  }

  return (
    <details className="table-view">
      <summary>
        {strategyLabel(report.strategy)} → {humanize(report.target_stage)}: <Badge status={report.decision} />
      </summary>
      <DataTable columns={GATE_COLUMNS} rows={[...report.gates, ...report.leakage_checks]} />
      <p className="small">
        In-sample: {metricsSummary(report.in_sample_metrics)}. Out-of-sample:{" "}
        {metricsSummary(report.out_of_sample_metrics)}.
      </p>
      <Provenance
        parts={[
          `report ${report.report_id}`,
          `code ${report.validated_code_commit ?? "unknown"}`,
          `published ${formatUtc(record.created_at)}`,
        ]}
      />
    </details>
  );
}

export function ValidationReports({ records }: { records: Json[] }) {
  if (records.length === 0) {
    return <Empty>No ValidationReport records exist (Engine 06 validation).</Empty>;
  }

  return records.map((record) => <ValidationReport key={record.record_key} record={record} />);
}
