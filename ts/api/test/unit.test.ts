import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
// Dashboard modules are plain browser ES modules; they are unit-tested with a minimal fake DOM.
import { niceTicks } from "../public/js/charts.js";
import { extLink, fmtDecimal, fmtMetric, fmtNum, fmtUtc, h, safeHref } from "../public/js/dom.js";
import { ConfigError, loadConfig } from "../src/config.js";
import { decodeCursor, encodeCursor } from "../src/http.js";
import { REDACTED, redact } from "../src/log.js";
import { PUBLIC_DIR } from "../src/server.js";

// ---------------------------------------------------------------- minimal fake DOM
interface FakeNode {
  nodeType: number;
  data?: string;
  tag?: string;
  attrs: Record<string, string>;
  children: FakeNode[];
  textContent?: string;
  listeners: Record<string, unknown>;
}

function fakeDocument() {
  const el = (tag: string): FakeNode & Record<string, unknown> => {
    const node: FakeNode & Record<string, unknown> = {
      nodeType: 1,
      tag,
      attrs: {},
      children: [],
      listeners: {},
      setAttribute(k: string, v: string) {
        node.attrs[k] = v;
      },
      appendChild(c: FakeNode) {
        node.children.push(c);
        return c;
      },
      addEventListener(evt: string, fn: unknown) {
        node.listeners[evt] = fn;
      },
    };
    let innerHtmlUsed = false;
    Object.defineProperty(node, "innerHTML", {
      set() {
        innerHtmlUsed = true;
        throw new Error("innerHTML must never be used");
      },
      get: () => innerHtmlUsed,
    });
    return node;
  };
  return {
    createElement: el,
    createElementNS: (_ns: string, tag: string) => el(tag),
    createTextNode: (data: string): FakeNode => ({ nodeType: 3, data, attrs: {}, children: [], listeners: {} }),
  };
}

const g = globalThis as unknown as { document?: unknown };
afterEach(() => {
  delete g.document;
});

describe("dashboard escaping helpers (dom.js)", () => {
  it("inserts untrusted strings as text nodes, never as markup", () => {
    g.document = fakeDocument();
    const headline = `<img src=x onerror="alert(1)"><script>alert(2)</script>`;
    const node = h("div", { class: "event" }, headline, 42, null, [" & more"]) as unknown as FakeNode;
    expect(node.children.map((c) => [c.nodeType, c.data])).toEqual([
      [3, headline],
      [3, "42"],
      [3, " & more"],
    ]);
    expect(node.attrs).toEqual({ class: "event" });
  });

  it("refuses event-handler, html, style and src properties", () => {
    g.document = fakeDocument();
    for (const prop of ["onclick", "onerror", "innerHTML", "outerHTML", "style", "src"]) {
      expect(() => h("div", { [prop]: "alert(1)" })).toThrow(/unsafe/);
    }
  });

  it("only allows http(s) links (and #fragments)", () => {
    expect(safeHref("https://www.federalreserve.gov/x?a=1")).toBe("https://www.federalreserve.gov/x?a=1");
    expect(safeHref("http://example.org")).toBe("http://example.org/");
    expect(safeHref("#news")).toBe("#news");
    for (const bad of [
      "javascript:alert(1)",
      "JaVaScRiPt:alert(1)",
      "data:text/html,<b>x</b>",
      "vbscript:x",
      "/relative",
      "",
      null,
      5,
    ]) {
      expect(safeHref(bad)).toBeNull();
    }
    g.document = fakeDocument();
    const a = h("a", { href: "javascript:alert(1)" }, "x") as unknown as FakeNode;
    expect(a.attrs.href).toBeUndefined();
    const ext = extLink("https://example.org/a", "<b>label</b>") as unknown as FakeNode;
    expect(ext.attrs).toMatchObject({
      href: "https://example.org/a",
      rel: "noopener noreferrer nofollow",
      target: "_blank",
    });
    expect(ext.children[0]?.data).toBe("<b>label</b>");
    const unsafe = extLink("javascript:alert(1)", "click") as unknown as FakeNode;
    expect(unsafe.tag).toBe("span");
  });

  it("no dashboard file uses HTML-string sinks or eval", () => {
    const files: string[] = [];
    const walk = (dir: string) => {
      for (const e of readdirSync(dir, { withFileTypes: true })) {
        if (e.isDirectory()) walk(join(dir, e.name));
        else if (/\.(js|html)$/.test(e.name)) files.push(join(dir, e.name));
      }
    };
    walk(PUBLIC_DIR);
    expect(files.length).toBeGreaterThanOrEqual(4);
    for (const f of files) {
      const src = readFileSync(f, "utf8")
        .split("\n")
        .filter((l) => !l.trim().startsWith("//"))
        .join("\n");
      expect(src, f).not.toMatch(/\.innerHTML|\.outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function\(/);
      if (f.endsWith(".html")) expect(src, f).not.toMatch(/<script>|\son[a-z]+=/i); // no inline script/handlers (CSP)
    }
  });

  it("formats values without inventing them", () => {
    expect(fmtDecimal("46865.01")).toBe("46,865.01");
    expect(fmtDecimal("-1234567")).toBe("-1,234,567");
    expect(fmtDecimal(null)).toBe("—");
    expect(fmtNum(null)).toBe("—");
    expect(fmtNum(Number.NaN)).toBe("—");
    expect(fmtNum(1234.567, 2)).toBe("1,234.57");
    expect(fmtMetric(null, "ratio")).toBe("—");
    expect(fmtMetric(0.0123, "ratio")).toBe("1.230%");
    expect(fmtUtc("2026-12-11T10:00:00Z")).toBe("2026-12-11 10:00 UTC");
    expect(fmtUtc("2026-12-11T10:00:05.5Z")).toBe("2026-12-11 10:00:05 UTC");
    expect(fmtUtc(null)).toBe("—");
  });

  it("chart ticks are clean and cover the data", () => {
    const t = niceTicks(46_120, 47_980);
    expect(t[0]).toBeLessThanOrEqual(46_120);
    expect(t[t.length - 1]).toBeGreaterThanOrEqual(47_980);
    expect(t.every((v) => v % 500 === 0)).toBe(true);
    expect(niceTicks(Number.NaN, 1)).toEqual([]);
  });
});

describe("log redaction", () => {
  it("redacts secret keys, DB passwords and API keys", () => {
    const out = redact({
      databaseUrl: "postgresql://quantlab:hunter2@db:5432/quantlab",
      headers: { authorization: "Bearer abc", cookie: "s=1" },
      nested: [{ api_key: "x" }, "key sk-ant-abcdefghijklmnop end"],
      plain: "ok",
    }) as Record<string, unknown>;
    expect(JSON.stringify(out)).not.toMatch(/hunter2|abcdefghijklmnop|Bearer abc/);
    expect(out.databaseUrl).toBe(`${REDACTED}db:5432/quantlab`);
    expect((out.headers as Record<string, string>).authorization).toBe(REDACTED);
    expect(out.plain).toBe("ok");
  });
});

describe("config", () => {
  it("defaults to loopback and refuses remote binds unless explicitly allowed", () => {
    const c = loadConfig({ QUANTLAB_DATA_DIR: "/tmp/x" });
    expect(c).toMatchObject({ host: "127.0.0.1", port: 8710, dataDir: "/tmp/x" });
    expect(() => loadConfig({ QUANTLAB_API_HOST: "0.0.0.0" })).toThrow(ConfigError);
    expect(loadConfig({ QUANTLAB_API_HOST: "0.0.0.0", QUANTLAB_API_ALLOW_REMOTE: "true" }).host).toBe("0.0.0.0");
    expect(() => loadConfig({ QUANTLAB_API_PORT: "http" })).toThrow(ConfigError);
    expect(loadConfig({ QUANTLAB_API_PORT: "9000", QUANTLAB_DATABASE_URL: "postgresql://a@b/c" })).toMatchObject({
      port: 9000,
      databaseUrl: "postgresql://a@b/c",
    });
  });
});

describe("cursors", () => {
  it("round-trips and rejects tampering", () => {
    const c = { ts: "2026-01-01T00:00:00.123456Z", key: "rg_1" };
    expect(decodeCursor(encodeCursor(c))).toEqual(c);
    expect(() => decodeCursor(Buffer.from('["x","y"]').toString("base64url"))).toThrow(/cursor/);
    expect(() => decodeCursor("%%%")).toThrow(/cursor/);
  });
});

describe("database failure handling (fake DB, no PostgreSQL needed)", () => {
  const config = {
    databaseUrl: "postgresql://unused@localhost/unused",
    host: "127.0.0.1",
    port: 0,
    dataDir: "/nonexistent-quantlab-data-dir",
    logLevel: "silent",
    staleAfterHours: 48,
    statementTimeoutMs: 1000,
  };
  const failing = (code: string) => ({
    query: async () => {
      throw Object.assign(new Error(`synthetic ${code}`), { code });
    },
    close: async () => undefined,
  });

  it("maps unreachable DB to 503 and reports health as down with the kill switch failing closed", async () => {
    const { buildServer } = await import("../src/server.js");
    const app = await buildServer(config, { db: failing("ECONNREFUSED"), logger: false });
    try {
      const res = await app.inject({ method: "GET", url: "/contracts/MarketRegime" });
      expect(res.statusCode).toBe(503);
      expect(res.json().error.code).toBe("db_unavailable");
      const health = await app.inject({ method: "GET", url: "/health" });
      expect(health.statusCode).toBe(503);
      expect(health.json()).toMatchObject({ status: "down", kill_switch: { engaged: true, source: "db_error" } });
    } finally {
      await app.close();
    }
  });

  it("maps a missing engine table to 503 not_migrated", async () => {
    const { buildServer } = await import("../src/server.js");
    const app = await buildServer(config, { db: failing("42P01"), logger: false });
    try {
      const res = await app.inject({ method: "GET", url: "/strategies/backtests" });
      expect(res.statusCode).toBe(503);
      expect(res.json().error.code).toBe("not_migrated");
    } finally {
      await app.close();
    }
  });
});
