import { ConnectionBadge } from "../live/ConnectionBadge";
import { KillSwitchBadge } from "./KillSwitchBadge";
import { Navigation } from "./Navigation";
import { useNow } from "./useNow";

function Clock() {
  const time = new Date(useNow()).toISOString();

  return (
    <time id="clock">
      {time.slice(0, 10)} {time.slice(11, 19)} UTC
    </time>
  );
}

export function TopBar({ activeKey }: { activeKey: string }) {
  return (
    <header className="bar">
      <div className="brand">
        <span className="brand-mark" aria-hidden="true" />
        <strong>quantlab</strong>
        <span className="muted small">read-only</span>
      </div>
      <Navigation activeKey={activeKey} />
      <div className="bar-right">
        <Clock />
        <ConnectionBadge />
        <KillSwitchBadge />
      </div>
    </header>
  );
}
