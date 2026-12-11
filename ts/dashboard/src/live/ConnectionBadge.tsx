import { LiveBadge } from "../ui/Badge";
import { useLive } from "./LiveProvider";
import { describeConnection } from "./liveText";

export function ConnectionBadge() {
  const { tone, label, text } = describeConnection(useLive());

  return (
    <div title={text} aria-live="polite">
      <LiveBadge tone={tone}>{label}</LiveBadge>
    </div>
  );
}
