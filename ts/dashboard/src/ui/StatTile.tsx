import type { ReactNode } from "react";
import type { Json } from "../data/api";
import { useApi } from "../data/useApi";
import type { Tone } from "../lib/status";

export interface Stat {
  value: ReactNode;
  note?: ReactNode;
  tone?: Tone;
}

interface StatTileProps {
  label: string;
  href: string;
  path: string;
  describe: (data: Json) => Stat;
}

function readStat({ data, error }: ReturnType<typeof useApi>, describe: StatTileProps["describe"]): Stat {
  if (error) {
    return { value: "—", note: `unavailable: ${error}`, tone: "serious" };
  }

  return data ? describe(data) : { value: <span className="stat-skeleton" aria-hidden="true" /> };
}

export function StatTile({ label, href, path, describe }: StatTileProps) {
  const { value, note, tone = "neutral" } = readStat(useApi(path), describe);

  return (
    <a className={`stat status-${tone}`} href={href}>
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}</div>
      <div className="stat-sub">{note ?? " "}</div>
    </a>
  );
}

export function StatStrip({ label, children }: { label: string; children: ReactNode }) {
  return (
    <section className="summary" aria-label={label}>
      {children}
    </section>
  );
}
