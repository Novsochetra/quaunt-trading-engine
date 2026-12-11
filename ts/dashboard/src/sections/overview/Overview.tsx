import { useState } from "react";
import { buildPath, validPayloads } from "../../data/api";
import { formatUtc } from "../../lib/format";
import { LiveCard } from "../../live/LiveCard";
import { ApiCard } from "../../ui/Card";
import { StatStrip, StatTile } from "../../ui/StatTile";
import { Provenance } from "../../ui/Text";
import { CalendarTable } from "../shared/CalendarTable";
import { EventList } from "../shared/EventList";
import { KillSwitchStat } from "../shared/KillSwitchStat";
import { OUTCOMES_PATH } from "../shared/pnl";
import { RegimeList } from "../shared/RegimeList";
import { HealthDetails } from "./HealthDetails";
import { describeHealth, describeNews, describePaperPnl, describeRegimeStat, describeSpot } from "./overviewStats";
import { SnapshotTiles } from "./SnapshotTiles";

const TWO_WEEKS_MS = 14 * 86_400_000;

function nextTwoWeeksPath(): string {
  const now = Date.now();

  return buildPath("/news/calendar", {
    from: new Date(now).toISOString(),
    to: new Date(now + TWO_WEEKS_MS).toISOString(),
  });
}

function AtAGlance() {
  return (
    <StatStrip label="At a glance">
      <StatTile label="BTC/USDT saved" href="#market" path="/market/snapshot/latest" describe={describeSpot} />
      <StatTile label="Regime (default model)" href="#regimes" path="/regimes/latest" describe={describeRegimeStat} />
      <StatTile label="Data health" href="#overview" path="/health" describe={describeHealth} />
      <KillSwitchStat />
      <StatTile label="Paper PnL (net, derived)" href="#execution" path={OUTCOMES_PATH} describe={describePaperPnl} />
      <StatTile label="News" href="#news" path="/news/events?limit=50" describe={describeNews} />
    </StatStrip>
  );
}

export function Overview() {
  const [calendarPath] = useState(nextTwoWeeksPath);

  return (
    <>
      <LiveCard />
      <AtAGlance />
      <ApiCard title="BTC market snapshot (saved)" path="/market/snapshot/latest">
        {(response) => <SnapshotTiles snapshots={validPayloads({ items: response.snapshots })} />}
      </ApiCard>
      <ApiCard title="Current regime" path="/regimes/latest" span={4}>
        {(response) => <RegimeList response={response} />}
      </ApiCard>
      <ApiCard title="Data health" path="/health" span={4}>
        {(health) => <HealthDetails health={health} />}
      </ApiCard>
      <ApiCard title="Latest news events" path="/news/events?limit=8&articles=1" span={4}>
        {(response) => (
          <>
            <EventList events={response.items} />
            <Provenance parts={["newest discovered first", "verification by deterministic rules (never AI)"]} />
          </>
        )}
      </ApiCard>
      <ApiCard title="Upcoming economic events (14 days)" path={calendarPath}>
        {(response) => (
          <>
            <CalendarTable events={response.items} />
            <Provenance parts={[`point-in-time as of ${formatUtc(response.as_of)}`]} />
          </>
        )}
      </ApiCard>
    </>
  );
}
