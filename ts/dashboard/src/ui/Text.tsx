import type { ReactNode } from "react";
import { safeHref } from "../../../api/public/js/dom.js";
import type { Json } from "../data/api";
import { Badge } from "./Badge";

export function Empty({ children }: { children: ReactNode }) {
  return (
    <p className="empty">
      <strong>No data yet. </strong>
      {children}
    </p>
  );
}

export function Provenance({ parts }: { parts: (string | null | undefined)[] }) {
  return <p className="provenance">{parts.filter(Boolean).join(" · ")}</p>;
}

export function ExternalLink({ url, children }: { url: string; children?: ReactNode }) {
  // News links come from outside feeds, so a "javascript:" address must never become clickable.
  const href = safeHref(url);

  if (!href) {
    return <span className="muted">{children ?? url}</span>;
  }

  return (
    <a href={href} target="_blank" rel="noopener noreferrer nofollow">
      {children ?? href}
    </a>
  );
}

export function WithheldNote({ items }: { items: Json[] }) {
  const withheldCount = items.filter((item) => item.validation?.valid === false).length;

  if (withheldCount === 0) {
    return null;
  }

  return (
    <p className="error">
      <Badge status="invalid" /> {withheldCount} record(s) failed schema validation and are withheld.
    </p>
  );
}
