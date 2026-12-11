// Safe DOM construction and formatting helpers for the dashboard.
//
// Every string that reaches the page goes through `document.createTextNode` (or `textContent`), so
// untrusted data (news headlines, source names, reasons) can never be interpreted as HTML. This
// module never uses innerHTML/outerHTML/insertAdjacentHTML; a unit test enforces that for every
// dashboard file. Links are restricted to http(s) URLs by `safeHref`.

const SVG_NS = "http://www.w3.org/2000/svg";
const ALLOWED_PROTOCOLS = new Set(["http:", "https:"]);

/** Return the URL if it is an absolute http(s) URL or a #fragment, else null (blocks javascript:, data:, ...). */
export function safeHref(url) {
  if (typeof url !== "string" || url.length > 2048) return null;
  if (/^#[A-Za-z0-9_-]+$/.test(url)) return url; // same-page fragment
  try {
    const u = new URL(url);
    return ALLOWED_PROTOCOLS.has(u.protocol) ? u.href : null;
  } catch {
    return null;
  }
}

function appendChildren(el, children) {
  for (const c of children) {
    if (c === null || c === undefined || c === false) continue;
    if (Array.isArray(c)) appendChildren(el, c);
    else if (typeof c === "string" || typeof c === "number") el.appendChild(document.createTextNode(String(c)));
    else el.appendChild(c);
  }
}

function applyProps(el, props) {
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "on") {
      for (const [evt, fn] of Object.entries(value)) el.addEventListener(evt, fn);
    } else if (key === "text") {
      el.textContent = String(value);
    } else if (key === "href") {
      const href = safeHref(value);
      if (href) el.setAttribute("href", href);
    } else if (/^on/i.test(key) || /html/i.test(key) || key === "style" || key === "src") {
      throw new Error(`refusing unsafe property ${key}`);
    } else {
      el.setAttribute(key === "className" ? "class" : key, value === true ? "" : String(value));
    }
  }
  return el;
}

/** Create an HTML element. Children may be nodes, strings (as text), arrays or null. */
export function h(tag, props, ...children) {
  const el = applyProps(document.createElement(tag), props);
  appendChildren(el, children);
  return el;
}

/** Create an SVG element (attributes are set verbatim; text children become text nodes). */
export function s(tag, attrs, ...children) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined) continue;
    if (/^on/i.test(k) || /href/i.test(k)) throw new Error(`refusing unsafe svg attribute ${k}`);
    el.setAttribute(k, String(v));
  }
  appendChildren(el, children);
  return el;
}

/** External link that opens in a new tab without referrer/opener; text-only content. */
export function extLink(url, label) {
  const href = safeHref(url);
  if (!href) return h("span", { class: "muted" }, label ?? String(url ?? ""));
  return h("a", { href, target: "_blank", rel: "noopener noreferrer nofollow" }, label ?? href);
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

// ------------------------------------------------------------------ formatting
/** "2026-12-11 10:41 UTC" (seconds kept when non-zero). */
export function fmtUtc(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const t = d.toISOString();
  const sec = t.slice(17, 19) !== "00" ? t.slice(16, 19) : "";
  return `${t.slice(0, 10)} ${t.slice(11, 16)}${sec} UTC`;
}

export function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? String(iso) : d.toISOString().slice(0, 10);
}

/** Relative age, e.g. "3.2 h ago" / "in 2 d". */
export function fmtAge(iso, now = Date.now()) {
  if (!iso) return "";
  const ms = now - new Date(iso).getTime();
  if (Number.isNaN(ms)) return "";
  const a = Math.abs(ms);
  const v =
    a < 3_600_000
      ? `${Math.round(a / 60_000)} min`
      : a < 172_800_000
        ? `${(a / 3_600_000).toFixed(1)} h`
        : `${(a / 86_400_000).toFixed(1)} d`;
  return ms >= 0 ? `${v} ago` : `in ${v}`;
}

/** Number with grouping; null/undefined/non-finite -> "—" (never a placeholder value). */
export function fmtNum(v, digits = 2) {
  if (v === null || v === undefined || v === "") return "—";
  const n = typeof v === "number" ? v : Number(v);
  if (!Number.isFinite(n)) return "—";
  return n.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: digits });
}

/** Exact decimal string with thousands separators (no float conversion). */
export function fmtDecimal(str) {
  if (typeof str !== "string" || !/^-?\d+(\.\d+)?$/.test(str))
    return str === null || str === undefined ? "—" : String(str);
  const [int, frac] = str.split(".");
  const sign = int.startsWith("-") ? "-" : "";
  const digits = sign ? int.slice(1) : int;
  const grouped = digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return frac ? `${sign}${grouped}.${frac}` : `${sign}${grouped}`;
}

export function fmtPct(v, digits = 2) {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return "—";
  return `${(Number(v) * 100).toFixed(digits)}%`;
}

/** Format a metric value according to its unit. */
export function fmtMetric(value, unit) {
  if (value === null || value === undefined) return "—";
  if (unit === "ratio" || unit === "fraction" || unit === "annualized_ratio")
    return `${fmtPct(value, 3)}${unit === "annualized_ratio" ? " ann." : ""}`;
  if (unit === "bps") return `${fmtNum(value, 2)} bps`;
  return `${fmtNum(value, 6)}${unit && unit !== "count" ? ` ${unit}` : ""}`;
}

const NUMERIC = /^[▲▼]?\s*[+\-−]?\s*[\d,]*\.?\d+\s*(%|bps|x)?$/;

/**
 * Make a rendered table easier to scan: numeric columns are right-aligned (header included), short
 * values stay on one line, long prose wraps, and long tables scroll inside a capped height with a
 * sticky header. Purely presentational; text content is never changed.
 */
export function polishTable(table, { maxRows = 12 } = {}) {
  const head = table.tHead?.rows[0];
  const body = table.tBodies[0];
  if (!body) return table;
  const cols = head ? head.cells.length : (body.rows[0]?.cells.length ?? 0);
  for (let c = 0; c < cols; c++) {
    let numeric = 0;
    let other = 0;
    for (const row of body.rows) {
      const cell = row.cells[c];
      if (!cell) continue;
      const t = cell.textContent.trim();
      if (t.length > 48) cell.classList.add("wrap");
      if (t === "" || t === "—") continue;
      if (NUMERIC.test(t)) numeric++;
      else other++;
    }
    if (numeric > 0 && other === 0) {
      head?.cells[c]?.classList.add("num");
      for (const row of body.rows) row.cells[c]?.classList.add("num");
    }
  }
  const scroller = table.parentElement;
  if (scroller?.classList.contains("table-scroll") && body.rows.length > maxRows) scroller.classList.add("tall");
  return table;
}

export const humanize = (s) => (typeof s === "string" ? s.replaceAll("_", " ") : String(s ?? "—"));
