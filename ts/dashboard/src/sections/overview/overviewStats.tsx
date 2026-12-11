import { type Json, validPayloads } from "../../data/api";
import { formatAge, formatDecimal, formatNumber, formatPercent, humanize } from "../../lib/format";
import { TONE_ICON, toneOf } from "../../lib/status";
import { SignedNumber, SignedPercent } from "../../ui/Signed";
import type { Stat } from "../../ui/StatTile";
import { summarizePnl } from "../shared/pnl";

export function describeSpot(response: Json): Stat {
  const snapshots = validPayloads({ items: response.snapshots });
  const spot = snapshots.find((snapshot) => snapshot.instrument.market_type === "spot") ?? snapshots[0];

  if (!spot) {
    return { value: "—", note: "no snapshot yet" };
  }

  const lastReturn = spot.metrics.find((metric: Json) => metric.name === "return_1")?.value;

  return {
    value: formatDecimal(spot.close_price),
    note: (
      <>
        <SignedPercent ratio={lastReturn} /> {spot.timeframe} · candle {formatAge(spot.as_of)}
      </>
    ),
    tone: spot.data_quality_status === "ok" ? "neutral" : toneOf(spot.data_quality_status),
  };
}

export function describeRegimeStat(response: Json): Stat {
  const item = response.items[0];

  if (!item) {
    return { value: "—", note: "not classified yet" };
  }

  const { regime_label, confidence, feature_timestamp } = { ...item.payload, ...item };
  const score = confidence === null || confidence === undefined ? "n/a" : formatNumber(confidence, 2);

  return { value: humanize(regime_label), note: `confidence ${score} · ${formatAge(feature_timestamp)}` };
}

export function describeHealth(health: Json): Stat {
  const tone = toneOf(health.status);
  const flagCount = health.stale_flags.length;

  return {
    value: (
      <>
        <span aria-hidden="true">{TONE_ICON[tone]} </span>
        {humanize(health.status)}
      </>
    ),
    note: flagCount > 0 ? `${flagCount} stale flag${flagCount === 1 ? "" : "s"}` : "all feeds fresh",
    tone,
  };
}

export function describePaperPnl(response: Json): Stat {
  const { tradeCount, winCount, netPnl } = summarizePnl(response);

  if (tradeCount === 0) {
    return { value: "—", note: "no closed trades" };
  }

  const winRate = formatPercent(winCount / tradeCount, 0);

  return { value: <SignedNumber value={netPnl} />, note: `${tradeCount} trades · win rate ${winRate}` };
}

export function describeNews(response: Json): Stat {
  const events = response.items;

  if (events.length === 0) {
    return { value: "—", note: "no events collected" };
  }

  const unverified = events.filter((event: Json) => toneOf(event.verification_status) !== "good").length;

  return {
    value: `${unverified} unverified`,
    note: `of latest ${events.length} · newest ${formatAge(events[0].first_discovered_at)}`,
    tone: unverified > 0 ? "warning" : "good",
  };
}
