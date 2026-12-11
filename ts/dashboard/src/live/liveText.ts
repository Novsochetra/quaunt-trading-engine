import { formatAge } from "../lib/format";
import type { Tone } from "../lib/status";

const FLAT_BELOW_PCT = 0.1;
const FRESH_FOR_MS = 2 * 3_600_000;
const START_COMMAND = "scripts/live_dashboard.sh";

export interface LivePrice {
  symbol: string;
  price: string;
  hour_change_pct: number;
  day_change_pct: number;
  day_high: string;
  day_low: string;
  fetched_at: string;
}

export interface LiveData {
  checked_at: string;
  price: { status: "live" | "stale" | "unavailable"; price: LivePrice | null; error: string | null };
  updates: { state: "updating" | "waiting" | "failed" | "off"; finished_at: string | null; next_run_at: string | null };
  database_ok: boolean;
  last_data_update_at: string | null;
}

export interface LiveState {
  data: LiveData | null;
  isServerUp: boolean;
}

export interface Message {
  tone: Tone;
  label: string;
  text: string;
}

export type Direction = "UP" | "DOWN" | "FLAT";

export function directionOf(changePct: number): Direction {
  if (Math.abs(changePct) < FLAT_BELOW_PCT) {
    return "FLAT";
  }

  return changePct > 0 ? "UP" : "DOWN";
}

function describeMove(changePct: number): string {
  const direction = directionOf(changePct);

  return direction === "FLAT" ? "almost did not move" : `went ${direction} ${Math.abs(changePct).toFixed(2)}%`;
}

export function describePrice(price: LivePrice): string {
  return `In the last 24 hours, Bitcoin ${describeMove(price.day_change_pct)}. In the last hour, it ${describeMove(price.hour_change_pct)}.`;
}

const TREND_TEXT: Record<string, string> = {
  bullish: "the price mostly goes up",
  bearish: "the price mostly goes down",
  sideways: "no clear direction",
};

const VOLATILITY_TEXT: Record<string, string> = { high: "big moves", normal: "normal moves", low: "small moves" };

export function describeRegime(label: string): string {
  const [trend = "", volatility = ""] = label.split("_");
  const trendText = TREND_TEXT[trend];
  const volatilityText = VOLATILITY_TEXT[volatility];

  if (!trendText) {
    return "not known yet";
  }

  return volatilityText ? `${volatilityText}, ${trendText}` : trendText;
}

export function describeConnection({ data, isServerUp }: LiveState): Message {
  if (!isServerUp) {
    return {
      tone: "critical",
      label: "dashboard off",
      text: `The dashboard server does not answer. The numbers on this page are old. Run ${START_COMMAND} to start it.`,
    };
  }

  if (!data) {
    return { tone: "neutral", label: "connecting", text: "Waiting for the first live price." };
  }

  if (!data.database_ok) {
    return { tone: "serious", label: "database off", text: "The database does not answer, so saved data cannot load." };
  }

  if (data.price.status !== "live") {
    return { tone: "warning", label: "no live price", text: `The price feed does not answer: ${data.price.error}.` };
  }

  return { tone: "good", label: "live", text: "The price is live." };
}

function describeNextRun(nextRunAt: string | null, now: number): string {
  return nextRunAt ? ` Next update ${formatAge(nextRunAt, now)}.` : "";
}

export function describeSavedData(data: LiveData, now: number): Message {
  const lastUpdateAt = data.last_data_update_at;
  const age = lastUpdateAt ? `Last update ${formatAge(lastUpdateAt, now)}.` : "No data is saved yet.";
  const isFresh = lastUpdateAt !== null && now - Date.parse(lastUpdateAt) < FRESH_FOR_MS;

  if (data.updates.state === "updating") {
    return { tone: "neutral", label: "updating", text: `${age} New data is loading now.` };
  }

  if (data.updates.state === "failed") {
    const nextRun = describeNextRun(data.updates.next_run_at, now);

    return { tone: "warning", label: "update failed", text: `${age} The last try did not work.${nextRun}` };
  }

  if (data.updates.state === "off") {
    return {
      tone: isFresh ? "neutral" : "serious",
      label: isFresh ? "fresh, hourly updates off" : "old",
      text: `${age} Run ${START_COMMAND} to get new data each hour.`,
    };
  }

  return {
    tone: isFresh ? "good" : "serious",
    label: isFresh ? "fresh" : "old",
    text: `${age}${describeNextRun(data.updates.next_run_at, now)}`,
  };
}

export function savedDataKey({ data }: LiveState): string | null {
  return data ? (data.updates.finished_at ?? data.last_data_update_at) : null;
}
