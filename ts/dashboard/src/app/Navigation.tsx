import { useLayoutEffect, useRef } from "react";
import { SECTIONS } from "./sections";

function placeIndicator(nav: HTMLElement) {
  const active = nav.querySelector<HTMLElement>('a[aria-current="page"]');
  const indicator = nav.querySelector<HTMLElement>(".nav-indicator");

  if (!active || !indicator) {
    return;
  }

  indicator.style.transform = `translateX(${active.offsetLeft}px)`;
  indicator.style.width = `${active.offsetWidth}px`;
  indicator.classList.add("ready");
}

export function Navigation({ activeKey }: { activeKey: string }) {
  const navRef = useRef<HTMLElement>(null);

  // biome-ignore lint/correctness/useExhaustiveDependencies: the indicator moves when the active link changes
  useLayoutEffect(() => {
    const nav = navRef.current;

    if (!nav) {
      return;
    }

    const observer = new ResizeObserver(() => placeIndicator(nav));
    observer.observe(nav);
    placeIndicator(nav);

    return () => observer.disconnect();
  }, [activeKey]);

  return (
    <nav id="nav" ref={navRef} aria-label="Sections">
      <span className="nav-indicator" aria-hidden="true" />
      {SECTIONS.map(({ key, title }, index) => (
        <a
          key={key}
          href={`#${key}`}
          title={title}
          aria-current={key === activeKey ? "page" : undefined}
          aria-keyshortcuts={String(index + 1)}
        >
          <span className="ws-num" aria-hidden="true">
            {index + 1}
          </span>
          {key}
        </a>
      ))}
    </nav>
  );
}
