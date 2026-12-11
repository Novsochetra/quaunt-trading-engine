import { useCallback, useEffect, useState } from "react";
import { fetchJson } from "../data/api";
import { useRefresh } from "../data/RefreshProvider";
import { usePolling } from "../data/usePolling";
import type { Tone } from "../lib/status";
import { KILL_SWITCH_PATH } from "../sections/shared/KillSwitchStat";
import { LiveBadge } from "../ui/Badge";

const POLL_MS = 30_000;

const CHECKING: { tone: Tone; label: string } = { tone: "neutral", label: "kill switch: checking" };

export function KillSwitchBadge() {
  const { version } = useRefresh();
  const [{ tone, label }, setBadge] = useState(CHECKING);

  const check = useCallback(() => {
    fetchJson(KILL_SWITCH_PATH).then(
      (killSwitch) =>
        setBadge(
          killSwitch.engaged
            ? { tone: "critical", label: `kill switch engaged (${killSwitch.source})` }
            : { tone: "good", label: "kill switch off" },
        ),
      () => setBadge({ tone: "serious", label: "kill switch unknown" }),
    );
  }, []);

  usePolling(check, POLL_MS);

  // biome-ignore lint/correctness/useExhaustiveDependencies: a refresh must also re-check the emergency stop
  useEffect(check, [check, version]);

  return (
    <div id="kill-badge" aria-live="polite">
      <a href="#risk" className="kill-link" title="Open Validation & Risk (kill switch)">
        <LiveBadge tone={tone}>{label}</LiveBadge>
      </a>
    </div>
  );
}
