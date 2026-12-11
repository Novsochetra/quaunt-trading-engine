import { useEffect, useSyncExternalStore } from "react";
import { type Section, sectionFromHash } from "./sections";

function watchHash(onChange: () => void) {
  window.addEventListener("hashchange", onChange);

  return () => window.removeEventListener("hashchange", onChange);
}

export function useSection(): Section {
  const section = sectionFromHash(useSyncExternalStore(watchHash, () => location.hash));

  useEffect(() => {
    document.title = `${section.title} · QuantLab`;
    window.scrollTo({ top: 0 });
  }, [section]);

  return section;
}
