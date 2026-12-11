import { useRefresh } from "../data/RefreshProvider";
import { formatAge } from "../lib/format";
import { SECTIONS, type Section } from "./sections";
import { useNow } from "./useNow";

function updatedText(updatedAt: number, now: number): string {
  const seconds = Math.round((now - updatedAt) / 1_000);

  if (seconds < 5) {
    return "updated just now";
  }

  return seconds < 60 ? `updated ${seconds}s ago` : `updated ${formatAge(new Date(updatedAt).toISOString(), now)}`;
}

function UpdatedAgo() {
  const { updatedAt } = useRefresh();

  return <span className="updated">{updatedText(updatedAt, useNow())}</span>;
}

export function PageHead({ section }: { section: Section }) {
  const { refresh } = useRefresh();

  return (
    <div className="page-head">
      <h1>
        <span className="crumb">{SECTIONS.indexOf(section) + 1} · quantlab / </span>
        {section.title}
      </h1>
      <div className="page-tools">
        <span className="page-hint">
          <kbd>1</kbd>–<kbd>8</kbd> sections · <kbd>R</kbd> refresh
        </span>
        <UpdatedAgo />
        <button id="refresh" type="button" className="ghost" aria-keyshortcuts="R" onClick={refresh}>
          <span className="refresh-icon" aria-hidden="true">
            ↻
          </span>{" "}
          Refresh
        </button>
      </div>
    </div>
  );
}
