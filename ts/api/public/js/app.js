// QuantLab dashboard (read-only). Vanilla ES modules, no build step. All text is inserted as text
// nodes via dom.js; the only action is engaging the kill switch (with confirmation).
import { barChart, legend, lineChart, rangeChart, regimeStrips, stackedColumns, tableView, widthOf } from "./charts.js";
import {
  clear,
  extLink,
  fmtAge,
  fmtDate,
  fmtDecimal,
  fmtMetric,
  fmtNum,
  fmtPct,
  fmtUtc,
  h,
  humanize,
  polishTable,
} from "./dom.js";
import { fadeIn, leave, reducedMotion, settle, setVar, swapContent } from "./motion.js";

// ------------------------------------------------------------------ data access
class ApiFailure extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function fetchJson(path) {
  const res = await fetch(path, { headers: { accept: "application/json" } });
  const body = await res.json().catch(() => null);
  if (!res.ok) throw new ApiFailure(res.status, body?.error?.message ?? res.statusText);
  return body;
}

// Several cards on one page read the same endpoint (e.g. the overview strip and its cards); share one
// request per path for a few seconds. Refresh clears it. Results are treated as read-only.
const apiCache = new Map();
const API_TTL_MS = 5000;

function api(path) {
  const hit = apiCache.get(path);
  if (hit && Date.now() - hit.at < API_TTL_MS) return hit.promise;
  const promise = fetchJson(path);
  apiCache.set(path, { at: Date.now(), promise });
  promise.catch(() => apiCache.delete(path));
  return promise;
}

// Reload functions of the cards and stats on the current page (used by Refresh).
let reloaders = [];

const qs = (params) => {
  const u = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") u.set(k, String(v));
  const s = u.toString();
  return s ? `?${s}` : "";
};

// ------------------------------------------------------------------ UI primitives
const STATUS = {
  good: [
    "pass",
    "ok",
    "healthy",
    "verified_primary",
    "corroborated",
    "approved",
    "approve",
    "filled",
    "accepted",
    "succeeded",
    "completed",
    "in_sync",
    "observed",
    "disengaged",
    "valid",
  ],
  warning: [
    "warn",
    "degraded",
    "watch",
    "draft",
    "unverified",
    "partially_filled",
    "inconclusive",
    "needs_more_research",
    "running",
    "delayed",
    "partial",
    "reviewed",
    "resynced",
    "estimated",
  ],
  serious: [
    "stale",
    "paused",
    "returned_for_research",
    "needs_revision",
    "investigate",
    "expired",
    "unavailable",
    "gap_detected",
  ],
  critical: [
    "fail",
    "failed",
    "rejected",
    "reject",
    "halted",
    "disputed",
    "retracted",
    "engaged",
    "down",
    "cancelled",
    "blocking",
    "invalid",
  ],
};
const ICON = { good: "✓", warning: "!", serious: "▲", critical: "✕", neutral: "•" };

function statusKind(value) {
  for (const [kind, list] of Object.entries(STATUS)) if (list.includes(String(value))) return kind;
  return "neutral";
}

/** Status pill: icon + label + color (never color alone). */
function badge(value, kind = statusKind(value)) {
  return h(
    "span",
    { class: `badge status-${kind}` },
    h("span", { "aria-hidden": "true" }, ICON[kind]),
    " ",
    humanize(value),
  );
}

/** Signed quote amount with a subtle up/down accent; the sign and arrow carry the meaning too. */
function signed(v, digits = 2) {
  const n = typeof v === "number" ? v : Number(v);
  if (v === null || v === undefined || v === "" || !Number.isFinite(n)) return "—";
  const cls = n > 0 ? "sig-pos" : n < 0 ? "sig-neg" : "sig-flat";
  const arrow = n > 0 ? "▲ " : n < 0 ? "▼ " : "";
  return h("span", { class: cls }, arrow, n > 0 ? "+" : "", fmtNum(n, digits));
}

/** Signed percentage of a ratio (0.0123 -> ▲ +1.23%). */
function signedPct(ratio, digits = 2) {
  const n = Number(ratio);
  if (!Number.isFinite(n)) return "—";
  const cls = n > 0 ? "sig-pos" : n < 0 ? "sig-neg" : "sig-flat";
  return h("span", { class: cls }, n > 0 ? "▲ +" : n < 0 ? "▼ " : "", fmtPct(n, digits));
}

/** Direction / side with an accent and an arrow (long, buy = up; short, sell = down). */
function sideText(v) {
  const t = String(v ?? "—");
  const up = /^(long|buy|up|bullish|positive)$/i.test(t);
  const down = /^(short|sell|down|bearish|negative)$/i.test(t);
  if (!up && !down) return humanize(t);
  return h("span", { class: up ? "sig-pos" : "sig-neg" }, up ? "▲ " : "▼ ", humanize(t));
}

const empty = (msg) => h("p", { class: "empty" }, h("strong", {}, "No data yet. "), msg);

function table(columns, rows, opts = {}) {
  if (rows.length === 0) return empty(opts.empty ?? "No records.");
  const el = h(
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
          columns.map(([label]) => h("th", {}, label)),
        ),
      ),
      h(
        "tbody",
        {},
        rows.map((r) =>
          h(
            "tr",
            {},
            columns.map(([, fn]) => h("td", {}, fn(r))),
          ),
        ),
      ),
    ),
  );
  polishTable(el.querySelector("table"), opts);
  return el;
}

const kv = (pairs) =>
  h(
    "dl",
    { class: "kv" },
    pairs.filter(Boolean).map(([k, v]) => [h("dt", {}, k), h("dd", {}, v ?? "—")]),
  );

const tile = (label, value, sub, hero = false) =>
  h(
    "div",
    { class: hero ? "tile hero" : "tile" },
    h("div", { class: "tile-label" }, label),
    h("div", { class: "tile-value" }, value),
    sub ? h("div", { class: "tile-sub" }, sub) : null,
  );

const provenance = (...parts) => h("p", { class: "provenance" }, parts.filter(Boolean).join(" · "));
const code = (t) => h("code", {}, t);
const hostOf = (url) => {
  try {
    return new URL(url).hostname;
  } catch {
    return String(url);
  }
};
const strategyRef = (s) => (s ? `${s.strategy_id}@${s.strategy_version}` : "—");
const instrumentText = (i) => (i ? `${i.symbol} ${i.market_type}` : "—");

/** A card whose body loads asynchronously; failures are shown in the card, never break the page. */
function card(title, source, loader, opts = {}) {
  const body = h(
    "div",
    { class: "card-body", "aria-busy": "true" },
    h("div", { class: "skeleton", "aria-hidden": "true" }, h("span"), h("span"), h("span")),
    h("span", { class: "sr-only" }, "Loading…"),
  );
  const el = h(
    "section",
    { class: `card span-${opts.span ?? (opts.wide ? 12 : 6)}`, id: opts.id },
    h("header", {}, h("h2", {}, title), source ? h("span", { class: "source" }, "source: ", code(source)) : null),
    body,
  );
  const run = (quiet = false) =>
    Promise.resolve()
      .then(() => loader(body))
      .then((nodes) => swapContent(body, [nodes].flat(), { quiet }))
      .catch((err) =>
        swapContent(
          body,
          [
            h(
              "p",
              { class: "error" },
              badge("failed", "critical"),
              ` Could not load ${source ?? title}: ${err.message}`,
            ),
          ],
          { quiet },
        ),
      )
      .finally(() => body.removeAttribute("aria-busy"));
  reloaders.push({ el, run: () => run(true) });
  run();
  return el;
}

/**
 * At-a-glance strip: one clickable tile per question ("is the price moving?", "is data fresh?").
 * Each tile loads on its own; `load` returns {value, sub, kind}. Kind tints a 2px edge and is always
 * paired with text, never colour alone.
 */
function statTile(label, href, load, targetId) {
  const value = h("div", { class: "stat-value" }, h("span", { class: "stat-skeleton", "aria-hidden": "true" }));
  const sub = h("div", { class: "stat-sub" }, " ");
  const el = h("a", { class: "stat", href }, h("div", { class: "stat-label" }, label), value, sub);
  if (targetId) el.addEventListener("click", (e) => focusCard(e, targetId));
  const run = () =>
    Promise.resolve()
      .then(load)
      .then((r) => {
        clear(value).append(...[r.value].flat());
        clear(sub).append(...[r.sub ?? " "].flat());
        el.className = `stat status-${r.kind ?? "neutral"}`;
      })
      .catch((err) => {
        clear(value).append("—");
        clear(sub).append(`unavailable: ${err.message}`);
        el.className = "stat status-serious";
      })
      .finally(() => fadeIn(value));
  reloaders.push({ el, run });
  run();
  return el;
}

/** Scroll to a card on the current page and briefly highlight its frame. */
function focusCard(e, id) {
  const target = document.getElementById(id);
  if (!target) return;
  e.preventDefault();
  target.scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth", block: "start" });
  target.classList.remove("flash");
  void target.getBoundingClientRect();
  target.classList.add("flash");
}

const summary = (label, tiles) => h("section", { class: "summary", "aria-label": label }, tiles);

/** Signed amount as plain nodes for a stat value (arrow + sign + number). */
const pnlValue = (n) => signed(n);

async function pnlStats() {
  const trades = payloads(await api("/execution/outcomes?limit=500"));
  const net = trades.reduce((a, t) => a + (Number(t.net_pnl_quote) || 0), 0);
  const wins = trades.filter((t) => Number(t.net_pnl_quote) > 0).length;
  return { trades, net, wins };
}

function killStat() {
  return statTile("Kill switch", "#risk", async () => {
    const ks = await api("/risk/kill-switch");
    return ks.engaged
      ? { value: "ENGAGED", sub: `set by ${humanize(ks.source)}`, kind: "critical" }
      : { value: "off", sub: "trading allowed", kind: "good" };
  });
}

function overviewSummary() {
  return summary("At a glance", [
    statTile("BTC/USDT spot", "#market", async () => {
      const snaps = (await api("/market/snapshot/latest")).snapshots.map((r) => r.payload).filter(Boolean);
      const p = snaps.find((x) => x.instrument.market_type === "spot") ?? snaps[0];
      if (!p) return { value: "—", sub: "no snapshot yet" };
      const r1 = p.metrics.find((m) => m.name === "return_1")?.value;
      return {
        value: fmtDecimal(p.close_price),
        sub: [Number.isFinite(r1) ? signedPct(r1) : "", ` ${p.timeframe} · candle ${fmtAge(p.as_of)}`],
        kind: p.data_quality_status === "ok" ? "neutral" : statusKind(p.data_quality_status),
      };
    }),
    statTile("Regime (default model)", "#regimes", async () => {
      const items = (await api("/regimes/latest")).items;
      const r = items.find((i) => regimeModelRole(i, i.payload ?? i.contract ?? i) === "default") ?? items[0];
      if (!r) return { value: "—", sub: "not classified yet" };
      const c = r.payload ?? r.contract ?? r;
      const conf = r.confidence ?? c.confidence;
      return {
        value: humanize(r.regime_label ?? c.regime_label),
        sub: `confidence ${conf === null || conf === undefined ? "n/a" : fmtNum(conf, 2)} · ${fmtAge(r.feature_timestamp ?? c.feature_timestamp)}`,
      };
    }),
    statTile(
      "Data health",
      "#overview",
      async () => {
        const hl = await api("/health");
        const n = hl.stale_flags.length;
        return {
          value: [h("span", { "aria-hidden": "true" }, `${ICON[statusKind(hl.status)]} `), humanize(hl.status)],
          sub: n ? `${n} stale flag${n === 1 ? "" : "s"}` : "all feeds fresh",
          kind: statusKind(hl.status),
        };
      },
      "overview-health",
    ),
    killStat(),
    statTile("Paper PnL (net, derived)", "#execution", async () => {
      const { trades, net, wins } = await pnlStats();
      if (trades.length === 0) return { value: "—", sub: "no closed trades" };
      return {
        value: pnlValue(net),
        sub: `${trades.length} trades · win rate ${fmtPct(wins / trades.length, 0)}`,
      };
    }),
    statTile("News", "#news", async () => {
      const ev = (await api("/news/events?limit=50")).items;
      if (ev.length === 0) return { value: "—", sub: "no events collected" };
      const unverified = ev.filter((e) => statusKind(e.verification_status) !== "good").length;
      return {
        value: `${unverified} unverified`,
        sub: `of latest ${ev.length} · newest ${fmtAge(ev[0].first_discovered_at)}`,
        kind: unverified ? "warning" : "good",
      };
    }),
  ]);
}

function executionSummary() {
  return summary("Paper trading at a glance", [
    statTile("Net PnL (derived)", "#execution", async () => {
      const { trades, net } = await pnlStats();
      return trades.length
        ? { value: pnlValue(net), sub: "sum of closed trades, after costs" }
        : { value: "—", sub: "no closed trades" };
    }),
    statTile("Closed trades", "#execution", async () => {
      const { trades, wins } = await pnlStats();
      return trades.length
        ? { value: String(trades.length), sub: `${wins} winners · win rate ${fmtPct(wins / trades.length, 0)}` }
        : { value: "0", sub: "no closed trades" };
    }),
    statTile("Open positions", "#execution", async () => {
      const pos = payloads(await api("/execution/positions")).filter((p) => Number(p.quantity) !== 0);
      const upnl = pos.reduce((a, p) => a + (Number(p.unrealized_pnl_quote) || 0), 0);
      return { value: String(pos.length), sub: pos.length ? ["unrealized ", signed(upnl)] : "flat" };
    }),
    killStat(),
  ]);
}

function validationNote(items) {
  const bad = items.filter((i) => i.validation && i.validation.valid === false).length;
  return bad
    ? h("p", { class: "error" }, badge("invalid"), ` ${bad} record(s) failed schema validation and are withheld.`)
    : null;
}

const payloads = (res) => res.items.filter((r) => r.payload).map((r) => r.payload);

// ------------------------------------------------------------------ kill switch (header + card)
let lastKillState = null;

function killPill(label, kind) {
  return h(
    "span",
    { class: `badge status-${kind}` },
    h("span", { class: "live-dot", "aria-hidden": "true" }),
    h("span", { "aria-hidden": "true" }, ICON[kind]),
    label,
  );
}

async function refreshKillBadge() {
  const slot = document.getElementById("kill-badge");
  let node;
  let state;
  try {
    const ks = await api("/risk/kill-switch");
    state = ks.engaged ? `engaged:${ks.source}` : "disengaged";
    node = ks.engaged
      ? killPill(`kill switch engaged (${ks.source})`, "critical")
      : killPill("kill switch off", "good");
  } catch (err) {
    state = `unknown:${err.message}`;
    node = killPill(`kill switch status unknown: ${err.message}`, "serious");
  }
  if (state === lastKillState) return;
  lastKillState = state;
  const link = h("a", { href: "#risk", class: "kill-link", title: "Open Validation & Risk (kill switch)" }, node);
  clear(slot).appendChild(link);
  fadeIn(link);
}

function engageDialog(onDone) {
  const actor = h("input", {
    name: "actor_id",
    required: true,
    maxlength: 100,
    pattern: "[A-Za-z0-9_.@-]+",
    autocomplete: "username",
  });
  const reason = h("textarea", { name: "reason", required: true, minlength: 3, maxlength: 500, rows: 3 });
  const confirmInput = h("input", { name: "confirm", required: true, placeholder: "ENGAGE", autocomplete: "off" });
  const msg = h("p", { class: "muted" });
  const dialog = h(
    "dialog",
    { class: "engage-dialog", "aria-labelledby": "engage-title" },
    h(
      "form",
      { method: "dialog" },
      h("h2", { id: "engage-title" }, "Engage emergency stop"),
      h(
        "p",
        {},
        "This creates the KILL_SWITCH file in the data directory. The risk engine then rejects every exposure-increasing order. ",
        h("strong", {}, "It cannot be undone from the dashboard"),
        ": a human must remove the file and disengage with the quantlab CLI.",
      ),
      h("label", {}, "Your operator id", actor),
      h("label", {}, "Reason (recorded in the audit log)", reason),
      h("label", {}, "Type ENGAGE to confirm", confirmInput),
      msg,
      h(
        "div",
        { class: "actions" },
        h("button", { type: "button", class: "secondary", on: { click: () => dialog.close() } }, "Cancel"),
        h("button", { type: "submit", class: "danger" }, "Engage kill switch"),
      ),
    ),
  );
  dialog.querySelector("form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (confirmInput.value !== "ENGAGE") {
      msg.textContent = "Type ENGAGE exactly to confirm.";
      return;
    }
    msg.textContent = "Engaging…";
    try {
      const res = await fetch("/risk/kill-switch/engage", {
        method: "POST",
        headers: { "content-type": "application/json", accept: "application/json" },
        body: JSON.stringify({
          actor_id: actor.value.trim(),
          reason: reason.value.trim(),
          confirm: confirmInput.value,
        }),
      });
      const body = await res.json();
      if (!res.ok) throw new Error(body?.error?.message ?? res.statusText);
      dialog.close();
      onDone(body);
    } catch (err) {
      msg.textContent = `Failed: ${err.message}`;
    }
  });
  document.body.appendChild(dialog);
  return dialog;
}

function killSwitchCard(opts = {}) {
  return card(
    "Kill switch / emergency stop",
    "GET /risk/kill-switch",
    async () => {
      const ks = await api("/risk/kill-switch");
      const result = h("div");
      const button = h(
        "button",
        {
          class: "danger",
          type: "button",
          on: {
            click: () => {
              const dlg = engageDialog((r) => {
                clear(result).appendChild(
                  h(
                    "p",
                    {},
                    badge("engaged", "critical"),
                    r.file_created ? " Kill switch file created." : " Kill switch file was already present.",
                    r.audit_logged ? ` Audit entry #${r.audit_id}.` : ` Audit log write FAILED: ${r.audit_error}`,
                  ),
                );
                refreshKillBadge();
              });
              dlg.showModal();
            },
          },
        },
        "Engage kill switch…",
      );
      return [
        h(
          "div",
          { class: "kill-state" },
          ks.engaged ? badge("engaged", "critical") : badge("disengaged", "good"),
          h("span", { class: "muted" }, ` determined by: ${humanize(ks.source)}`),
        ),
        kv([
          ["File override", ks.file_present ? "present (engaged while it exists)" : "absent"],
          ks.file_content
            ? [
                "File reason",
                `${ks.file_content.reason ?? "—"} (${ks.file_content.actor ?? "?"}, ${fmtUtc(ks.file_content.engaged_at)})`,
              ]
            : null,
          ["DB state", ks.db_engaged === null ? "unknown (fails closed)" : ks.db_engaged ? "engaged" : "disengaged"],
          [
            "Last DB transition",
            ks.changed_at ? `${fmtUtc(ks.changed_at)} by ${ks.actor}: ${ks.reason}` : "none recorded",
          ],
          ks.error ? ["Error", ks.error] : null,
        ]),
        ks.history.length
          ? tableView(
              [
                { label: "When", value: (r) => fmtUtc(r.changed_at) },
                { label: "State", value: (r) => (r.engaged ? "engaged" : "disengaged") },
                { label: "Actor", value: (r) => r.actor },
                { label: "Reason", value: (r) => r.reason },
              ],
              ks.history,
              "Transition history",
            )
          : null,
        h(
          "div",
          { class: "actions" },
          button,
          h("span", { class: "muted" }, "Disengaging is CLI-only (human actor required)."),
        ),
        result,
      ];
    },
    opts,
  );
}

// ------------------------------------------------------------------ shared renderers
function snapshotTiles(snaps) {
  if (snaps.length === 0) return [empty("No MarketSnapshot has been published (run `quantlab market snapshot`).")];
  const ordered = [...snaps].sort(
    (a, b) =>
      (a.payload.instrument.market_type === "spot" ? -1 : 1) - (b.payload.instrument.market_type === "spot" ? -1 : 1),
  );
  const metric = (p, name) => p.metrics.find((m) => m.name === name);
  return ordered.map((rec, i) => {
    const p = rec.payload;
    const pick = ["return_1", "realized_vol_24", "relative_volume_24", "spread_bps"]
      .map((n) => metric(p, n))
      .filter(Boolean);
    return h(
      "div",
      { class: "snapshot" },
      h(
        "div",
        { class: "tiles" },
        tile(
          `${instrumentText(p.instrument)} ${p.timeframe} close (${p.instrument.quote_asset})`,
          fmtDecimal(p.close_price),
          `candle closed ${fmtUtc(p.as_of)}`,
          i === 0,
        ),
        pick.map((m) =>
          tile(
            humanize(m.name),
            m.name === "return_1" && Number.isFinite(m.value) && m.value !== 0
              ? h(
                  "span",
                  { class: m.value > 0 ? "sig-pos" : "sig-neg" },
                  m.value > 0 ? "▲ +" : "▼ ",
                  fmtMetric(m.value, m.unit),
                )
              : fmtMetric(m.value, m.unit),
            `${m.status} · ${m.feature_ref}`,
          ),
        ),
      ),
      h("p", {}, "Data quality: ", badge(p.data_quality_status)),
      provenance(
        `producer ${p.provenance.producer}@${p.provenance.producer_version}`,
        `published ${fmtUtc(p.provenance.created_at)}`,
        `quality report ${p.quality_report_id ?? "none"}`,
      ),
    );
  });
}

/** Engine 04's default model is primary; every other model is labelled as an alternative. */
function regimeModelRole(r, c) {
  if (r.model_role) return r.model_role;
  const id = r.model_id ?? c.model?.model_id;
  return id === "regime_rules" ? "default" : "alternative";
}

function regimeCurrent(res) {
  if (res.items.length === 0) return [empty("No regime classification exists yet (run `quantlab regime classify`).")];
  // The API lists the default model first; keep that order defensively for older responses.
  const items = res.items
    .map((r, i) => ({ r, i, role: regimeModelRole(r, r.payload ?? r.contract ?? r) }))
    .sort((a, b) => Number(b.role === "default") - Number(a.role === "default") || a.i - b.i);
  const blocks = items.slice(0, 4).map(({ r, role }) => {
    const c = r.payload ?? r.contract ?? r;
    const label = r.regime_label ?? c.regime_label;
    const conf = r.confidence ?? c.confidence;
    const calibrated = r.confidence_calibrated ?? c.confidence_calibrated;
    const model = r.model_id
      ? `${r.model_id}@${r.model_version}`
      : c.model
        ? `${c.model.model_id}@${c.model.model_version}`
        : "—";
    const tf = r.timeframe ?? c.timeframe;
    const inst = r.instrument_id ?? instrumentText(c.instrument);
    return h(
      "div",
      { class: role === "default" ? "regime" : "regime regime-alt" },
      h(
        "div",
        { class: "regime-role muted" },
        role === "default"
          ? "Default model (rule baseline)"
          : "Alternative model (research comparison, not the default)",
      ),
      h("div", { class: "regime-label" }, humanize(label)),
      kv([
        ["Series", `${inst} ${tf}`],
        ["Trend / volatility", `${r.trend_state ?? c.trend_state} / ${r.volatility_state ?? c.volatility_state}`],
        ["Momentum / liquidity", `${r.momentum_state ?? c.momentum_state} / ${r.liquidity_state ?? c.liquidity_state}`],
        [
          "Confidence",
          conf === null || conf === undefined
            ? "n/a"
            : `${fmtNum(conf, 2)} (${calibrated ? "calibrated" : "uncalibrated score"})`,
        ],
        ["Model", model],
      ]),
      provenance(
        `bar closed ${fmtUtc(r.feature_timestamp ?? c.feature_timestamp)}`,
        `classified ${fmtUtc(r.classified_at ?? c.classified_at)}`,
        `source ${res.source}`,
      ),
    );
  });
  return h("div", { class: "regime-list" }, blocks);
}

function eventList(items) {
  if (items.length === 0) return empty("No news events match (run `quantlab news collect`).");
  return h(
    "ul",
    { class: "events" },
    items.map((e) =>
      h(
        "li",
        {},
        h(
          "div",
          { class: "event-head" },
          badge(e.verification_status),
          " ",
          h("span", { class: "tag" }, humanize(e.category)),
          e.scheduled ? h("span", { class: "tag" }, "scheduled") : null,
        ),
        h("div", { class: "event-title" }, e.canonical_title),
        h(
          "div",
          { class: "muted small" },
          `published ${e.first_published_at ? fmtUtc(e.first_published_at) : "unknown"} · discovered ${fmtUtc(e.first_discovered_at)} · ${e.article_count} article(s)`,
        ),
        e.primary_source_url ? h("div", { class: "small" }, "Primary source: ", extLink(e.primary_source_url)) : null,
        e.articles?.length
          ? h(
              "ul",
              { class: "articles" },
              e.articles.map((a) =>
                h(
                  "li",
                  { class: "small" },
                  extLink(a.url, a.headline),
                  h(
                    "span",
                    { class: "muted" },
                    ` — ${a.source_name} (${humanize(a.source_type)}), ${a.published_at ? fmtUtc(a.published_at) : "publication time unknown"}`,
                  ),
                ),
              ),
            )
          : null,
      ),
    ),
  );
}

function calendarTable(items) {
  return table(
    [
      ["Scheduled", (r) => fmtUtc(r.scheduled_time)],
      ["", (r) => h("span", { class: "muted small" }, fmtAge(r.scheduled_time))],
      ["Event", (r) => r.name],
      ["Country", (r) => r.country],
      [
        "Importance",
        (r) =>
          badge(r.importance, r.importance === "high" ? "serious" : r.importance === "medium" ? "warning" : "neutral"),
      ],
      ["Status", (r) => humanize(r.status)],
      ["Actual / consensus", (r) => `${r.actual ?? r.actual_status} / ${r.consensus ?? r.consensus_status}`],
      ["Source", (r) => extLink(r.source_url, hostOf(r.source_url))],
      ["Known at", (r) => h("span", { class: "small" }, fmtUtc(r.known_at))],
    ],
    items,
    { empty: "No calendar events in this window (run `quantlab news calendar-sync`)." },
  );
}

// ------------------------------------------------------------------ sections
function overview() {
  const now = new Date();
  return [
    overviewSummary(),
    card(
      "BTC market snapshot",
      "GET /market/snapshot/latest",
      async () => snapshotTiles((await api("/market/snapshot/latest")).snapshots.filter((r) => r.payload)),
      { wide: true },
    ),
    card("Current regime", "GET /regimes/latest", async () => regimeCurrent(await api("/regimes/latest")), {
      span: 4,
    }),
    card(
      "Data health",
      "GET /health",
      async () => {
        const hl = await api("/health");
        return [
          h(
            "p",
            {},
            "Overall: ",
            badge(hl.status),
            h("span", { class: "muted" }, ` checked ${fmtUtc(hl.checked_at)}; stale after ${hl.stale_after_hours} h`),
          ),
          hl.stale_flags.length
            ? h(
                "ul",
                { class: "flags" },
                hl.stale_flags.map((f) => h("li", {}, badge("stale", "serious"), " ", f)),
              )
            : h("p", {}, badge("ok"), " no stale flags"),
          Array.isArray(hl.ingestion)
            ? hl.ingestion.length
              ? h(
                  "ul",
                  { class: "jobs", "aria-label": "Ingestion jobs" },
                  hl.ingestion.map((r) =>
                    h(
                      "li",
                      { class: "job" },
                      h("span", { class: "job-name" }, r.job_type),
                      h(
                        "span",
                        { class: "job-age", title: r.last_success_at ? fmtUtc(r.last_success_at) : "never succeeded" },
                        r.last_success_at ? fmtAge(r.last_success_at) : "never",
                      ),
                      r.stale ? badge("stale", "serious") : badge(r.last_status),
                    ),
                  ),
                )
              : empty("No ingestion jobs have run yet.")
            : null,
          hl.live_collector?.present
            ? provenance(
                `live collector: ${hl.live_collector.status}`,
                `heartbeat ${fmtUtc(hl.live_collector.generated_at)} (${fmtAge(hl.live_collector.generated_at)})`,
              )
            : provenance("live collector: no heartbeat file"),
        ];
      },
      { span: 4, id: "overview-health" },
    ),
    card(
      "Latest news events",
      "GET /news/events",
      async () => {
        const ev = await api("/news/events?limit=8&articles=1");
        return [
          eventList(ev.items),
          provenance("newest discovered first", "verification by deterministic rules (never AI)"),
        ];
      },
      { span: 4 },
    ),
    card(
      "Upcoming economic events (14 days)",
      "GET /news/calendar",
      async () => {
        const cal = await api(
          `/news/calendar${qs({ from: now.toISOString(), to: new Date(now.getTime() + 14 * 86_400_000).toISOString() })}`,
        );
        return [calendarTable(cal.items), provenance(`point-in-time as of ${fmtUtc(cal.as_of)}`)];
      },
      { wide: true },
    ),
  ];
}

function market() {
  return [
    card(
      "Price (MarketSnapshot history, spot 1h)",
      "GET /market/snapshots",
      async (body) => {
        const res = await api("/market/snapshots?market_type=spot&timeframe=1h&limit=500");
        const snaps = payloads(res);
        if (new Set(snaps.map((p) => p.as_of)).size < 2) {
          return empty(
            `Only ${snaps.length} MarketSnapshot record(s) at ${new Set(snaps.map((p) => p.as_of)).size} distinct time(s) exist; a price chart needs at least two. Full candle history is stored as Parquet (see Datasets below) and is not served by the API; schedule \`quantlab market snapshot\` to build this series.`,
          );
        }
        const pts = snaps.map((p) => ({ t: Date.parse(p.as_of), v: Number(p.close_price) }));
        const vol = snaps.map((p) => ({
          t: Date.parse(p.as_of),
          v: p.metrics.find((m) => m.name === "realized_vol_24")?.value ?? null,
        }));
        return [
          lineChart({ points: pts, label: "Close price (USDT)", width: widthOf(body) }),
          h("h3", {}, "Realized volatility, 24 bars"),
          lineChart({
            points: vol,
            label: "realized_vol_24",
            fmt: (v) => fmtNum(v, 4),
            height: 160,
            width: widthOf(body),
          }),
          tableView(
            [
              { label: "Candle close (UTC)", value: (p) => fmtUtc(p.as_of) },
              { label: "Close", value: (p) => fmtDecimal(p.close_price) },
              { label: "Quality", value: (p) => p.data_quality_status },
            ],
            snaps,
          ),
        ];
      },
      { wide: true },
    ),
    card(
      "Latest snapshot metrics",
      "GET /market/snapshot/latest",
      async () => {
        const res = await api("/market/snapshot/latest");
        const snaps = res.snapshots.filter((r) => r.payload);
        if (snaps.length === 0) return empty("No MarketSnapshot has been published.");
        return snaps.map((rec) =>
          h(
            "details",
            { class: "table-view" },
            h(
              "summary",
              {},
              `${instrumentText(rec.payload.instrument)} ${rec.payload.timeframe} — as of ${fmtUtc(rec.payload.as_of)}`,
            ),
            table(
              [
                ["Metric", (m) => m.name],
                ["Value", (m) => fmtMetric(m.value, m.unit)],
                ["Unit", (m) => m.unit],
                ["Status", (m) => badge(m.status)],
                ["Feature", (m) => code(m.feature_ref)],
              ],
              rec.payload.metrics,
            ),
          ),
        );
      },
      { wide: true },
    ),
    card("Order book & liquidity", "GET /market/snapshot/latest", async () => {
      const books = payloads({ items: (await api("/market/snapshot/latest")).order_books });
      if (books.length === 0) return empty("No OrderBookSnapshot recorded (run `quantlab market book-snapshot`).");
      return books.map((b) => {
        const bid = b.bids[0];
        const ask = b.asks[0];
        const spread =
          bid && ask ? ((Number(ask[0]) - Number(bid[0])) / ((Number(ask[0]) + Number(bid[0])) / 2)) * 10_000 : null;
        const rows = b.bids.slice(0, 10).map((bl, i) => ({ bid: bl, ask: b.asks[i] }));
        return h(
          "div",
          {},
          h(
            "div",
            { class: "tiles" },
            tile("Best bid", fmtDecimal(String(bid?.[0] ?? "—"))),
            tile("Best ask", fmtDecimal(String(ask?.[0] ?? "—"))),
            tile("Spread", spread === null ? "—" : `${fmtNum(spread, 3)} bps`, "derived for display"),
          ),
          table(
            [
              ["Bid qty", (r) => fmtDecimal(String(r.bid?.[1] ?? "—"))],
              ["Bid", (r) => fmtDecimal(String(r.bid?.[0] ?? "—"))],
              ["Ask", (r) => fmtDecimal(String(r.ask?.[0] ?? "—"))],
              ["Ask qty", (r) => fmtDecimal(String(r.ask?.[1] ?? "—"))],
            ],
            rows,
          ),
          provenance(
            `${instrumentText(b.instrument)}`,
            `received ${fmtUtc(b.receive_time)}`,
            `sequence ${b.sequence_status}`,
            `depth ${b.depth_limit}`,
          ),
        );
      });
    }),
    card("Funding & open interest", "GET /market/derivatives", async (body) => {
      const res = await api("/market/derivatives?limit=500");
      const snaps = payloads(res);
      if (snaps.length === 0)
        return empty("No DerivativesSnapshot recorded (run `quantlab market derivatives-snapshot`).");
      const d = snaps[0];
      const nodes = [
        h(
          "div",
          { class: "tiles" },
          tile(
            "Funding rate",
            d.funding_rate.value === null ? "unavailable" : fmtPct(d.funding_rate.value, 4),
            `${d.funding_rate.status} · funding time ${fmtUtc(d.funding_rate.funding_time)}`,
          ),
          tile(
            "Open interest",
            d.open_interest.value_base === null
              ? "unavailable"
              : `${fmtNum(d.open_interest.value_base, 0)} ${d.instrument.base_asset}`,
            `${d.open_interest.status} · ${fmtUtc(d.open_interest.observed_at)}`,
          ),
          tile(
            "Basis",
            d.basis_bps.value === null ? "unavailable" : `${fmtNum(d.basis_bps.value, 2)} bps`,
            d.basis_bps.status,
          ),
          tile(
            "Liquidations",
            d.liquidations.status === "unavailable" ? "unavailable" : fmtNum(d.liquidations.long_quote),
            d.liquidations.status,
          ),
        ),
        provenance(
          `${instrumentText(d.instrument)} as of ${fmtUtc(d.as_of)}`,
          `mark ${fmtDecimal(d.mark_price)}`,
          `index ${fmtDecimal(d.index_price)}`,
          d.provenance.notes,
        ),
      ];
      if (new Set(snaps.map((p) => p.as_of)).size >= 2)
        nodes.push(
          lineChart({
            points: snaps.map((p) => ({ t: Date.parse(p.as_of), v: p.funding_rate.value })),
            label: "Funding rate",
            fmt: (v) => fmtPct(v, 4),
            height: 160,
            width: widthOf(body),
          }),
        );
      else
        nodes.push(
          h(
            "p",
            { class: "muted small" },
            "Funding history chart appears once DerivativesSnapshot records exist for two or more different times.",
          ),
        );
      return nodes;
    }),
    card(
      "Datasets (coverage)",
      "GET /market/datasets",
      async (body) => {
        const res = await api("/market/datasets?layer=normalized");
        if (res.items.length === 0) return empty("No datasets registered (run `quantlab market ingest-candles`).");
        const rows = res.items
          .filter((d) => d.time_start && d.time_end)
          .map((d) => ({
            label: d.dataset_id.length > 38 ? `${d.dataset_id.slice(0, 36)}…` : d.dataset_id,
            start: Date.parse(d.time_start),
            end: Date.parse(d.time_end),
            detail: [
              `v${d.dataset_version} · ${fmtNum(d.row_count, 0)} rows`,
              `${fmtDate(d.time_start)} → ${fmtUtc(d.time_end)}`,
              `sha256 ${d.content_hash.slice(0, 16)}…`,
            ],
          }));
        return [
          rangeChart({ rows, label: "Normalized dataset time coverage", width: widthOf(body) }),
          tableView(
            [
              { label: "Dataset", value: (d) => d.dataset_id },
              { label: "Version", value: (d) => `v${d.dataset_version} (${d.version_count} total)` },
              { label: "Rows", value: (d) => fmtNum(d.row_count, 0) },
              { label: "Start", value: (d) => fmtUtc(d.time_start) },
              { label: "End", value: (d) => fmtUtc(d.time_end) },
              { label: "Source", value: (d) => d.source_id ?? "—" },
              { label: "Registered", value: (d) => fmtUtc(d.created_at) },
            ],
            res.items,
            "Show dataset table",
          ),
          provenance(res.note),
        ];
      },
      { wide: true },
    ),
    card(
      "Data quality reports",
      "GET /market/quality",
      async () => {
        const res = await api("/market/quality?limit=50");
        return [
          table(
            [
              ["Checked", (r) => fmtUtc(r.checked_at)],
              ["Dataset", (r) => `${r.dataset_kind} ${r.timeframe ?? ""} ${r.instrument_id}`],
              ["Status", (r) => badge(r.status)],
              [
                "Rows obs/exp",
                (r) => `${fmtNum(r.observed_rows, 0)} / ${r.expected_rows === null ? "—" : fmtNum(r.expected_rows, 0)}`,
              ],
              ["Missing", (r) => fmtNum(r.missing_count, 0)],
              ["Dupes", (r) => fmtNum(r.duplicate_count, 0)],
              ["Outliers", (r) => fmtNum(r.outlier_count, 0)],
              ["Stale", (r) => (r.stale ? badge("stale") : "no")],
              [
                "Failing checks",
                (r) =>
                  (r.report?.checks ?? [])
                    .filter((c) => c.status !== "pass")
                    .map((c) => `${c.check} (${c.status})`)
                    .join(", ") || "none",
              ],
            ],
            res.items,
            { empty: "No data quality reports exist." },
          ),
          validationNote(res.items),
        ];
      },
      { wide: true },
    ),
  ];
}

const VERIFIED = new Set(["verified_primary", "corroborated"]);

function news() {
  const out = h("div", { class: "layout" });
  const form = h(
    "form",
    { class: "filters" },
    h(
      "label",
      {},
      "Verification ",
      h(
        "select",
        { name: "verification_status" },
        h("option", { value: "" }, "all"),
        ...["unverified", "corroborated", "verified_primary", "disputed", "retracted"].map((v) =>
          h("option", { value: v }, humanize(v)),
        ),
      ),
    ),
    h(
      "label",
      {},
      "Category ",
      h(
        "select",
        { name: "category" },
        h("option", { value: "" }, "all"),
        ...[
          "monetary_policy",
          "macro_release",
          "institutional_etf",
          "regulation_legal",
          "geopolitical",
          "crypto_ecosystem",
          "exchange_incident",
          "hack_exploit",
          "protocol_development",
          "bitcoin_network",
          "cross_market",
          "other",
        ].map((v) => h("option", { value: v }, humanize(v))),
      ),
    ),
    h(
      "label",
      {},
      "As of (UTC, point-in-time) ",
      h("input", { name: "as_of", placeholder: "2026-12-10T00:00:00Z", size: 22 }),
    ),
    h("button", { type: "submit" }, "Apply"),
  );
  const render = () => {
    const f = new FormData(form);
    const params = {
      verification_status: f.get("verification_status"),
      category: f.get("category"),
      as_of: f.get("as_of"),
    };
    clear(out);
    out.append(
      card(
        "Event timeline (by availability day)",
        "GET /news/events",
        async (body) => {
          const res = await api(`/news/events${qs({ ...params, limit: 500, articles: 0 })}`);
          if (res.items.length === 0) return empty("No events match these filters.");
          const byDay = new Map();
          for (const e of res.items) {
            const day = fmtDate(e.available_at);
            const b = byDay.get(day) ?? {
              label: day.slice(5),
              day,
              values: { verified: 0, unverified: 0, disputed: 0 },
            };
            const k = VERIFIED.has(e.verification_status)
              ? "verified"
              : e.verification_status === "unverified"
                ? "unverified"
                : "disputed";
            b.values[k] += 1;
            byDay.set(day, b);
          }
          const buckets = [...byDay.values()].sort((a, b) => a.day.localeCompare(b.day)).slice(-45);
          const keys = [
            { key: "verified", label: "verified (primary or corroborated)", cls: "fill-s1" },
            { key: "unverified", label: "unverified", cls: "fill-s2" },
            { key: "disputed", label: "disputed / retracted", cls: "fill-s3" },
          ];
          return [
            legend(keys.map((k) => ({ cls: k.cls, label: k.label }))),
            stackedColumns({
              buckets,
              keys,
              label: "News events per day by verification status",
              width: widthOf(body),
            }),
            tableView(
              [
                { label: "Day", value: (b) => b.day },
                ...keys.map((k) => ({ label: k.label, value: (b) => String(b.values[k.key]) })),
              ],
              buckets,
            ),
            provenance(
              `${res.items.length} most recent events${res.point_in_time ? `, as known at ${fmtUtc(res.as_of)}` : ""}`,
              "day = available_at (point-in-time anchor), last 45 days shown",
            ),
          ];
        },
        { wide: true },
      ),
      card(
        "Events with sources",
        "GET /news/events",
        async () => {
          const res = await api(`/news/events${qs({ ...params, limit: 40, articles: 5 })}`);
          return [
            eventList(res.items),
            provenance(
              res.point_in_time ? `point-in-time view as of ${fmtUtc(res.as_of)}` : "current view",
              "links open the original publisher",
            ),
          ];
        },
        { wide: true },
      ),
      card(
        "Economic calendar (next 60 days)",
        "GET /news/calendar",
        async () => {
          const cal = await api(`/news/calendar${qs({ as_of: params.as_of })}`);
          return [
            calendarTable(cal.items),
            provenance(
              `latest version of each entry known at ${fmtUtc(cal.as_of)}`,
              "consensus/actual are never invented: 'unavailable' unless an official source supplies them",
            ),
          ];
        },
        { wide: true },
      ),
    );
  };
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    render();
  });
  render();
  return [form, out];
}

function research() {
  return [
    card(
      "Research questions",
      "GET /research/questions",
      async () => {
        const res = await api("/research/questions?limit=100");
        return [
          table(
            [
              ["Created", (r) => fmtUtc(r.created_at)],
              ["Question", (r) => r.title],
              ["Status", (r) => badge(r.status, "neutral")],
              ["Priority", (r) => r.priority],
              ["Origin", (r) => r.origin],
              ["Review", (r) => badge(r.review_status)],
              ["Hypotheses", (r) => fmtNum(r.hypothesis_count, 0)],
            ],
            res.items,
            { empty: "No research questions recorded yet (Engine 03)." },
          ),
          validationNote(res.items),
        ];
      },
      { wide: true },
    ),
    card(
      "Hypotheses",
      "GET /research/hypotheses",
      async () => {
        const res = await api("/research/hypotheses?limit=100");
        return table(
          [
            ["Hypothesis", (r) => r.statement],
            ["Stage", (r) => humanize(r.stage)],
            ["Status", (r) => badge(r.status)],
            ["Direction", (r) => r.expected_direction],
            ["Experiments", (r) => fmtNum(r.experiment_count, 0)],
            ["Origin / review", (r) => `${r.origin} / ${r.review_status}`],
          ],
          res.items,
          { empty: "No hypotheses recorded yet." },
        );
      },
      { wide: true },
    ),
    card(
      "Experiments",
      "GET /research/experiments",
      async () => {
        const res = await api("/research/experiments?limit=100");
        return table(
          [
            ["Experiment", (r) => code(r.experiment_id)],
            ["Method", (r) => humanize(r.method)],
            [
              "Data",
              (r) => `${r.symbol} ${r.market_type} ${r.timeframe}, ${fmtDate(r.time_start)} → ${fmtDate(r.time_end)}`,
            ],
            ["Runs", (r) => fmtNum(r.run_count, 0)],
            ["Latest run", (r) => (r.latest_run_status ? badge(r.latest_run_status) : "never run")],
            ["Sample", (r) => (r.latest_run_sample_size === null ? "—" : fmtNum(r.latest_run_sample_size, 0))],
            ["Finished", (r) => fmtUtc(r.latest_run_finished_at)],
          ],
          res.items,
          { empty: "No experiments registered yet." },
        );
      },
      { wide: true },
    ),
    card(
      "Findings (accepted, rejected and inconclusive)",
      "GET /research/findings",
      async () => {
        const res = await api("/research/findings?limit=200");
        const counts = { accepted: 0, rejected: 0, inconclusive: 0 };
        for (const f of res.items) counts[f.conclusion] += 1;
        return [
          h(
            "div",
            { class: "tiles" },
            Object.entries(counts).map(([k, v]) => tile(k, String(v))),
          ),
          table(
            [
              ["Decided", (r) => fmtUtc(r.created_at)],
              ["Hypothesis", (r) => r.hypothesis_statement],
              ["Conclusion", (r) => badge(r.conclusion)],
              ["Evidence", (r) => r.evidence_type],
              ["Decided by", (r) => `${r.decided_by_type}:${r.decided_by_id}`],
              ["Summary", (r) => r.contract?.summary ?? "—"],
            ],
            res.items,
            { empty: "No findings recorded yet. Rejected findings are retained and shown here too." },
          ),
        ];
      },
      { wide: true },
    ),
    card(
      "AI research outputs",
      "GET /ai/outputs",
      async () => {
        const res = await api("/ai/outputs?limit=50");
        return [
          table(
            [
              ["Created", (r) => fmtUtc(r.created_at)],
              ["Task", (r) => humanize(r.task_type)],
              ["Model", (r) => `${r.provider}/${r.model}`],
              ["Prompt", (r) => `${r.prompt_id} v${r.prompt_version}`],
              ["Status", (r) => badge(r.status)],
              ["Reviewed by", (r) => r.reviewed_by ?? "—"],
            ],
            res.items,
            { empty: "No AI outputs recorded. AI output always starts as a draft until a human reviews it." },
          ),
        ];
      },
      { wide: true },
    ),
  ];
}

const TREND_CLASS = { bullish: "fill-s1", bearish: "fill-s2", neutral: "fill-s3" };
const VOL_CLASS = { low: "fill-o1", normal: "fill-o2", high: "fill-o3" };

function regimes() {
  return [
    card("Current regime", "GET /regimes/latest", async () => regimeCurrent(await api("/regimes/latest")), {
      wide: true,
    }),
    card(
      "Regime history",
      "GET /regimes/history",
      async (body) => {
        const res = await api("/regimes/history?limit=2000");
        if (!res.series) return empty("No regime observations exist yet (run `quantlab regime classify`).");
        const sr = res.series;
        return [
          h(
            "div",
            { class: "legend-row" },
            h("span", { class: "muted" }, "Trend:"),
            legend([...Object.entries(TREND_CLASS), ["unknown", "fill-na"]].map(([k, c]) => ({ cls: c, label: k }))),
            h("span", { class: "muted" }, "Volatility:"),
            legend([...Object.entries(VOL_CLASS), ["unknown", "fill-na"]].map(([k, c]) => ({ cls: c, label: k }))),
          ),
          regimeStrips({
            observations: res.observations,
            trendClass: (v) => TREND_CLASS[v] ?? "fill-na",
            volClass: (v) => VOL_CLASS[v] ?? "fill-na",
            label: "Regime history: trend and volatility state per bar",
            width: widthOf(body),
          }),
          provenance(
            `${sr.instrument_id} ${sr.timeframe}`,
            `model ${sr.model_id}@${sr.model_version}`,
            `${res.observations.length} bars${res.truncated ? " (most recent only)" : ""}`,
            res.range ? `${fmtUtc(res.range.start)} → ${fmtUtc(res.range.end)}` : null,
          ),
          h("h3", {}, "Regime statistics (bars per label)"),
          barChart({
            rows: res.label_stats.map((s) => ({
              label: humanize(s.regime_label),
              value: s.bars,
              detail: [
                `avg confidence ${s.avg_confidence === null ? "n/a" : fmtNum(s.avg_confidence, 2)}`,
                `${s.warmup_bars} warm-up bars`,
              ],
            })),
            label: "Bars per regime label",
            width: widthOf(body),
          }),
          tableView(
            [
              { label: "Label", value: (s) => s.regime_label },
              { label: "Bars", value: (s) => fmtNum(s.bars, 0) },
              {
                label: "Avg confidence",
                value: (s) => (s.avg_confidence === null ? "n/a" : fmtNum(s.avg_confidence, 3)),
              },
            ],
            res.label_stats,
          ),
          h("h3", {}, "Transitions"),
          table(
            [
              ["Time", (t) => fmtUtc(t.transition_time)],
              ["From", (t) => humanize(t.from_label)],
              ["To", (t) => humanize(t.to_label)],
              ["Previous dwell (bars)", (t) => fmtNum(t.previous_dwell_bars, 0)],
              ["Gap bars", (t) => fmtNum(t.gap_bars, 0)],
            ],
            [...res.transitions].reverse().slice(0, 50),
            { empty: "No transitions in this range." },
          ),
        ];
      },
      { wide: true },
    ),
  ];
}

function metricsCells(m) {
  if (!m) return "—";
  return `net ${fmtPct(m.net_return)} · maxDD ${fmtPct(m.max_drawdown)} · Sharpe ${fmtNum(m.sharpe)} · PF ${fmtNum(m.profit_factor)} · trades ${m.trade_count}`;
}

function strategyDetail(id) {
  return card(
    `Strategy ${id}: versions, backtests and validation`,
    `GET /strategies/${id}/versions`,
    async () => {
      const d = await api(`/strategies/${encodeURIComponent(id)}/versions`);
      return [
        h("h3", {}, "Versions and parameters"),
        table(
          [
            ["Version", (r) => r.payload?.version ?? r.record_key],
            ["Stage", (r) => (r.payload ? badge(r.payload.stage, "neutral") : badge("invalid"))],
            ["Parent", (r) => r.payload?.parent_version ?? "—"],
            ["Change reason", (r) => r.payload?.change_reason ?? "—"],
            ["Parameters", (r) => (r.payload?.parameters ?? []).map((p) => `${p.name}=${p.value}`).join(", ") || "—"],
            ["Recorded", (r) => fmtUtc(r.created_at)],
          ],
          d.versions,
        ),
        h("h3", {}, "Candidates (in-sample backtest metrics)"),
        table(
          [
            ["Candidate", (r) => code(r.record_key)],
            ["Version", (r) => r.payload?.strategy.strategy_version ?? "—"],
            ["Requested stage", (r) => humanize(r.payload?.requested_stage)],
            ["Backtest runs", (r) => (r.payload?.backtest_run_ids ?? []).join(", ")],
            ["Parameter trials", (r) => fmtNum(r.payload?.parameter_trials, 0)],
            ["In-sample", (r) => metricsCells(r.payload?.in_sample_metrics)],
          ],
          d.candidates,
          { empty: "No StrategyCandidate published for this strategy." },
        ),
        h("h3", {}, "Backtest runs"),
        d.backtest_runs === null
          ? empty("The backtest_runs table does not exist in this database (Engine 05 migration not applied).")
          : backtestTable(d.backtest_runs),
        d.rejections?.length
          ? [
              h("h3", {}, "Research rejections (retained)"),
              table(
                [
                  ["When", (r) => fmtUtc(r.created_at)],
                  ["Version", (r) => r.version],
                  ["Reason", (r) => r.reason],
                  ["Actor", (r) => r.actor],
                ],
                d.rejections,
              ),
            ]
          : null,
        h("h3", {}, "Validation reports"),
        table(
          [
            ["Version", (r) => r.payload?.strategy.strategy_version ?? "—"],
            ["Target stage", (r) => humanize(r.payload?.target_stage)],
            ["Decision", (r) => badge(r.payload?.decision ?? "invalid")],
            [
              "Gates",
              (r) =>
                `${(r.payload?.gates ?? []).filter((g) => g.passed).length}/${(r.payload?.gates ?? []).length} passed`,
            ],
            ["Out-of-sample", (r) => metricsCells(r.payload?.out_of_sample_metrics)],
          ],
          d.validation_reports,
          { empty: "No ValidationReport for this strategy." },
        ),
        h("h3", {}, "Approvals"),
        approvalsTable(d.approvals),
      ];
    },
    { wide: true },
  );
}

function approvalsTable(items) {
  return table(
    [
      ["Decided", (r) => fmtUtc(r.payload?.decided_at)],
      ["Strategy", (r) => strategyRef(r.payload?.strategy)],
      ["Stage", (r) => `${humanize(r.payload?.stage_from)} → ${humanize(r.payload?.stage_to)}`],
      ["Decision", (r) => badge(r.payload?.decision ?? "invalid")],
      ["Approver", (r) => (r.payload ? `${r.payload.approver.type}:${r.payload.approver.id}` : "—")],
      ["Reason", (r) => r.payload?.reason ?? "—"],
    ],
    items,
    { empty: "No StrategyApproval records exist." },
  );
}

function backtestTable(rows) {
  return table(
    [
      ["Run", (r) => code(r.run_id)],
      ["Strategy", (r) => `${r.strategy_id}@${r.version}`],
      ["Engine / purpose", (r) => `${r.engine} / ${humanize(r.purpose)}`],
      ["Period", (r) => `${fmtDate(r.time_start)} → ${fmtDate(r.time_end)}`],
      ["Status", (r) => badge(r.status)],
      ["Metrics (after costs)", (r) => (r.metrics ? metricsCells(r.metrics) : (r.error ?? "—"))],
      [
        "Costs",
        (r) =>
          r.cost_assumptions
            ? `taker ${r.cost_assumptions.taker_fee_bps} bps, slip ${r.cost_assumptions.slippage_bps} bps${r.cost_assumptions.include_funding ? ", funding" : ""}`
            : "—",
      ],
      ["Seed", (r) => (r.random_seed === null ? "—" : String(r.random_seed))],
      ["Recorded", (r) => fmtUtc(r.created_at)],
    ],
    rows,
    { empty: "No backtest runs recorded." },
  );
}

function strategies() {
  const detail = h("div", { class: "layout" });
  return [
    card(
      "Strategy specifications",
      "GET /strategies",
      async () => {
        const res = await api("/strategies");
        if (res.items.length === 0) return empty("No StrategySpecification has been published (Engine 05).");
        return table(
          [
            [
              "Strategy",
              (r) =>
                h(
                  "button",
                  {
                    class: "link",
                    type: "button",
                    on: { click: () => clear(detail).appendChild(strategyDetail(r.strategy_id)) },
                  },
                  r.strategy_id,
                ),
            ],
            ["Name", (r) => r.latest.payload?.name ?? "—"],
            ["Family", (r) => humanize(r.latest.payload?.family)],
            ["Latest version", (r) => r.latest.payload?.version ?? "—"],
            ["Stage", (r) => badge(r.latest.payload?.stage ?? "invalid", "neutral")],
            ["Versions", (r) => fmtNum(r.version_count, 0)],
            ["Candidates", (r) => fmtNum(r.candidate_count, 0)],
            ["Validation reports", (r) => fmtNum(r.validation_report_count, 0)],
            [
              "Instrument",
              (r) => `${instrumentText(r.latest.payload?.instrument)} ${r.latest.payload?.timeframe ?? ""}`,
            ],
          ],
          res.items,
        );
      },
      { wide: true },
    ),
    detail,
    card(
      "Recent backtests (all strategies)",
      "GET /strategies/backtests",
      async () => backtestTable((await api("/strategies/backtests?limit=50")).items),
      { wide: true },
    ),
  ];
}

function validationRisk() {
  return [
    killSwitchCard({ span: 5 }),
    card(
      "Risk policy",
      "GET /risk/policy",
      async () => {
        const res = await api("/risk/policy");
        if (res.items.length === 0)
          return empty("No risk policy exists (create one with `quantlab risk policy-create`, human only).");
        return res.items.map((p) =>
          h(
            "div",
            {},
            h("h3", {}, `${p.policy_id} v${p.version}`),
            kv(
              Object.entries(p.limits)
                .filter(([k]) => k !== "instruments")
                .map(([k, v]) => [humanize(k), Array.isArray(v) ? v.join(", ") : String(v)]),
            ),
            provenance(
              `created by ${p.created_by_type}:${p.created_by_id} at ${fmtUtc(p.created_at)}`,
              `${p.version_count} version(s)`,
              `hash ${p.limits_hash.slice(0, 12)}…`,
            ),
          ),
        );
      },
      { span: 7 },
    ),
    card(
      "Validation reports (gates)",
      "GET /validation/reports",
      async () => {
        const res = await api("/validation/reports?limit=50");
        if (res.items.length === 0) return empty("No ValidationReport records exist (Engine 06 validation).");
        return res.items.map((r) => {
          const p = r.payload;
          if (!p) return validationNote([r]);
          return h(
            "details",
            { class: "table-view" },
            h("summary", {}, `${strategyRef(p.strategy)} → ${humanize(p.target_stage)}: `, badge(p.decision)),
            table(
              [
                ["Gate", (g) => g.gate],
                ["Result", (g) => badge(g.passed ? "pass" : "fail")],
                ["Metric", (g) => g.metric ?? "—"],
                ["Value", (g) => fmtNum(g.value, 4)],
                ["Threshold", (g) => (g.threshold === null ? "—" : `${g.comparator ?? ""} ${fmtNum(g.threshold, 4)}`)],
                ["Details", (g) => g.details ?? ""],
              ],
              [...p.gates, ...p.leakage_checks],
            ),
            h(
              "p",
              { class: "small" },
              `In-sample: ${metricsCells(p.in_sample_metrics)}. Out-of-sample: ${metricsCells(p.out_of_sample_metrics)}.`,
            ),
            provenance(
              `report ${p.report_id}`,
              `code ${p.validated_code_commit ?? "unknown"}`,
              `published ${fmtUtc(r.created_at)}`,
            ),
          );
        });
      },
      { wide: true },
    ),
    card(
      "Approval history",
      "GET /validation/approvals",
      async () => approvalsTable((await api("/validation/approvals?limit=100")).items),
      { wide: true },
    ),
    card(
      "Trading permissions",
      "GET /validation/permissions",
      async () => {
        const res = await api("/validation/permissions?limit=100");
        return table(
          [
            ["Strategy", (r) => strategyRef(r.payload?.strategy)],
            ["Mode", (r) => r.payload?.mode ?? "—"],
            ["Granted", (r) => fmtUtc(r.payload?.granted_at)],
            ["Expires", (r) => fmtUtc(r.payload?.expires_at)],
            ["Policy", (r) => (r.payload ? `${r.payload.risk_policy_id} v${r.payload.risk_policy_version}` : "—")],
            ["Revoked", (r) => (r.payload?.revoked ? badge("revoked", "critical") : "no")],
          ],
          res.items,
          { empty: "No TradingPermission records exist." },
        );
      },
      { wide: true },
    ),
    card(
      "Recent risk assessments",
      "GET /risk/assessments",
      async () => {
        const res = await api("/risk/assessments?limit=50");
        return table(
          [
            ["Evaluated", (r) => fmtUtc(r.evaluated_at)],
            ["Subject", (r) => `${r.subject_type} ${r.subject_id}`],
            ["Decision", (r) => badge(r.decision)],
            ["Failed checks", (r) => r.failed_checks.join(", ") || "none"],
            ["Policy", (r) => `${r.policy_id} v${r.policy_version}`],
          ],
          res.items,
          { empty: "No pre-trade risk assessments recorded." },
        );
      },
      { wide: true },
    ),
  ];
}

function execution() {
  return [
    executionSummary(),
    card(
      "Paper positions",
      "GET /execution/positions",
      async () => {
        const res = await api("/execution/positions");
        return table(
          [
            ["Mode", (r) => r.payload?.mode],
            ["Instrument", (r) => instrumentText(r.payload?.instrument)],
            ["Strategy", (r) => strategyRef(r.payload?.strategy)],
            ["Quantity", (r) => fmtDecimal(r.payload?.quantity)],
            ["Entry / mark", (r) => `${fmtDecimal(r.payload?.avg_entry_price)} / ${fmtDecimal(r.payload?.mark_price)}`],
            ["Unrealized PnL", (r) => signed(r.payload?.unrealized_pnl_quote)],
            ["Realized PnL", (r) => signed(r.payload?.realized_pnl_quote)],
            ["Reconciled", (r) => (r.payload?.reconciled ? badge("ok") : badge("unreconciled", "serious"))],
            ["As of", (r) => fmtUtc(r.payload?.as_of)],
          ],
          res.items,
          { empty: "No PositionSnapshot records exist (Engine 07 paper trading has not run)." },
        );
      },
      { wide: true },
    ),
    card(
      "Orders and fills",
      "GET /execution/orders",
      async () => {
        const res = await api("/execution/orders?limit=100");
        return table(
          [
            ["Updated", (r) => fmtUtc(r.payload?.updated_at)],
            ["Mode", (r) => r.payload?.mode],
            ["Instrument", (r) => instrumentText(r.payload?.instrument)],
            ["Side / type", (r) => [sideText(r.payload?.side), ` ${r.payload?.order_type ?? ""}`]],
            ["Qty (filled)", (r) => `${fmtDecimal(r.payload?.quantity)} (${fmtDecimal(r.payload?.filled_quantity)})`],
            ["Avg fill", (r) => fmtDecimal(r.payload?.avg_fill_price)],
            ["Fills", (r) => String(r.payload?.fills.length ?? 0)],
            ["Status", (r) => badge(r.payload?.status ?? "invalid")],
            ["Client order id", (r) => code(r.payload?.client_order_id ?? r.record_key)],
          ],
          res.items,
          { empty: "No OrderRecord exists." },
        );
      },
      { wide: true },
    ),
    card(
      "Trade journal",
      "GET /execution/outcomes",
      async (body) => {
        const res = await api("/execution/outcomes?limit=500");
        const trades = payloads(res).sort((a, b) => Date.parse(a.exit_time) - Date.parse(b.exit_time));
        const nodes = [];
        if (trades.length >= 2) {
          let cum = 0;
          nodes.push(
            h("h3", {}, "Cumulative net PnL (quote, after fees, slippage, funding)"),
            lineChart({
              points: trades.map((t) => {
                cum += t.net_pnl_quote;
                return { t: Date.parse(t.exit_time), v: cum };
              }),
              label: "Cumulative net PnL",
              height: 180,
              width: widthOf(body),
            }),
          );
        }
        nodes.push(
          table(
            [
              ["Exit", (t) => fmtUtc(t.exit_time)],
              ["Strategy", (t) => strategyRef(t.strategy)],
              ["Mode", (t) => t.mode],
              ["Direction", (t) => sideText(t.direction)],
              ["Entry → exit", (t) => `${fmtDecimal(t.entry_price)} → ${fmtDecimal(t.exit_price)}`],
              ["Net PnL", (t) => signed(t.net_pnl_quote)],
              [
                "Costs (fee/slip/fund)",
                (t) => `${fmtNum(t.fees_quote)} / ${fmtNum(t.slippage_quote)} / ${fmtNum(t.funding_quote)}`,
              ],
              ["Exit reason", (t) => humanize(t.exit_reason)],
              ["Regime at entry", (t) => humanize(t.regime_label_at_entry ?? "unknown")],
            ],
            [...trades].reverse(),
            { empty: "No TradeOutcome records exist." },
          ),
        );
        return nodes;
      },
      { wide: true },
    ),
    card(
      "Strategy health",
      "GET /execution/health",
      async () => {
        const res = await api("/execution/health?limit=50");
        return table(
          [
            ["Strategy", (r) => strategyRef(r.payload?.strategy)],
            ["Mode", (r) => r.payload?.mode],
            [
              "Period",
              (r) => (r.payload ? `${fmtDate(r.payload.period.start)} → ${fmtDate(r.payload.period.end)}` : "—"),
            ],
            ["Status", (r) => badge(r.payload?.status ?? "invalid")],
            ["Action", (r) => humanize(r.payload?.recommended_action)],
            ["Observed", (r) => metricsCells(r.payload?.observed_metrics)],
            ["Deviations", (r) => String(r.payload?.deviations.length ?? 0)],
          ],
          res.items,
          { empty: "No StrategyHealthReport exists." },
        );
      },
      { wide: true },
    ),
    killSwitchCard({ span: 4 }),
    card(
      "Execution quality",
      "GET /execution/quality",
      async () => {
        const res = await api("/execution/quality?limit=50");
        return table(
          [
            ["Strategy", (r) => strategyRef(r.payload?.strategy)],
            ["Mode", (r) => r.payload?.mode],
            ["Orders", (r) => fmtNum(r.payload?.order_count, 0)],
            ["Fill rate", (r) => fmtPct(r.payload?.fill_rate)],
            [
              "Slippage bps (exp.)",
              (r) => `${fmtNum(r.payload?.avg_slippage_bps)} (${fmtNum(r.payload?.expected_slippage_bps)})`,
            ],
            ["Rejections", (r) => fmtNum(r.payload?.rejections, 0)],
          ],
          res.items,
          { empty: "No ExecutionQualityReport exists." },
        );
      },
      { span: 4 },
    ),
    card(
      "Research feedback tasks",
      "GET /execution/feedback",
      async () => {
        const res = await api("/execution/feedback?limit=50");
        return table(
          [
            ["Task", (r) => r.payload?.title],
            ["Target", (r) => r.payload?.target_engine],
            ["Priority", (r) => r.payload?.priority],
            ["Status", (r) => badge(r.payload?.status ?? "invalid", "neutral")],
          ],
          res.items,
          { empty: "No ResearchFeedbackTask exists." },
        );
      },
      { span: 4 },
    ),
  ];
}

// ------------------------------------------------------------------ routing
// key: [page title, renderer, short workspace label for the top bar]
const SECTIONS = {
  overview: ["Overview", overview, "overview"],
  market: ["Market Intelligence", market, "market"],
  news: ["News Intelligence", news, "news"],
  research: ["Research Lab", research, "research"],
  regimes: ["Market Regimes", regimes, "regimes"],
  strategies: ["Strategy Lab", strategies, "strategies"],
  risk: ["Validation & Risk", validationRisk, "risk"],
  execution: ["Execution", execution, "execution"],
};

const sectionKey = () => {
  const key = location.hash.replace(/^#\/?/, "") || "overview";
  return SECTIONS[key] ? key : "overview";
};

/** Slide the active-workspace indicator under the current nav item. */
function moveIndicator(instant = false) {
  const nav = document.getElementById("nav");
  const ind = nav.querySelector(".nav-indicator");
  const active = nav.querySelector('a[aria-current="page"]');
  if (!ind || !active) return;
  if (instant) ind.classList.add("instant");
  ind.style.transform = `translateX(${active.offsetLeft}px)`;
  ind.style.width = `${active.offsetWidth}px`;
  if (instant) {
    void ind.getBoundingClientRect();
    ind.classList.remove("instant");
  }
  ind.classList.add("ready");
  const { scrollLeft, clientWidth } = nav;
  if (active.offsetLeft < scrollLeft || active.offsetLeft + active.offsetWidth > scrollLeft + clientWidth)
    active.scrollIntoView({ block: "nearest", inline: "center", behavior: reducedMotion() ? "auto" : "smooth" });
}

let routeToken = 0;
let updatedAt = 0;

function stampUpdated() {
  updatedAt = Date.now();
  document.getElementById("rendered-at").textContent = `rendered ${fmtUtc(new Date(updatedAt).toISOString())}`;
  tickUpdated();
}

function tickUpdated() {
  const el = document.getElementById("updated");
  if (!el || !updatedAt) return;
  const s = Math.round((Date.now() - updatedAt) / 1000);
  el.textContent =
    s < 5 ? "updated just now" : s < 60 ? `updated ${s}s ago` : `updated ${fmtAge(new Date(updatedAt).toISOString())}`;
}

/** Reload every card on the current page in place: old content stays until new data arrives. */
async function refresh() {
  const btn = document.getElementById("refresh");
  if (btn?.classList.contains("busy")) return;
  btn?.classList.add("busy");
  btn?.setAttribute("aria-busy", "true");
  apiCache.clear();
  reloaders = reloaders.filter((r) => r.el.isConnected);
  await Promise.allSettled([...reloaders.map((r) => r.run()), refreshKillBadge()]);
  stampUpdated();
  btn?.classList.remove("busy");
  btn?.removeAttribute("aria-busy");
}

async function route(first = false) {
  const token = ++routeToken;
  const key = sectionKey();
  const [title, render] = SECTIONS[key];
  for (const a of document.querySelectorAll("nav a")) {
    if (a.dataset.section === key) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  moveIndicator(first);
  document.title = `${title} · QuantLab`;
  const main = document.getElementById("main");
  if (!first) await leave(main);
  if (token !== routeToken) return; // a newer navigation superseded this one
  settle(main);
  clear(main);
  reloaders = [];
  apiCache.clear();
  const index = Object.keys(SECTIONS).indexOf(key) + 1;
  main.appendChild(
    h(
      "div",
      { class: "page-head" },
      h("h1", {}, h("span", { class: "crumb" }, `${index} · quantlab / `), title),
      h(
        "div",
        { class: "page-tools" },
        h(
          "span",
          { class: "page-hint" },
          h("kbd", {}, "1"),
          "–",
          h("kbd", {}, "8"),
          " sections · ",
          h("kbd", {}, "R"),
          " refresh",
        ),
        h("span", { id: "updated", class: "updated", "aria-live": "off" }),
        h(
          "button",
          { id: "refresh", type: "button", class: "ghost", "aria-keyshortcuts": "R", on: { click: () => refresh() } },
          h("span", { class: "refresh-icon", "aria-hidden": "true" }, "↻"),
          " Refresh",
        ),
      ),
    ),
  );
  const cards = render();
  for (const [i, c] of cards.entries()) setVar(c, "--i", Math.min(i, 10));
  main.appendChild(h("div", { class: "layout view" }, cards));
  if (!first) window.scrollTo({ top: 0, behavior: "auto" });
  stampUpdated();
}

function tickClock() {
  const el = document.getElementById("clock");
  if (!el) return;
  const t = new Date().toISOString();
  el.textContent = `${t.slice(0, 10)} ${t.slice(11, 19)} UTC`;
}

function onKey(e) {
  if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) return;
  const target = e.target;
  if (target instanceof HTMLElement && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName)))
    return;
  if (document.querySelector("dialog[open]")) return;
  const n = Number(e.key);
  const keys = Object.keys(SECTIONS);
  if (Number.isInteger(n) && n >= 1 && n <= keys.length) {
    e.preventDefault();
    location.hash = keys[n - 1];
  } else if (e.key === "r" || e.key === "R") {
    e.preventDefault();
    refresh();
  }
}

function init() {
  const nav = document.getElementById("nav");
  nav.appendChild(h("span", { class: "nav-indicator", "aria-hidden": "true" }));
  for (const [i, [key, [title, , short]]] of Object.entries(SECTIONS).entries())
    nav.appendChild(
      h(
        "a",
        { href: `#${key}`, "data-section": key, "aria-keyshortcuts": String(i + 1), title },
        h("span", { class: "ws-num", "aria-hidden": "true" }, String(i + 1)),
        short,
      ),
    );
  window.addEventListener("hashchange", () => route());
  window.addEventListener("resize", () => moveIndicator(true));
  document.addEventListener("keydown", onKey);
  route(true);
  // fonts can change nav widths after first layout
  document.fonts?.ready.then(() => moveIndicator(true));
  tickClock();
  setInterval(() => {
    tickClock();
    tickUpdated();
  }, 1000);
  refreshKillBadge();
  setInterval(refreshKillBadge, 30_000);
}

init();
