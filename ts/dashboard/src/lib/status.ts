export type Tone = "good" | "warning" | "serious" | "critical" | "neutral";

const STATUS_BY_TONE: Record<Exclude<Tone, "neutral">, string[]> = {
  good: [
    "pass",
    "ok",
    "healthy",
    "verified_primary",
    "corroborated",
    "approved",
    "approve",
    "filled",
    "accepted",
    "succeeded",
    "completed",
    "in_sync",
    "observed",
    "disengaged",
    "valid",
  ],
  warning: [
    "warn",
    "degraded",
    "watch",
    "draft",
    "unverified",
    "partially_filled",
    "inconclusive",
    "needs_more_research",
    "running",
    "delayed",
    "partial",
    "reviewed",
    "resynced",
    "estimated",
  ],
  serious: [
    "stale",
    "paused",
    "returned_for_research",
    "needs_revision",
    "investigate",
    "expired",
    "unavailable",
    "gap_detected",
  ],
  critical: [
    "fail",
    "failed",
    "rejected",
    "reject",
    "halted",
    "disputed",
    "retracted",
    "engaged",
    "down",
    "cancelled",
    "blocking",
    "invalid",
  ],
};

export const TONE_ICON: Record<Tone, string> = { good: "✓", warning: "!", serious: "▲", critical: "✕", neutral: "•" };

export function toneOf(status: unknown): Tone {
  const match = Object.entries(STATUS_BY_TONE).find(([, statuses]) => statuses.includes(String(status)));

  return (match?.[0] as Tone | undefined) ?? "neutral";
}
