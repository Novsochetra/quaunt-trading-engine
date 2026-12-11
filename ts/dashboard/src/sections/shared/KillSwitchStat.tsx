import type { Json } from "../../data/api";
import { humanize } from "../../lib/format";
import { type Stat, StatTile } from "../../ui/StatTile";

export const KILL_SWITCH_PATH = "/risk/kill-switch";

function describeKillSwitch(killSwitch: Json): Stat {
  return killSwitch.engaged
    ? { value: "ENGAGED", note: `set by ${humanize(killSwitch.source)}`, tone: "critical" }
    : { value: "off", note: "trading allowed", tone: "good" };
}

export function KillSwitchStat() {
  return <StatTile label="Kill switch" href="#risk" path={KILL_SWITCH_PATH} describe={describeKillSwitch} />;
}
