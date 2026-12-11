import { type Json, validPayloads } from "../../data/api";
import { formatNumber, formatUtc } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { ApiCard } from "../../ui/Card";
import { type Column, DataTable } from "../../ui/DataTable";
import { WithheldNote } from "../../ui/Text";
import { Datasets } from "./Datasets";
import { Derivatives } from "./Derivatives";
import { OrderBooks } from "./OrderBooks";
import { PriceHistory } from "./PriceHistory";
import { SnapshotMetrics } from "./SnapshotMetrics";

const LATEST_PATH = "/market/snapshot/latest";

const count = (value: number | null) => formatNumber(value, 0);

function failingChecks(report: Json): string {
  const failing = (report.report?.checks ?? []).filter((check: Json) => check.status !== "pass");

  return failing.map((check: Json) => `${check.check} (${check.status})`).join(", ") || "none";
}

const QUALITY_COLUMNS: Column[] = [
  ["Checked", (report) => formatUtc(report.checked_at)],
  ["Dataset", (report) => `${report.dataset_kind} ${report.timeframe ?? ""} ${report.instrument_id}`],
  ["Status", (report) => <Badge status={report.status} />],
  ["Rows obs/exp", (report) => `${count(report.observed_rows)} / ${count(report.expected_rows)}`],
  ["Missing", (report) => count(report.missing_count)],
  ["Dupes", (report) => count(report.duplicate_count)],
  ["Outliers", (report) => count(report.outlier_count)],
  ["Stale", (report) => (report.stale ? <Badge status="stale" /> : "no")],
  ["Failing checks", failingChecks],
];

export function Market() {
  return (
    <>
      <ApiCard
        title="Price (MarketSnapshot history, spot 1h)"
        path="/market/snapshots?market_type=spot&timeframe=1h&limit=500"
      >
        {(response) => <PriceHistory response={response} />}
      </ApiCard>
      <ApiCard title="Latest snapshot metrics" path={LATEST_PATH}>
        {(response) => <SnapshotMetrics snapshots={validPayloads({ items: response.snapshots })} />}
      </ApiCard>
      <ApiCard title="Order book & liquidity" path={LATEST_PATH} span={6}>
        {(response) => <OrderBooks books={validPayloads({ items: response.order_books })} />}
      </ApiCard>
      <ApiCard title="Funding & open interest" path="/market/derivatives?limit=500" span={6}>
        {(response) => <Derivatives response={response} />}
      </ApiCard>
      <ApiCard title="Datasets (coverage)" path="/market/datasets?layer=normalized">
        {(response) => <Datasets response={response} />}
      </ApiCard>
      <ApiCard title="Data quality reports" path="/market/quality?limit=50">
        {(response) => (
          <>
            <DataTable columns={QUALITY_COLUMNS} rows={response.items} emptyText="No data quality reports exist." />
            <WithheldNote items={response.items} />
          </>
        )}
      </ApiCard>
    </>
  );
}
