import { readFileSync } from "node:fs";
import { join } from "node:path";
import type { DepthUpdate, Level } from "../src/binance.js";
import type { WebSocketFactory, WebSocketLike } from "../src/connection.js";

const FIXTURES = join(import.meta.dirname, "fixtures");

/** Raw WebSocket text frames recorded from data-stream.binance.vision (see fixtures/README.md). */
export function fixtureFrames(): string[] {
  return readFileSync(join(FIXTURES, "spot_stream_messages.jsonl"), "utf8").split("\n").filter(Boolean);
}

export function fixtureSnapshotText(): string {
  return readFileSync(join(FIXTURES, "spot_depth_snapshot_limit100.json"), "utf8");
}

export function framesOf(stream: string): string[] {
  return fixtureFrames().filter((f) => (JSON.parse(f) as { stream: string }).stream === stream);
}

export function depthEvents(): DepthUpdate[] {
  return framesOf("btcusdt@depth@100ms").map((f) => (JSON.parse(f) as { data: DepthUpdate }).data);
}

/** SYNTHETIC futures-style depth events (pu-linked) - not market data, generated for sequencing tests. */
export function syntheticFuturesEvents(startU: number, n: number, step = 7): DepthUpdate[] {
  const out: DepthUpdate[] = [];
  let prevU = startU - 1;
  for (let i = 0; i < n; i++) {
    const U = prevU + 3; // futures ids are not contiguous between events
    const u = U + step;
    const level: Level = [`${100 + i}.10`, i % 3 === 0 ? "0.000" : `${i + 1}.000`];
    out.push({ E: 1_700_000_000_000 + i * 100, U, u, pu: prevU, b: [level], a: [[`${200 + i}.10`, "1.000"]] });
    prevU = u;
  }
  return out;
}

export class FakeWebSocket implements WebSocketLike {
  onopen: ((ev: unknown) => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  onclose: ((ev: { code: number; reason: string }) => void) | null = null;
  readonly sent: string[] = [];
  closed: { code: number; reason: string } | null = null;

  constructor(
    readonly url: string,
    /** Answer LIST_SUBSCRIPTIONS pings automatically (asynchronously), like a healthy server. */
    readonly autoPong = false,
  ) {}

  send(data: string): void {
    this.sent.push(data);
    if (this.autoPong) queueMicrotask(() => this.pong());
  }

  close(code = 1000, reason = ""): void {
    this.closed = { code, reason };
  }

  // --- test drivers ---
  open(): void {
    this.onopen?.({});
  }

  message(text: string): void {
    this.onmessage?.({ data: text });
  }

  serverClose(code = 1006, reason = ""): void {
    this.closed = { code, reason };
    this.onclose?.({ code, reason });
  }

  /** Answer the last LIST_SUBSCRIPTIONS ping like Binance does. */
  pong(): void {
    const last = this.sent.at(-1);
    if (!last) throw new Error("no ping sent");
    const { id } = JSON.parse(last) as { id: number };
    this.message(JSON.stringify({ result: [], id }));
  }
}

export function fakeSocketFactory(autoPong = false): { factory: WebSocketFactory; sockets: FakeWebSocket[] } {
  const sockets: FakeWebSocket[] = [];
  return {
    sockets,
    factory: (url) => {
      const ws = new FakeWebSocket(url, autoPong);
      sockets.push(ws);
      return ws;
    },
  };
}
