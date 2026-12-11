import { useEffect, useState } from "react";
import { type Json, loadJson } from "./api";
import { useRefresh } from "./RefreshProvider";

export interface ApiState {
  data: Json | null;
  error: string | null;
}

const LOADING: ApiState = { data: null, error: null };

export function useApi(path: string): ApiState {
  const { version } = useRefresh();
  const [state, setState] = useState(LOADING);

  // biome-ignore lint/correctness/useExhaustiveDependencies: a new version means "load the same path again"
  useEffect(() => {
    let isCurrent = true;

    loadJson(path).then(
      (data) => isCurrent && setState({ data, error: null }),
      (error: Error) => isCurrent && setState((previous) => ({ ...previous, error: error.message })),
    );

    return () => {
      isCurrent = false;
    };
  }, [path, version]);

  return state;
}
