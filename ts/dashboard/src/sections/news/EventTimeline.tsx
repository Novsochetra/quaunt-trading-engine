import type { Json } from "../../data/api";
import { formatUtc } from "../../lib/format";
import { Legend, StackedColumns } from "../../ui/Chart";
import { type Column, HiddenTable } from "../../ui/DataTable";
import { Empty, Provenance } from "../../ui/Text";
import { groupEventsByDay, type TimelineKey } from "./timeline";

const KEYS: { key: TimelineKey; label: string; cls: string }[] = [
  { key: "verified", label: "verified (primary or corroborated)", cls: "fill-s1" },
  { key: "unverified", label: "unverified", cls: "fill-s2" },
  { key: "disputed", label: "disputed / retracted", cls: "fill-s3" },
];

const COLUMNS: Column[] = [
  ["Day", (bucket) => bucket.day],
  ...KEYS.map(({ key, label }): Column => [label, (bucket) => String(bucket.values[key])]),
];

export function EventTimeline({ response }: { response: Json }) {
  if (response.items.length === 0) {
    return <Empty>No events match these filters.</Empty>;
  }

  const buckets = groupEventsByDay(response.items);
  const knownAt = response.point_in_time ? `, as known at ${formatUtc(response.as_of)}` : "";

  return (
    <>
      <Legend items={KEYS.map(({ label, cls }) => ({ label, className: cls }))} />
      <StackedColumns buckets={buckets} keys={KEYS} label="News events per day by verification status" />
      <HiddenTable columns={COLUMNS} rows={buckets} />
      <Provenance
        parts={[
          `${response.items.length} most recent events${knownAt}`,
          "day = available_at (point-in-time anchor), last 45 days shown",
        ]}
      />
    </>
  );
}
