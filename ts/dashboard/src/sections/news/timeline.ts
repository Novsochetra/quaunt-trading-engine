import type { Json } from "../../data/api";
import { formatDate } from "../../lib/format";

const MAX_DAYS = 45;
const VERIFIED_STATUSES = ["verified_primary", "corroborated"];

export type TimelineKey = "verified" | "unverified" | "disputed";

export interface DayBucket {
  label: string;
  day: string;
  values: Record<TimelineKey, number>;
}

function timelineKey(status: string): TimelineKey {
  if (VERIFIED_STATUSES.includes(status)) {
    return "verified";
  }

  return status === "unverified" ? "unverified" : "disputed";
}

export function groupEventsByDay(events: Json[]): DayBucket[] {
  const buckets = new Map<string, DayBucket>();

  for (const event of events) {
    const day = formatDate(event.available_at);
    const bucket = buckets.get(day) ?? {
      label: day.slice(5),
      day,
      values: { verified: 0, unverified: 0, disputed: 0 },
    };

    bucket.values[timelineKey(event.verification_status)] += 1;
    buckets.set(day, bucket);
  }

  return [...buckets.values()].toSorted((first, second) => first.day.localeCompare(second.day)).slice(-MAX_DAYS);
}
