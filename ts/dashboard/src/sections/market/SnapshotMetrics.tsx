import type { Json } from "../../data/api";
import { formatMetric, formatUtc, instrumentLabel } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { type Column, HiddenTable } from "../../ui/DataTable";
import { Empty } from "../../ui/Text";

const COLUMNS: Column[] = [
  ["Metric", (metric) => metric.name],
  ["Value", (metric) => formatMetric(metric.value, metric.unit)],
  ["Unit", (metric) => metric.unit],
  ["Status", (metric) => <Badge status={metric.status} />],
  ["Feature", (metric) => <code>{metric.feature_ref}</code>],
];

export function SnapshotMetrics({ snapshots }: { snapshots: Json[] }) {
  if (snapshots.length === 0) {
    return <Empty>No MarketSnapshot has been published.</Empty>;
  }

  return snapshots.map((snapshot) => (
    <HiddenTable
      key={snapshot.snapshot_id}
      summary={`${instrumentLabel(snapshot.instrument)} ${snapshot.timeframe} — as of ${formatUtc(snapshot.as_of)}`}
      columns={COLUMNS}
      rows={snapshot.metrics}
    />
  ));
}
