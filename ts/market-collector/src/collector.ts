/**
 * Live collector: WebSocket combined stream -> raw JSONL (+ receive timestamps), local order book
 * -> sampled `OrderBookSnapshot` JSONL, feed monitor -> heartbeat file and optional `/health`.
 *
 * Raw line format (one JSON object per line, exactly these keys):
 *   {"receive_time": ISO-8601 Z (ms), "exchange_event_time": ISO Z | null, "stream": "<name>",
 *    "payload": <the stream's `data` object, byte-for-byte as received>}
 * Special partitions: `_collector` (connection/book/stale/session events), `_malformed`
 * (unparseable frames; payload is the raw text), `_rest_depth` (REST snapshots used for sync).
 */
import { randomBytes } from "node:crypto";
import { mkdirSync, renameSync, writeFileSync } from "node:fs";
import { createServer, type Server } from "node:http";
import { dirname } from "node:path";
import { ContractValidator, type OrderBookSnapshot } from "@quantlab/contracts";
import {
  combinedStreamUrl,
  depthSnapshotUrl,
  eventTimeOf,
  isClosedKline,
  type MarketProfile,
  parseDepthUpdate,
  profileFor,
  splitSymbol,
  streamName,
} from "./binance.js";
import { type BookSample, BookSynchronizer } from "./booksync.js";
import type { CollectorConfig } from "./config.js";
import { type ConnectionEvent, StreamConnection, type WebSocketFactory } from "./connection.js";
import { type ExchangeStatus, type FetchLike, fetchDepthSnapshot, fetchExchangeStatus } from "./exchange.js";
import { FeedMonitor } from "./monitor.js";
import { PartitionedJsonlWriter } from "./writer.js";

export const PRODUCER = "engine01.market.live_collector";
export const PRODUCER_VERSION = "0.1.0";

export interface CollectorDeps {
  wsFactory?: WebSocketFactory;
  fetch?: FetchLike;
  now?: () => number;
  random?: () => number;
  validator?: ContractValidator;
  log?: (msg: string, fields?: Record<string, unknown>) => void;
  /** Skip the periodic REST exchange-status check (tests). */
  disableExchangeStatus?: boolean;
}

export function isoMs(ms: number): string {
  return new Date(ms).toISOString();
}

/** Extract the `data` value of a combined-stream frame as the exact received text, if possible. */
export function rawDataText(text: string, stream: string): string | null {
  const prefix = `{"stream":${JSON.stringify(stream)},"data":`;
  if (text.startsWith(prefix) && text.endsWith("}")) return text.slice(prefix.length, -1);
  return null;
}

export function rawLine(receiveMs: number, eventMs: number | null, stream: string, payloadJson: string): string {
  return `{"receive_time":${JSON.stringify(isoMs(receiveMs))},"exchange_event_time":${
    eventMs === null ? "null" : JSON.stringify(isoMs(eventMs))
  },"stream":${JSON.stringify(stream)},"payload":${payloadJson}}`;
}

export interface CollectorCounters {
  messages: number;
  malformed: number;
  closed_klines: number;
  book_snapshots_written: number;
  book_snapshots_invalid: number;
  gap_markers_written: number;
}

export class Collector {
  readonly profile: MarketProfile;
  readonly streams: string[];
  readonly depthStream: string | null;
  readonly url: string;
  readonly sessionId: string;
  private readonly now: () => number;
  private readonly fetchImpl: FetchLike;
  private readonly validator: ContractValidator;
  private readonly log: (msg: string, fields?: Record<string, unknown>) => void;
  private readonly raw: PartitionedJsonlWriter;
  private readonly books: PartitionedJsonlWriter;
  private readonly monitor: FeedMonitor;
  private readonly book: BookSynchronizer;
  private readonly conn: StreamConnection;
  private readonly instrument: OrderBookSnapshot["instrument"];
  private readonly startedAt: number;
  private sampler: ReturnType<typeof setInterval> | null = null;
  private ticker: ReturnType<typeof setInterval> | null = null;
  private server: Server | null = null;
  private lastHealthWrite = 0;
  private lastSampleKey = "";
  private lastSnapshotFetch: { url: string; at: number } | null = null;
  private exchange: ExchangeStatus | null = null;
  private lastExchangeCheck = 0;
  private stopped = false;
  private readonly counters: CollectorCounters = {
    messages: 0,
    malformed: 0,
    closed_klines: 0,
    book_snapshots_written: 0,
    book_snapshots_invalid: 0,
    gap_markers_written: 0,
  };

  constructor(
    readonly config: CollectorConfig,
    private readonly deps: CollectorDeps = {},
  ) {
    this.now = deps.now ?? Date.now;
    this.fetchImpl = deps.fetch ?? (globalThis.fetch as unknown as FetchLike);
    this.validator = deps.validator ?? new ContractValidator();
    this.log = deps.log ?? ((msg, fields) => console.error(JSON.stringify({ ts: isoMs(Date.now()), msg, ...fields })));
    this.startedAt = this.now();
    this.sessionId = `${new Date(this.startedAt).toISOString().replace(/[-:]/g, "").slice(0, 15)}Z-${randomBytes(3).toString("hex")}`;
    this.profile = profileFor(config.market, {
      ...(config.wsBaseUrl ? { wsBaseUrl: config.wsBaseUrl } : {}),
      ...(config.restBaseUrl ? { restBaseUrl: config.restBaseUrl } : {}),
    });
    const { base, quote } = splitSymbol(config.symbol);
    this.instrument = {
      symbol: config.symbol,
      base_asset: base,
      quote_asset: quote,
      venue: "binance",
      market_type: config.market,
    };
    this.streams = config.streams.map((k) => streamName(config.symbol, k, this.profile));
    this.depthStream = config.streams.includes("depth") ? streamName(config.symbol, "depth", this.profile) : null;
    this.url = combinedStreamUrl(this.profile, this.streams);
    const stale: Record<string, number> = {};
    for (const s of this.streams) {
      stale[s] = s.includes("@depth")
        ? config.staleMs.depth
        : s.endsWith("@aggTrade")
          ? config.staleMs.aggTrade
          : config.staleMs.kline;
    }
    this.monitor = new FeedMonitor(stale, this.startedAt);
    this.raw = new PartitionedJsonlWriter(config.outDir, this.sessionId);
    this.books = new PartitionedJsonlWriter(config.bookDir, this.sessionId);
    this.book = new BookSynchronizer({
      market: config.market,
      now: this.now,
      fetchSnapshot: async () => {
        const res = await fetchDepthSnapshot(
          this.fetchImpl,
          this.profile,
          config.symbol,
          config.snapshotLimit,
          this.now,
        );
        this.lastSnapshotFetch = { url: res.url, at: res.receivedAtMs };
        if (this.stopped) throw new Error("collector stopped");
        this.raw.write(
          "_rest_depth",
          rawLine(res.receivedAtMs, res.snapshot.E ?? null, `rest:${res.url}`, res.rawText.trim()),
          res.receivedAtMs,
        );
        return res.snapshot;
      },
      onEvent: (ev) => this.collectorEvent(`book_${ev.type}`, ev),
    });
    this.conn = new StreamConnection({
      url: this.url,
      ...(deps.wsFactory ? { factory: deps.wsFactory } : {}),
      now: this.now,
      ...(deps.random ? { random: deps.random } : {}),
      idleTimeoutMs: config.idleTimeoutMs,
      pingIntervalMs: config.pingIntervalMs,
      pongTimeoutMs: config.pongTimeoutMs,
      rotateAfterMs: config.rotateAfterMs,
      onMessage: (text, receiveMs) => this.onMessage(text, receiveMs),
      onEvent: (ev) => this.onConnectionEvent(ev),
    });
  }

  async start(): Promise<void> {
    this.collectorEvent("session_start", {
      at_ms: this.startedAt,
      session_id: this.sessionId,
      url: this.url,
      market: this.config.market,
      symbol: this.config.symbol,
      sample_ms: this.config.sampleMs,
      depth_limit: this.config.depthLimit,
      snapshot_limit: this.config.snapshotLimit,
      producer_version: PRODUCER_VERSION,
    });
    this.log("collector starting", { url: this.url, out_dir: this.config.outDir, session: this.sessionId });
    this.conn.start();
    if (this.depthStream) this.sampler = setInterval(() => this.sampleBook(), this.config.sampleMs);
    this.ticker = setInterval(() => this.tick(), 1_000);
    if (this.config.healthPort !== null) await this.startServer(this.config.healthPort);
    this.writeHealth();
  }

  async stop(reason = "stop requested"): Promise<void> {
    if (this.stopped) return;
    this.stopped = true;
    if (this.sampler) clearInterval(this.sampler);
    if (this.ticker) clearInterval(this.ticker);
    this.conn.stop();
    this.book.stop();
    this.collectorEvent("session_stop", { at_ms: this.now(), session_id: this.sessionId, reason });
    this.raw.close();
    this.books.close();
    this.writeHealth();
    if (this.server) await new Promise<void>((res) => this.server?.close(() => res()));
    this.log("collector stopped", { reason, ...this.summary() });
  }

  /** Test/ops hook: simulate a network drop of the current connection. */
  dropConnection(reason = "forced drop"): void {
    this.conn.dropPrimary(reason);
  }

  get port(): number | null {
    const addr = this.server?.address();
    return addr && typeof addr === "object" ? addr.port : null;
  }

  summary(): Record<string, unknown> {
    return {
      session_id: this.sessionId,
      counters: { ...this.counters },
      connection: this.conn.stats(),
      book: this.book.stats(),
      writer: { raw: this.raw.stats(), book: this.books.stats() },
    };
  }

  health(): Record<string, unknown> {
    const now = this.now();
    const conn = this.conn.stats();
    const stale = this.monitor.staleStreams();
    const book = this.book.stats();
    const status = this.stopped
      ? "stopped"
      : conn.state !== "open"
        ? "down"
        : stale.length > 0 || (this.depthStream !== null && book.state !== "synced")
          ? "degraded"
          : "ok";
    return {
      status,
      generated_at: isoMs(now),
      started_at: isoMs(this.startedAt),
      uptime_s: Math.round((now - this.startedAt) / 1000),
      session_id: this.sessionId,
      producer: PRODUCER,
      producer_version: PRODUCER_VERSION,
      market: this.config.market,
      symbol: this.config.symbol,
      url: this.url,
      stale_streams: stale,
      streams: this.monitor.snapshot(now),
      connection: conn,
      book: { ...book, depth_limit: this.config.depthLimit, sampling_interval_ms: this.config.sampleMs },
      counters: { ...this.counters },
      writer: { raw: this.raw.stats(), book: this.books.stats() },
      exchange: this.exchange,
    };
  }

  private onMessage(text: string, receiveMs: number): void {
    this.counters.messages += 1;
    let msg: unknown;
    try {
      msg = JSON.parse(text);
    } catch {
      msg = null;
    }
    const obj = msg as { stream?: unknown; data?: unknown } | null;
    if (!obj || typeof obj !== "object" || typeof obj.stream !== "string" || typeof obj.data !== "object") {
      this.counters.malformed += 1;
      this.raw.write("_malformed", rawLine(receiveMs, null, "_malformed", JSON.stringify(text)), receiveMs);
      return;
    }
    const stream = obj.stream;
    const eventMs = eventTimeOf(obj.data);
    const payload = rawDataText(text, stream) ?? JSON.stringify(obj.data);
    const partition = /^[A-Za-z0-9_@.\-=]+$/.test(stream) ? stream : "_unknown";
    this.raw.write(partition, rawLine(receiveMs, eventMs, stream, payload), receiveMs);
    this.monitor.record(stream, eventMs, receiveMs);
    if (stream === this.depthStream) {
      const ev = parseDepthUpdate(obj.data, this.config.market);
      if (ev) this.book.onDepth(ev, receiveMs);
      else this.counters.malformed += 1;
    } else if (stream.includes("@kline_") && isClosedKline(obj.data)) {
      this.counters.closed_klines += 1;
    }
  }

  private onConnectionEvent(ev: ConnectionEvent): void {
    this.collectorEvent(`ws_${ev.type}`, ev);
    if (ev.type === "disconnected") this.book.invalidate(`websocket disconnected: ${String(ev.reason)}`);
    if (ev.type !== "connecting") this.log(`ws ${ev.type}`, ev);
  }

  private collectorEvent(type: string, fields: { at_ms: number; [k: string]: unknown }): void {
    if (this.stopped && type !== "session_stop") return;
    const { at_ms, type: _sourceType, ...rest } = fields;
    const payload = JSON.stringify({ type, at: isoMs(at_ms), session_id: this.sessionId, ...rest });
    this.raw.write("_collector", rawLine(this.now(), null, "_collector", payload), this.now());
    if (type.startsWith("book_")) this.log(type, rest);
  }

  private sampleBook(): void {
    const s = this.book.sample(this.config.depthLimit);
    if (!s) return;
    const key = `${s.status}:${s.lastUpdateId}`;
    if (s.status === "in_sync" && key === this.lastSampleKey) return; // unchanged book
    this.lastSampleKey = key;
    const payload = this.snapshotPayload(s);
    try {
      this.validator.validate("OrderBookSnapshot", payload);
    } catch (err) {
      this.counters.book_snapshots_invalid += 1;
      this.log("invalid OrderBookSnapshot dropped", { error: String(err) });
      return;
    }
    this.books.write(this.config.symbol, JSON.stringify(payload), this.now());
    if (s.status === "gap_detected") this.counters.gap_markers_written += 1;
    else this.counters.book_snapshots_written += 1;
  }

  snapshotPayload(s: BookSample): OrderBookSnapshot {
    const now = this.now();
    const id = [
      "obs",
      "binance",
      this.config.market,
      this.config.symbol,
      String(s.lastUpdateId),
      s.status === "gap_detected" ? `gap${now}` : s.status,
    ].join(".");
    const sources: OrderBookSnapshot["provenance"]["sources"] = [{ kind: "url", ref: this.url }];
    if (this.lastSnapshotFetch) {
      sources.push({
        kind: "api_endpoint",
        ref: this.lastSnapshotFetch.url,
        retrieved_at: isoMs(this.lastSnapshotFetch.at),
      });
    } else {
      sources.push({
        kind: "api_endpoint",
        ref: depthSnapshotUrl(this.profile, this.config.symbol, this.config.snapshotLimit),
      });
    }
    return {
      schema_version: "1.0.0",
      snapshot_id: id,
      instrument: this.instrument,
      exchange_time: s.exchangeTimeMs === null ? null : isoMs(s.exchangeTimeMs),
      receive_time: isoMs(s.receiveTimeMs),
      last_update_id: s.lastUpdateId,
      depth_limit: this.config.depthLimit,
      bids: s.bids,
      asks: s.asks,
      sequence_status: s.status,
      sampling_interval_ms: this.config.sampleMs,
      provenance: {
        producer: PRODUCER,
        producer_version: PRODUCER_VERSION,
        code_commit: process.env.QUANTLAB_CODE_COMMIT ?? null,
        created_at: isoMs(now),
        sources,
        notes: s.status === "gap_detected" ? "sequence gap/disconnect: local book invalid, levels omitted" : null,
      },
    };
  }

  private tick(): void {
    const now = this.now();
    this.raw.rotateIdle(now);
    this.books.rotateIdle(now);
    for (const t of this.monitor.evaluate(now)) {
      this.collectorEvent(t.stale ? "stale_start" : "stale_end", {
        at_ms: t.at_ms,
        stream: t.stream,
        lag_ms: t.lag_ms,
      });
      this.log(t.stale ? "stream stale" : "stream recovered", { stream: t.stream, lag_ms: t.lag_ms });
    }
    if (now - this.lastHealthWrite >= this.config.healthIntervalMs) this.writeHealth();
    if (!this.deps.disableExchangeStatus && now - this.lastExchangeCheck >= this.config.exchangeStatusIntervalMs) {
      this.lastExchangeCheck = now;
      void fetchExchangeStatus(this.fetchImpl, this.profile, this.config.symbol, this.now).then((st) => {
        this.exchange = st;
        if (!this.stopped) this.collectorEvent("exchange_status", { ...st, at_ms: st.checked_at_ms });
      });
    }
  }

  private writeHealth(): void {
    this.lastHealthWrite = this.now();
    const file = this.config.healthFile;
    mkdirSync(dirname(file), { recursive: true });
    const tmp = `${file}.tmp-${process.pid}`;
    writeFileSync(tmp, `${JSON.stringify(this.health(), null, 2)}\n`);
    renameSync(tmp, file);
  }

  private startServer(port: number): Promise<void> {
    this.server = createServer((req, res) => {
      if (req.method === "GET" && (req.url === "/health" || req.url === "/health/")) {
        const h = this.health();
        res.writeHead(h.status === "ok" ? 200 : 503, { "content-type": "application/json" });
        res.end(JSON.stringify(h));
        return;
      }
      res.writeHead(404, { "content-type": "application/json" });
      res.end('{"error":"not found"}');
    });
    return new Promise((resolve, reject) => {
      this.server?.once("error", reject);
      this.server?.listen(port, this.config.healthHost, () => resolve());
    });
  }
}
