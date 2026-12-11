// Hand-rolled SVG charts (no library). Colors come from CSS classes bound to custom properties
// (validated palette: categorical slots 1-3 all-pairs, one-hue ordinal ramp), so light/dark swap in
// CSS. Every chart has a hover layer (crosshair or per-mark tooltip) and a table view, so no value
// is reachable only by hovering. All labels are inserted as text nodes.
import { clear, fmtNum, fmtUtc, h, polishTable, s } from "./dom.js";
import { setVar } from "./motion.js";

const DEFAULT_W = 760;

/** Chart width in SVG units = rendered CSS px of the container, so text is never scaled up. */
function widthOf(el, fallback = DEFAULT_W) {
  const w = el?.clientWidth ?? 0;
  return w > 200 ? Math.min(w, 1600) : fallback;
}

export { widthOf };

const M = { top: 12, right: 76, bottom: 26, left: 64 };

function niceStep(span, count) {
  const raw = span / Math.max(count, 1);
  const mag = 10 ** Math.floor(Math.log10(raw));
  const norm = raw / mag;
  return (norm >= 5 ? 10 : norm >= 2 ? 5 : norm >= 1 ? 2 : 1) * mag;
}

/** Clean y ticks covering [min, max]. */
export function niceTicks(min, max, count = 4) {
  if (!(Number.isFinite(min) && Number.isFinite(max))) return [];
  if (min === max) {
    const pad = Math.abs(min) * 0.01 || 1;
    min -= pad;
    max += pad;
  }
  const step = niceStep(max - min, count);
  const ticks = [];
  for (let v = Math.floor(min / step) * step; v <= max + step * 1e-9; v += step) ticks.push(Number(v.toPrecision(12)));
  if (ticks[ticks.length - 1] < max) ticks.push(ticks[ticks.length - 1] + step);
  return ticks;
}

function compact(v) {
  const a = Math.abs(v);
  if (a >= 1e9) return `${fmtNum(v / 1e9, 1)}B`;
  if (a >= 1e6) return `${fmtNum(v / 1e6, 1)}M`;
  if (a >= 1e4) return `${fmtNum(v / 1e3, 1)}K`;
  return fmtNum(v, a < 1 ? 4 : 2);
}

function timeTicks(t0, t1, count = 5) {
  if (t1 <= t0) return [t0];
  const out = [];
  for (let i = 0; i <= count; i++) out.push(t0 + ((t1 - t0) * i) / count);
  return out;
}

function timeLabel(t, span) {
  const iso = new Date(t).toISOString();
  return span > 3 * 86_400_000 ? iso.slice(0, 10) : `${iso.slice(5, 10)} ${iso.slice(11, 16)}`;
}

function frame(W, height, label) {
  const svg = s("svg", {
    viewBox: `0 0 ${W} ${height}`,
    class: "chart-svg",
    role: "img",
    "aria-label": label,
    preserveAspectRatio: "xMidYMid meet",
  });
  const tip = h("div", { class: "tooltip", role: "status", "aria-live": "polite" });
  const wrap = h("div", { class: "chart" }, svg, tip);
  return { svg, tip, wrap };
}

function svgX(W, svg, evt) {
  const r = svg.getBoundingClientRect();
  return ((evt.clientX - r.left) * W) / r.width;
}

/** Move an element with a CSS transform; the first move after hiding jumps, later moves glide. */
function place(el, x, y) {
  const wasOn = el.classList.contains("on");
  if (!wasOn) el.classList.add("jump");
  el.style.transform = `translate(${x}px, ${y}px)`;
  if (!wasOn) {
    void el.getBoundingClientRect(); // commit the jump before re-enabling the transition
    el.classList.remove("jump");
    el.classList.add("on");
  }
}

function hideTip(tip) {
  tip.classList.remove("on");
}

function showTip(W, tip, wrap, svg, xSvg, rows) {
  clear(tip);
  for (const row of rows) tip.appendChild(row);
  const r = svg.getBoundingClientRect();
  const px = (xSvg * r.width) / W;
  const left = px > r.width * 0.6 ? px - tip.offsetWidth - 14 : px + 14;
  place(tip, Math.max(0, left), 8);
  void wrap;
}

const tipRow = (value, label, keyClass) =>
  h(
    "div",
    { class: "tip-row" },
    keyClass ? h("span", { class: `key ${keyClass}` }) : null,
    h("strong", {}, value),
    " ",
    h("span", { class: "muted" }, label),
  );

/** Data table in a <details> element (the chart's table view). */
export function tableView(columns, rows, summary = "Show data table") {
  const el = h(
    "details",
    { class: "table-view" },
    h("summary", {}, summary),
    h(
      "div",
      { class: "table-scroll" },
      h(
        "table",
        {},
        h(
          "thead",
          {},
          h(
            "tr",
            {},
            columns.map((c) => h("th", {}, c.label)),
          ),
        ),
        h(
          "tbody",
          {},
          rows.map((r) =>
            h(
              "tr",
              {},
              columns.map((c) => h("td", {}, c.value(r))),
            ),
          ),
        ),
      ),
    ),
  );
  polishTable(el.querySelector("table"));
  return el;
}

export function legend(items) {
  return h(
    "ul",
    { class: "legend" },
    items.map((it) => h("li", {}, h("span", { class: `swatch ${it.cls}` }), it.label)),
  );
}

function yAxis(W, svg, ticks, y, fmt) {
  for (const t of ticks) {
    svg.appendChild(s("line", { x1: M.left, x2: W - M.right, y1: y(t), y2: y(t), class: "grid" }));
    svg.appendChild(s("text", { x: M.left - 8, y: y(t) + 4, class: "tick", "text-anchor": "end" }, fmt(t)));
  }
}

function xAxis(W, svg, t0, t1, x, height) {
  const base = height - M.bottom;
  svg.appendChild(s("line", { x1: M.left, x2: W - M.right, y1: base, y2: base, class: "axis" }));
  const ticks = timeTicks(t0, t1, 4);
  ticks.forEach((t, i) => {
    const anchor = i === 0 ? "start" : i === ticks.length - 1 ? "end" : "middle";
    svg.appendChild(s("text", { x: x(t), y: base + 17, class: "tick", "text-anchor": anchor }, timeLabel(t, t1 - t0)));
  });
}

/**
 * Single-series line chart over time. points: [{t: ms, v: number}] (null values break the line).
 * fmt formats values for ticks, end label and tooltip.
 */
export function lineChart({ points, label, fmt = compact, height = 220, width = DEFAULT_W }) {
  const W = width;
  const pts = points.filter((p) => Number.isFinite(p.t)).sort((a, b) => a.t - b.t);
  const vals = pts.map((p) => p.v).filter((v) => v !== null && Number.isFinite(v));
  const { svg, tip, wrap } = frame(W, height, label);
  if (new Set(pts.map((p) => p.t)).size < 2 || vals.length < 2) return wrap;
  const ticks = niceTicks(Math.min(...vals), Math.max(...vals));
  const y0 = ticks[0];
  const y1 = ticks[ticks.length - 1];
  const t0 = pts[0].t;
  const t1 = pts[pts.length - 1].t;
  const x = (t) => M.left + ((t - t0) / (t1 - t0 || 1)) * (W - M.left - M.right);
  const y = (v) => height - M.bottom - ((v - y0) / (y1 - y0 || 1)) * (height - M.top - M.bottom);
  yAxis(W, svg, ticks, y, fmt);
  xAxis(W, svg, t0, t1, x, height);
  let d = "";
  let pen = false;
  for (const p of pts) {
    if (p.v === null || !Number.isFinite(p.v)) {
      pen = false;
      continue;
    }
    d += `${pen ? "L" : "M"}${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`;
    pen = true;
  }
  // soft area under each continuous run (fades in after the line has drawn)
  const base = (height - M.bottom).toFixed(1);
  const area = d.replace(/M([\d.-]+),([\d.-]+)((?:L[\d.-]+,[\d.-]+)*)/g, (_m, x0, y0, rest) => {
    const lastX = rest ? rest.slice(rest.lastIndexOf("L") + 1).split(",")[0] : x0;
    return `M${x0},${base}L${x0},${y0}${rest}L${lastX},${base}Z`;
  });
  svg.appendChild(s("path", { d: area, class: "area" }));
  svg.appendChild(s("path", { d, class: "line draw stroke-s1", pathLength: 1 }));
  const last = [...pts].reverse().find((p) => p.v !== null && Number.isFinite(p.v));
  if (last) {
    svg.appendChild(s("circle", { cx: x(last.t), cy: y(last.v), r: 4, class: "dot end fill-s1" }));
    svg.appendChild(s("text", { x: x(last.t) + 8, y: y(last.v) + 4, class: "end-label" }, fmt(last.v)));
  }
  const cross = s("line", { x1: 0, x2: 0, y1: M.top, y2: height - M.bottom, class: "crosshair" });
  const hover = s("circle", { cx: 0, cy: 0, r: 4, class: "dot hover-dot fill-s1" });
  svg.append(cross, hover);
  const hit = s("rect", { x: M.left, y: 0, width: W - M.left - M.right, height, class: "hit", tabindex: 0 });
  svg.appendChild(hit);
  const at = (xs) => {
    let best = pts[0];
    for (const p of pts) if (Math.abs(x(p.t) - xs) < Math.abs(x(best.t) - xs)) best = p;
    return best;
  };
  const show = (p) => {
    place(cross, x(p.t), 0);
    if (p.v !== null && Number.isFinite(p.v)) place(hover, x(p.t), y(p.v));
    else hover.classList.remove("on");
    showTip(W, tip, wrap, svg, x(p.t), [
      tipRow(p.v === null ? "unavailable" : fmt(p.v), label, "line-key"),
      h("div", { class: "muted" }, fmtUtc(new Date(p.t).toISOString())),
    ]);
  };
  const hide = () => {
    cross.classList.remove("on");
    hover.classList.remove("on");
    hideTip(tip);
  };
  hit.addEventListener("pointermove", (e) => show(at(svgX(W, svg, e))));
  hit.addEventListener("pointerleave", hide);
  hit.addEventListener("focus", () => show(last ?? pts[pts.length - 1]));
  hit.addEventListener("blur", hide);
  return wrap;
}

/** Horizontal time-range bars (e.g. dataset coverage). rows: [{label, start: ms, end: ms, detail}] */
export function rangeChart({ rows, label, width = DEFAULT_W }) {
  const W = width;
  const rowH = 26;
  const left = 250;
  const height = rows.length * rowH + M.top + M.bottom;
  const { svg, tip, wrap } = frame(W, height, label);
  if (rows.length === 0) return wrap;
  const t0 = Math.min(...rows.map((r) => r.start));
  const t1 = Math.max(...rows.map((r) => r.end));
  const x = (t) => left + ((t - t0) / (t1 - t0 || 1)) * (W - left - 24);
  const base = height - M.bottom;
  for (const t of timeTicks(t0, t1, 4)) {
    svg.appendChild(s("line", { x1: x(t), x2: x(t), y1: M.top, y2: base, class: "grid" }));
  }
  svg.appendChild(s("line", { x1: left, x2: W - 24, y1: base, y2: base, class: "axis" }));
  timeTicks(t0, t1, 4).forEach((t, i, all) => {
    const anchor = i === 0 ? "start" : i === all.length - 1 ? "end" : "middle";
    svg.appendChild(s("text", { x: x(t), y: base + 17, class: "tick", "text-anchor": anchor }, timeLabel(t, t1 - t0)));
  });
  rows.forEach((r, i) => {
    const cy = M.top + i * rowH + rowH / 2;
    svg.appendChild(s("text", { x: left - 10, y: cy + 4, class: "row-label", "text-anchor": "end" }, r.label));
    const bx = x(r.start);
    const bw = Math.max(x(r.end) - bx, 3);
    const bar = s("rect", { x: bx, y: cy - 5, width: bw, height: 10, class: "bar grow-x fill-s1", tabindex: 0 });
    setVar(bar, "--i", i);
    const hit = s("rect", { x: left, y: cy - rowH / 2, width: W - left, height: rowH, class: "hit" });
    const show = () =>
      showTip(W, tip, wrap, svg, bx + bw / 2, [
        h("div", {}, h("strong", {}, r.label)),
        ...r.detail.map((d) => h("div", { class: "muted" }, d)),
      ]);
    for (const el of [bar, hit]) {
      el.addEventListener("pointermove", show);
      el.addEventListener("pointerleave", () => {
        hideTip(tip);
      });
    }
    bar.addEventListener("focus", show);
    bar.addEventListener("blur", () => {
      hideTip(tip);
    });
    svg.append(hit, bar);
  });
  return wrap;
}

/** Single-series horizontal bars with the value at the tip. rows: [{label, value, detail?}] */
export function barChart({ rows, label, fmt = (v) => fmtNum(v, 0), width = DEFAULT_W }) {
  const W = width;
  const rowH = 28;
  const left = 170;
  const height = rows.length * rowH + M.top + 8;
  const { svg, tip, wrap } = frame(W, height, label);
  if (rows.length === 0) return wrap;
  const max = Math.max(...rows.map((r) => r.value), 1);
  const x = (v) => (v / max) * (W - left - 90);
  svg.appendChild(s("line", { x1: left, x2: left, y1: M.top - 4, y2: height - 4, class: "axis" }));
  rows.forEach((r, i) => {
    const cy = M.top + i * rowH + rowH / 2;
    const bw = Math.max(x(r.value), 2);
    svg.appendChild(s("text", { x: left - 10, y: cy + 4, class: "row-label", "text-anchor": "end" }, r.label));
    // Sharp bar anchored to the baseline; it grows in from the axis, then its value label fades in.
    const bar = s("rect", { x: left, y: cy - 7, width: bw, height: 14, class: "fill-s1 bar grow-x", tabindex: 0 });
    setVar(bar, "--i", i);
    svg.appendChild(bar);
    const value = s("text", { x: left + bw + 6, y: cy + 4, class: "end-label reveal" }, fmt(r.value));
    setVar(value, "--i", i);
    svg.appendChild(value);
    const show = () =>
      showTip(W, tip, wrap, svg, left + bw, [
        tipRow(fmt(r.value), r.label),
        ...(r.detail ?? []).map((d) => h("div", { class: "muted" }, d)),
      ]);
    bar.addEventListener("pointermove", show);
    bar.addEventListener("pointerleave", () => {
      hideTip(tip);
    });
    bar.addEventListener("focus", show);
    bar.addEventListener("blur", () => {
      hideTip(tip);
    });
  });
  return wrap;
}

/**
 * Stacked columns per bucket (e.g. events per day). keys: [{key, label, cls}] in fixed slot order;
 * buckets: [{label, t, values: {key: n}}].
 */
export function stackedColumns({ buckets, keys, label, height = 200, width = DEFAULT_W }) {
  const W = width;
  const { svg, tip, wrap } = frame(W, height, label);
  if (buckets.length === 0) return wrap;
  const totals = buckets.map((b) => keys.reduce((sum, k) => sum + (b.values[k.key] ?? 0), 0));
  const ticks = niceTicks(0, Math.max(...totals, 1), 4).filter((t) => Number.isInteger(t));
  const top = ticks[ticks.length - 1] || 1;
  const y = (v) => height - M.bottom - (v / top) * (height - M.top - M.bottom);
  yAxis(W, svg, ticks, y, (v) => fmtNum(v, 0));
  const band = (W - M.left - M.right) / buckets.length;
  const bw = Math.min(24, band * 0.7);
  const base = height - M.bottom;
  svg.appendChild(s("line", { x1: M.left, x2: W - M.right, y1: base, y2: base, class: "axis" }));
  const every = Math.ceil(buckets.length / 8);
  buckets.forEach((b, i) => {
    const cx = M.left + band * i + band / 2;
    if (i % every === 0)
      svg.appendChild(s("text", { x: cx, y: base + 17, class: "tick", "text-anchor": "middle" }, b.label));
    let acc = 0;
    const col = s("g", { class: "grow-y" });
    setVar(col, "--i", i);
    svg.appendChild(col);
    const present = keys.filter((k) => (b.values[k.key] ?? 0) > 0);
    present.forEach((k, j) => {
      const v = b.values[k.key];
      const yTop = y(acc + v);
      const yBot = y(acc);
      const gap = j > 0 ? 2 : 0; // 2px surface gap between stacked segments
      const hgt = Math.max(yBot - yTop - gap, 1);
      col.appendChild(s("rect", { x: cx - bw / 2, y: yTop, width: bw, height: hgt, class: k.cls }));
      acc += v;
    });
    const hit = s("rect", { x: cx - band / 2, y: M.top, width: band, height: base - M.top, class: "hit", tabindex: 0 });
    const show = () =>
      showTip(W, tip, wrap, svg, cx, [
        h("div", {}, h("strong", {}, `${totals[i]} total`), " ", h("span", { class: "muted" }, b.label)),
        ...keys.map((k) => tipRow(String(b.values[k.key] ?? 0), k.label, `rect-key ${k.cls}`)),
      ]);
    hit.addEventListener("pointermove", show);
    hit.addEventListener("pointerleave", () => {
      hideTip(tip);
    });
    hit.addEventListener("focus", show);
    hit.addEventListener("blur", () => {
      hideTip(tip);
    });
    svg.appendChild(hit);
  });
  return wrap;
}

/**
 * Regime history as two aligned strips (composite encoding instead of 7 hues):
 * trend state (3 categorical slots) and volatility state (one-hue ordinal ramp). Runs of equal state
 * are merged; a crosshair tooltip gives the full classification at any time.
 */
export function regimeStrips({ observations, trendClass, volClass, label, width = DEFAULT_W }) {
  const W = width;
  const rowH = 22;
  const height = M.top + rowH * 2 + 12 + M.bottom;
  const { svg, tip, wrap } = frame(W, height, label);
  if (observations.length === 0) return wrap;
  const pts = observations.map((o) => ({ ...o, t: Date.parse(o.feature_timestamp) }));
  const t0 = pts[0].t;
  const t1 = pts[pts.length - 1].t;
  const step = pts.length > 1 ? (t1 - t0) / (pts.length - 1) : 3_600_000;
  const x = (t) => M.left + ((t - t0) / (t1 - t0 + step || 1)) * (W - M.left - M.right);
  const rows = [
    { name: "Trend", key: "trend_state", cls: trendClass, y: M.top },
    { name: "Volatility", key: "volatility_state", cls: volClass, y: M.top + rowH + 6 },
  ];
  const strips = s("g", { class: "wipe" });
  for (const row of rows) {
    svg.appendChild(
      s("text", { x: M.left - 8, y: row.y + rowH / 2 + 4, class: "row-label", "text-anchor": "end" }, row.name),
    );
    let start = 0;
    for (let i = 1; i <= pts.length; i++) {
      if (i < pts.length && pts[i][row.key] === pts[start][row.key]) continue;
      const xs = x(pts[start].t);
      const xe = i < pts.length ? x(pts[i].t) : x(t1 + step);
      const w = xe - xs;
      const gap = Math.min(2, w * 0.25);
      strips.appendChild(
        s("rect", {
          x: xs,
          y: row.y,
          width: Math.max(w - gap, 0.5),
          height: rowH,
          class: row.cls(pts[start][row.key]),
        }),
      );
      start = i;
    }
  }
  svg.appendChild(strips);
  const base = height - M.bottom;
  svg.appendChild(s("line", { x1: M.left, x2: W - M.right, y1: base, y2: base, class: "axis" }));
  timeTicks(t0, t1 + step, 4).forEach((t, i, all) => {
    const anchor = i === 0 ? "start" : i === all.length - 1 ? "end" : "middle";
    svg.appendChild(s("text", { x: x(t), y: base + 17, class: "tick", "text-anchor": anchor }, timeLabel(t, t1 - t0)));
  });
  const cross = s("line", { x1: 0, x2: 0, y1: M.top - 2, y2: base, class: "crosshair" });
  const hit = s("rect", { x: M.left, y: 0, width: W - M.left - M.right, height: base, class: "hit", tabindex: 0 });
  svg.append(cross, hit);
  const show = (xs) => {
    const idx = Math.max(
      0,
      Math.min(pts.length - 1, Math.floor(((xs - M.left) / (W - M.left - M.right)) * pts.length)),
    );
    const o = pts[idx];
    place(cross, x(o.t), 0);
    showTip(W, tip, wrap, svg, x(o.t), [
      h("div", {}, h("strong", {}, o.regime_label.replaceAll("_", " "))),
      h(
        "div",
        { class: "muted" },
        `trend ${o.trend_state} · volatility ${o.volatility_state} · momentum ${o.momentum_state}`,
      ),
      h(
        "div",
        { class: "muted" },
        `confidence ${o.confidence === null ? "n/a" : fmtNum(o.confidence, 2)}${o.in_warmup ? " · warm-up" : ""}`,
      ),
      h("div", { class: "muted" }, fmtUtc(o.feature_timestamp)),
    ]);
  };
  hit.addEventListener("pointermove", (e) => show(svgX(W, svg, e)));
  hit.addEventListener("pointerleave", () => {
    cross.classList.remove("on");
    hideTip(tip);
  });
  hit.addEventListener("focus", () => show(W - M.right - 1));
  hit.addEventListener("blur", () => {
    hideTip(tip);
  });
  return wrap;
}
