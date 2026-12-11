import { useEffect } from "react";
import { SECTIONS } from "./sections";

const isTyping = (target: EventTarget | null) =>
  target instanceof HTMLElement && target.matches("input, textarea, select, [contenteditable]");

export function useShortcuts(refresh: () => void) {
  useEffect(() => {
    const runShortcut = (event: KeyboardEvent) => {
      const hasModifier = event.metaKey || event.ctrlKey || event.altKey;

      if (hasModifier || isTyping(event.target) || document.querySelector("dialog[open]")) {
        return;
      }

      const section = SECTIONS[Number(event.key) - 1];

      if (section) {
        location.hash = section.key;
      } else if (event.key.toLowerCase() === "r") {
        refresh();
      }
    };

    document.addEventListener("keydown", runShortcut);

    return () => document.removeEventListener("keydown", runShortcut);
  }, [refresh]);
}
