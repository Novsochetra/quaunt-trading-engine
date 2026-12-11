import { createContext, type ReactNode, useCallback, useContext, useMemo, useState } from "react";
import { clearJsonCache } from "./api";

interface RefreshState {
  version: number;
  updatedAt: number;
  refresh: () => void;
}

const RefreshContext = createContext<RefreshState>({ version: 0, updatedAt: 0, refresh: () => undefined });

export function RefreshProvider({ children }: { children: ReactNode }) {
  const [{ version, updatedAt }, setRefreshed] = useState(() => ({ version: 0, updatedAt: Date.now() }));

  const refresh = useCallback(() => {
    clearJsonCache();
    setRefreshed((previous) => ({ version: previous.version + 1, updatedAt: Date.now() }));
  }, []);

  const value = useMemo(() => ({ version, updatedAt, refresh }), [version, updatedAt, refresh]);

  return <RefreshContext value={value}>{children}</RefreshContext>;
}

export const useRefresh = () => useContext(RefreshContext);
