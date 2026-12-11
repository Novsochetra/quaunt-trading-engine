import type { Json } from "../../data/api";
import { formatAge, formatUtc, hostOf, humanize } from "../../lib/format";
import type { Tone } from "../../lib/status";
import { Badge } from "../../ui/Badge";
import { type Column, DataTable } from "../../ui/DataTable";
import { ExternalLink } from "../../ui/Text";

const IMPORTANCE_TONE: Record<string, Tone> = { high: "serious", medium: "warning" };

const COLUMNS: Column[] = [
  ["Scheduled", (event) => formatUtc(event.scheduled_time)],
  ["", (event) => <span className="muted small">{formatAge(event.scheduled_time)}</span>],
  ["Event", (event) => event.name],
  ["Country", (event) => event.country],
  ["Importance", (event) => <Badge status={event.importance} tone={IMPORTANCE_TONE[event.importance] ?? "neutral"} />],
  ["Status", (event) => humanize(event.status)],
  [
    "Actual / consensus",
    (event) => `${event.actual ?? event.actual_status} / ${event.consensus ?? event.consensus_status}`,
  ],
  ["Source", (event) => <ExternalLink url={event.source_url}>{hostOf(event.source_url)}</ExternalLink>],
  ["Known at", (event) => <span className="small">{formatUtc(event.known_at)}</span>],
];

export function CalendarTable({ events }: { events: Json[] }) {
  return (
    <DataTable
      columns={COLUMNS}
      rows={events}
      emptyText="No calendar events in this window (run `quantlab news calendar-sync`)."
    />
  );
}
