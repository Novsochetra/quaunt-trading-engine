import { useEffect } from "react";

export function usePolling(task: () => void, intervalMs: number) {
  useEffect(() => {
    const runWhenVisible = () => {
      if (!document.hidden) {
        task();
      }
    };

    task();
    const timer = setInterval(runWhenVisible, intervalMs);
    document.addEventListener("visibilitychange", runWhenVisible);

    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", runWhenVisible);
    };
  }, [task, intervalMs]);
}
