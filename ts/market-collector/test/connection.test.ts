import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { backoffDelay, type ConnectionEvent, StreamConnection } from "../src/connection.js";
import { fakeSocketFactory, framesOf } from "./helpers.js";

const frame = framesOf("btcusdt@aggTrade")[0] as string;

function setup(overrides: Partial<ConstructorParameters<typeof StreamConnection>[0]> = {}) {
  const { factory, sockets } = fakeSocketFactory();
  const events: ConnectionEvent[] = [];
  const messages: Array<{ text: string; connId: number }> = [];
  const conn = new StreamConnection({
    url: "wss://example.invalid/stream?streams=a",
    factory,
    random: () => 0.5,
    backoff: { baseMs: 1000, maxMs: 8000, stableMs: 60_000 },
    idleTimeoutMs: 30_000,
    pingIntervalMs: 20_000,
    pongTimeoutMs: 5_000,
    connectTimeoutMs: 10_000,
    onMessage: (text, _r, connId) => messages.push({ text, connId }),
    onEvent: (e) => events.push(e),
    ...overrides,
  });
  return { conn, sockets, events, messages, types: () => events.map((e) => e.type) };
}

beforeEach(() => vi.useFakeTimers({ now: new Date("2026-12-11T10:00:00Z") }));
afterEach(() => vi.useRealTimers());

describe("backoff", () => {
  it("grows exponentially, is capped and jittered within [cap/2, cap]", () => {
    const o = { baseMs: 1000, maxMs: 8000, stableMs: 0 };
    expect([0, 1, 2, 3, 4, 5].map((a) => backoffDelay(a, o, () => 1))).toEqual([1000, 2000, 4000, 8000, 8000, 8000]);
    expect(backoffDelay(2, o, () => 0)).toBe(2000);
    for (let i = 0; i < 100; i++) {
      const d = backoffDelay(3, o);
      expect(d).toBeGreaterThanOrEqual(4000);
      expect(d).toBeLessThanOrEqual(8000);
    }
  });
});

describe("StreamConnection", () => {
  it("forwards frames and reconnects with growing backoff after disconnects", async () => {
    const { conn, sockets, messages, events, types } = setup();
    conn.start();
    expect(sockets).toHaveLength(1);
    sockets[0]?.open();
    sockets[0]?.message(frame);
    expect(messages).toHaveLength(1);
    sockets[0]?.serverClose(1006, "network down");
    expect(types()).toContain("disconnected");
    const delays = events.filter((e) => e.type === "reconnect_scheduled").map((e) => e.delay_ms);
    expect(delays).toEqual([750]); // attempt 0: cap 1000, jitter 0.5
    await vi.advanceTimersByTimeAsync(749);
    expect(sockets).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(sockets).toHaveLength(2);
    // second failure before open -> longer delay
    sockets[1]?.serverClose(1006, "refused");
    await vi.advanceTimersByTimeAsync(1500);
    expect(sockets).toHaveLength(3);
    sockets[2]?.open();
    expect(conn.stats()).toMatchObject({ connects: 2, disconnects: 2, reconnects: 2, state: "open" });
    expect(events.filter((e) => e.type === "reconnect_scheduled").map((e) => e.delay_ms)).toEqual([750, 1500]);
    conn.stop();
  });

  it("resets the backoff after a stable connection", async () => {
    const { conn, sockets, events } = setup({ idleTimeoutMs: 10 * 60_000, pingIntervalMs: 10 * 60_000 });
    conn.start();
    sockets[0]?.serverClose(1006);
    await vi.advanceTimersByTimeAsync(750);
    sockets[1]?.open();
    await vi.advanceTimersByTimeAsync(61_000);
    sockets[1]?.serverClose(1006);
    const delays = events.filter((e) => e.type === "reconnect_scheduled").map((e) => e.delay_ms);
    expect(delays).toEqual([750, 750]);
    conn.stop();
  });

  it("detects idle connections and reconnects", async () => {
    const { conn, sockets, types } = setup({ pingIntervalMs: 120_000 });
    conn.start();
    sockets[0]?.open();
    sockets[0]?.message(frame);
    await vi.advanceTimersByTimeAsync(31_000);
    expect(types()).toContain("idle_timeout");
    expect(sockets[0]?.closed?.code).toBe(4000);
    await vi.advanceTimersByTimeAsync(1_000);
    expect(sockets).toHaveLength(2);
    conn.stop();
  });

  it("sends application pings and drops the connection when no pong arrives", async () => {
    const { conn, sockets, types } = setup({ idleTimeoutMs: 120_000 });
    conn.start();
    const ws = sockets[0];
    ws?.open();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(JSON.parse(ws?.sent[0] as string)).toMatchObject({ method: "LIST_SUBSCRIPTIONS" });
    ws?.pong();
    expect(conn.stats().last_ping_rtt_ms).not.toBeNull();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(ws?.sent).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(6_000); // no pong this time
    expect(types()).toContain("pong_timeout");
    expect(conn.stats().disconnects).toBe(1);
    conn.stop();
  });

  it("times out connections that never open", async () => {
    const { conn, sockets, types } = setup();
    conn.start();
    await vi.advanceTimersByTimeAsync(11_000);
    expect(types()).toContain("connect_timeout");
    await vi.advanceTimersByTimeAsync(1_000);
    expect(sockets.length).toBeGreaterThanOrEqual(2);
    conn.stop();
  });

  it("rotates connections make-before-break before Binance's 24h limit", async () => {
    const { conn, sockets, messages, types } = setup({
      rotateAfterMs: 60_000,
      idleTimeoutMs: 10 * 60_000,
      pingIntervalMs: 10 * 60_000,
    });
    conn.start();
    sockets[0]?.open();
    await vi.advanceTimersByTimeAsync(61_000);
    expect(types()).toContain("rotation_started");
    expect(sockets).toHaveLength(2);
    sockets[1]?.open();
    sockets[0]?.message(frame); // old connection still delivering until the new one has data
    expect(sockets[0]?.closed).toBeNull();
    sockets[1]?.message(frame);
    expect(sockets[0]?.closed).toEqual({ code: 1000, reason: "rotated" });
    expect(types()).toContain("rotation_completed");
    expect(types()).not.toContain("disconnected");
    expect(messages.map((m) => m.connId)).toEqual([1, 2]);
    expect(conn.stats()).toMatchObject({ rotations: 1, disconnects: 0, current_conn_id: 2 });
    conn.stop();
  });

  it("stops cleanly and does not reconnect", async () => {
    const { conn, sockets } = setup();
    conn.start();
    sockets[0]?.open();
    conn.stop();
    expect(sockets[0]?.closed?.code).toBe(1000);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(sockets).toHaveLength(1);
    expect(conn.stats().state).toBe("stopped");
  });
});
