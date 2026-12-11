import { mkdtempSync, readdirSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { ContractValidator, type OrderBookSnapshot } from "@quantlab/contracts";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Collector, rawDataText } from "../src/collector.js";
import { type CollectorConfig, parseConfig } from "../src/config.js";
import type { FetchLike } from "../src/exchange.js";
import { fakeSocketFactory, fixtureFrames, fixtureSnapshotText } from "./helpers.js";

const validator = new ContractValidator();

function readLines(root: string, partition: string): unknown[] {
  const out: unknown[] = [];
  const walk = (d: string) => {
    for (const e of readdirSync(d, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
      const p = join(d, e.name);
      if (e.isDirectory()) walk(p);
      else if (e.name.endsWith(".jsonl")) {
        for (const l of readFileSync(p, "utf8").split("\n").filter(Boolean)) out.push(JSON.parse(l));
      } else throw new Error(`unexpected unfinished file ${p}`);
    }
  };
  walk(join(root, partition));
  return out;
}

function config(overrides: Partial<CollectorConfig> = {}): CollectorConfig {
  const dir = mkdtempSync(join(tmpdir(), "mc-collector-"));
  return {
    ...parseConfig([
      "--out-dir",
      join(dir, "raw"),
      "--book-dir",
      join(dir, "book"),
      "--health-file",
      join(dir, "health.json"),
      "--snapshot-limit",
      "100",
      "--depth-limit",
      "10",
    ]),
    ...overrides,
  };
}

function fakeFetch(calls: string[]): FetchLike {
  return async (url) => {
    calls.push(url);
    if (url.includes("/api/v3/depth")) return { ok: true, status: 200, text: async () => fixtureSnapshotText() };
    return { ok: false, status: 404, text: async () => "not found" };
  };
}

afterEach(() => vi.useRealTimers());

describe("Collector end-to-end with recorded frames and a fake WebSocket", () => {
  it("writes raw JSONL exactly as received, syncs the book, survives a disconnect and resyncs", async () => {
    const frames = fixtureFrames();
    const firstE = (JSON.parse(frames[0] as string) as { data: { E: number } }).data.E;
    vi.useFakeTimers({ now: firstE + 40 });
    const { factory, sockets } = fakeSocketFactory(true);
    const fetchCalls: string[] = [];
    const cfg = config();
    const c = new Collector(cfg, {
      wsFactory: factory,
      fetch: fakeFetch(fetchCalls),
      random: () => 0.5,
      disableExchangeStatus: true,
      log: () => {},
      validator,
    });
    await c.start();
    expect(sockets[0]?.url).toBe(
      "wss://data-stream.binance.vision/stream?streams=btcusdt@kline_1h/btcusdt@kline_4h/btcusdt@aggTrade/btcusdt@depth@100ms",
    );
    sockets[0]?.open();
    const replay = async (ws: (typeof sockets)[number] | undefined, list: string[]) => {
      for (const f of list) {
        const e = (JSON.parse(f) as { data: { E: number } }).data.E;
        const target = e + 40;
        if (target > Date.now()) await vi.advanceTimersByTimeAsync(target - Date.now());
        ws?.message(f);
      }
    };
    await replay(sockets[0], frames);
    sockets[0]?.message("not json {"); // malformed frame
    await vi.advanceTimersByTimeAsync(1_000);
    // The recording only kept the first ~3 s of depth/aggTrade frames but spans 60 s (waiting for a
    // closed 1m kline), so those streams are correctly reported as stale (delayed) by now.
    const h = c.health() as { status: string; stale_streams: string[]; connection: { state: string } };
    expect(h).toMatchObject({ status: "degraded", book: { state: "synced", gaps: 0 }, connection: { state: "open" } });
    expect(h.stale_streams).toEqual(expect.arrayContaining(["btcusdt@depth@100ms"]));

    // network drop -> book invalidated -> gap markers -> reconnect -> resync
    c.dropConnection("simulated network drop");
    await vi.advanceTimersByTimeAsync(1_000);
    expect(sockets).toHaveLength(2); // reconnected after 750 ms backoff
    expect(c.health().status).toBe("down");
    sockets[1]?.open();
    const depthFrames = frames.filter((f) => f.includes('"depthUpdate"'));
    await replay(sockets[1], depthFrames.slice(10));
    await vi.advanceTimersByTimeAsync(2_000);
    await c.stop("test done");

    expect(fetchCalls.filter((u) => u.includes("/api/v3/depth"))).toEqual([
      "https://data-api.binance.vision/api/v3/depth?symbol=BTCUSDT&limit=100",
      "https://data-api.binance.vision/api/v3/depth?symbol=BTCUSDT&limit=100",
    ]);

    // raw lines: exactly 4 keys, payload byte-identical to the received `data`
    const raw = cfg.outDir;
    const trades = readLines(raw, "btcusdt@aggTrade") as Array<Record<string, unknown>>;
    expect(trades).toHaveLength(12);
    const tradeFrames = frames.filter((f) => f.includes('"aggTrade"'));
    expect(Object.keys(trades[0] as object)).toEqual(["receive_time", "exchange_event_time", "stream", "payload"]);
    const fileText = readdirSync(join(raw, "btcusdt@aggTrade"), { recursive: true })
      .filter((p) => String(p).endsWith(".jsonl"))
      .map((p) => readFileSync(join(raw, "btcusdt@aggTrade", String(p)), "utf8"))
      .join("");
    for (const f of tradeFrames) expect(fileText).toContain(`"payload":${rawDataText(f, "btcusdt@aggTrade")}}`);
    const t0 = trades[0] as { receive_time: string; exchange_event_time: string; payload: { E: number } };
    expect(t0.exchange_event_time).toBe(new Date(t0.payload.E).toISOString());
    expect(Date.parse(t0.receive_time) - t0.payload.E).toBe(40);
    expect(readLines(raw, "btcusdt@depth@100ms")).toHaveLength(28 + 18);
    const klines = readLines(raw, "btcusdt@kline_1h") as Array<{ payload: { k: { x: boolean } } }>;
    expect(klines.every((k) => k.payload.k.x === false)).toBe(true);
    expect(readLines(raw, "_malformed")).toEqual([
      expect.objectContaining({ stream: "_malformed", payload: "not json {", exchange_event_time: null }),
    ]);
    expect(readLines(raw, "_rest_depth")).toHaveLength(2);
    const events = (readLines(raw, "_collector") as Array<{ payload: { type: string; resync?: boolean } }>).map(
      (l) => l.payload.type,
    );
    expect(events[0]).toBe("session_start");
    expect(events).toContain("ws_disconnected");
    expect(events).toContain("book_invalidated");
    expect(events.filter((t) => t === "book_synced")).toHaveLength(2);
    expect(events.at(-1)).toBe("session_stop");

    // order book snapshots: valid contracts with the expected status sequence
    const snaps = readLines(cfg.bookDir, "BTCUSDT") as OrderBookSnapshot[];
    for (const s of snaps) validator.validate("OrderBookSnapshot", s);
    const statuses = snaps.map((s) => s.sequence_status);
    expect(statuses[0]).toBe("in_sync");
    expect(statuses).toContain("gap_detected");
    const firstResynced = statuses.indexOf("resynced");
    expect(firstResynced).toBeGreaterThan(statuses.indexOf("gap_detected"));
    const inSync = snaps.find((s) => s.sequence_status === "in_sync") as OrderBookSnapshot;
    expect(inSync.bids).toHaveLength(10);
    expect(inSync.depth_limit).toBe(10);
    expect(inSync.sampling_interval_ms).toBe(1000);
    expect(snaps.find((s) => s.sequence_status === "gap_detected")?.bids).toEqual([]);

    const summary = c.summary() as { counters: Record<string, number>; book: Record<string, number> };
    expect(summary.counters).toMatchObject({ malformed: 1, closed_klines: 1 }); // the recorded closed 1m kline;
    expect(summary.book).toMatchObject({ initial_syncs: 1, resyncs: 1, invalidations: 1 });
    const health = JSON.parse(readFileSync(cfg.healthFile, "utf8")) as { status: string };
    expect(health.status).toBe("stopped");
  });

  it("serves /health with per-stream lag and status codes", async () => {
    const { factory, sockets } = fakeSocketFactory();
    const cfg = config({ streams: ["aggTrade"], healthPort: 0 });
    const c = new Collector(cfg, {
      wsFactory: factory,
      fetch: fakeFetch([]),
      disableExchangeStatus: true,
      log: () => {},
    });
    await c.start();
    const url = `http://127.0.0.1:${c.port}/health`;
    let res = await fetch(url);
    expect(res.status).toBe(503);
    sockets[0]?.open();
    const frame = fixtureFrames().find((f) => f.includes('"aggTrade"')) as string;
    sockets[0]?.message(frame);
    res = await fetch(url);
    expect(res.status).toBe(200);
    const body = (await res.json()) as {
      status: string;
      streams: Record<string, { messages: number; lag_ms: number }>;
      connection: { reconnects: number };
      book: { resyncs: number };
    };
    expect(body.status).toBe("ok");
    expect(body.streams["btcusdt@aggTrade"]?.messages).toBe(1);
    expect(body.connection.reconnects).toBe(0);
    expect(body.book.resyncs).toBe(0);
    expect((await fetch(`http://127.0.0.1:${c.port}/nope`)).status).toBe(404);
    await c.stop();
  });
});

describe("config", () => {
  it("parses flags and env with validation", () => {
    const cfg = parseConfig(["--symbol", "ethusdt", "--duration", "5", "--sample-ms", "500"], {
      QUANTLAB_COLLECTOR_MARKET: "usdm_perp",
      QUANTLAB_DATA_DIR: "/tmp/qd",
    });
    expect(cfg).toMatchObject({ symbol: "ETHUSDT", market: "usdm_perp", durationSec: 5, sampleMs: 500 });
    expect(cfg.outDir).toBe("/tmp/qd/live/raw");
    expect(() => parseConfig(["--streams", "bogus"], {})).toThrow();
    expect(() => parseConfig(["--sample-ms", "10"], {})).toThrow();
    expect(() => parseConfig(["--market", "margin"], {})).toThrow();
  });
});
