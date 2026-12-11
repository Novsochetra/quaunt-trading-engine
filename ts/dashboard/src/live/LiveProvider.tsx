import { createContext, type ReactNode, useCallback, useContext, useEffect, useRef, useState } from "react";
import { fetchJson } from "../data/api";
import { useRefresh } from "../data/RefreshProvider";
import { usePolling } from "../data/usePolling";
import { type LiveState, savedDataKey } from "./liveText";

const POLL_MS = 5_000;
const TIMEOUT_MS = 10_000;
const CONNECTING: LiveState = { data: null, isServerUp: true };

const LiveContext = createContext(CONNECTING);

function useRefreshOnNewData(live: LiveState) {
  const { refresh } = useRefresh();
  const shownKey = useRef<string | null>(null);
  const wasServerUp = useRef(true);
  const key = savedDataKey(live);

  useEffect(() => {
    const hasNewData = key !== null && shownKey.current !== null && shownKey.current !== key;
    const isServerBack = live.isServerUp && !wasServerUp.current;

    if (hasNewData || isServerBack) {
      refresh();
    }

    shownKey.current = key ?? shownKey.current;
    wasServerUp.current = live.isServerUp;
  }, [key, live.isServerUp, refresh]);
}

export function LiveProvider({ children }: { children: ReactNode }) {
  const [live, setLive] = useState(CONNECTING);

  const poll = useCallback(() => {
    fetchJson("/live", { signal: AbortSignal.timeout(TIMEOUT_MS) }).then(
      (data) => setLive({ data, isServerUp: true }),
      () => setLive((previous) => ({ ...previous, isServerUp: false })),
    );
  }, []);

  usePolling(poll, POLL_MS);
  useRefreshOnNewData(live);

  return <LiveContext value={live}>{children}</LiveContext>;
}

export const useLive = () => useContext(LiveContext);
