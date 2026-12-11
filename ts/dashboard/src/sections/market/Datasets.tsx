import type { Json } from "../../data/api";
import { formatDate, formatNumber, formatUtc } from "../../lib/format";
import { RangeChart } from "../../ui/Chart";
import { type Column, HiddenTable } from "../../ui/DataTable";
import { Empty, Provenance } from "../../ui/Text";

const MAX_LABEL_LENGTH = 38;

const COLUMNS: Column[] = [
  ["Dataset", (dataset) => dataset.dataset_id],
  ["Version", (dataset) => `v${dataset.dataset_version} (${dataset.version_count} total)`],
  ["Rows", (dataset) => formatNumber(dataset.row_count, 0)],
  ["Start", (dataset) => formatUtc(dataset.time_start)],
  ["End", (dataset) => formatUtc(dataset.time_end)],
  ["Source", (dataset) => dataset.source_id ?? "—"],
  ["Registered", (dataset) => formatUtc(dataset.created_at)],
];

const shortLabel = (label: string) => (label.length > MAX_LABEL_LENGTH ? `${label.slice(0, 36)}…` : label);

const coverageBar = (dataset: Json) => ({
  label: shortLabel(dataset.dataset_id),
  start: Date.parse(dataset.time_start),
  end: Date.parse(dataset.time_end),
  detail: [
    `v${dataset.dataset_version} · ${formatNumber(dataset.row_count, 0)} rows`,
    `${formatDate(dataset.time_start)} → ${formatUtc(dataset.time_end)}`,
    `sha256 ${dataset.content_hash.slice(0, 16)}…`,
  ],
});

export function Datasets({ response }: { response: Json }) {
  const datasets: Json[] = response.items;

  if (datasets.length === 0) {
    return <Empty>No datasets registered (run `quantlab market ingest-candles`).</Empty>;
  }

  const bars = datasets.filter((dataset) => dataset.time_start && dataset.time_end).map(coverageBar);

  return (
    <>
      <RangeChart rows={bars} label="Normalized dataset time coverage" />
      <HiddenTable summary="Show dataset table" columns={COLUMNS} rows={datasets} />
      <Provenance parts={[response.note]} />
    </>
  );
}
