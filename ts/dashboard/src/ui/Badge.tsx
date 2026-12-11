import type { ReactNode } from "react";
import { humanize } from "../lib/format";
import { TONE_ICON, type Tone, toneOf } from "../lib/status";

export function Badge({ status, tone = toneOf(status) }: { status: unknown; tone?: Tone }) {
  return (
    <span className={`badge status-${tone}`}>
      <span aria-hidden="true">{TONE_ICON[tone]}</span> {humanize(status)}
    </span>
  );
}

export function LiveBadge({ tone, children }: { tone: Tone; children: ReactNode }) {
  return (
    <span className={`badge status-${tone}`}>
      <span className="live-dot" aria-hidden="true" />
      <span aria-hidden="true">{TONE_ICON[tone]}</span>
      {children}
    </span>
  );
}
