import { describe, expect, it } from "vitest";
import { FeedMonitor } from "../src/monitor.js";

describe("FeedMonitor (fake clock)", () => {
  it("detects stale feeds and recovery, tracks drift", () => {
    const t0 = Date.parse("2026-12-11T10:00:00Z");
    const m = new FeedMonitor({ "btcusdt@depth@100ms": 5_000, "btcusdt@aggTrade": 60_000 }, t0);
    m.record("btcusdt@depth@100ms", t0 - 20, t0 + 100); // drift 120 ms
    m.record("btcusdt@depth@100ms", t0 + 100, t0 + 130); // drift 30 ms
    m.record("btcusdt@aggTrade", t0 + 200, t0 + 190); // negative drift: local clock behind
    expect(m.evaluate(t0 + 5_000)).toEqual([]);
    const t = m.evaluate(t0 + 5_200);
    expect(t).toEqual([{ stream: "btcusdt@depth@100ms", stale: true, at_ms: t0 + 5_200, lag_ms: 5_070 }]);
    expect(m.staleStreams()).toEqual(["btcusdt@depth@100ms"]);
    m.record("btcusdt@depth@100ms", t0 + 5_300, t0 + 5_350);
    expect(m.evaluate(t0 + 5_400)).toEqual([
      { stream: "btcusdt@depth@100ms", stale: false, at_ms: t0 + 5_400, lag_ms: 50 },
    ]);
    const snap = m.snapshot(t0 + 5_400);
    expect(snap["btcusdt@depth@100ms"]).toMatchObject({
      messages: 3,
      stale_episodes: 1,
      drift_ms_min: 30,
      drift_ms_max: 120,
      drift_ms_last: 50,
      drift_ms_mean: 66.7,
    });
    expect(snap["btcusdt@aggTrade"]?.drift_ms_min).toBe(-10);
  });

  it("flags a stream that never delivered after its threshold", () => {
    const m = new FeedMonitor({ s: 1_000 }, 0);
    expect(m.evaluate(999)).toEqual([]);
    expect(m.evaluate(1_001)[0]).toMatchObject({ stream: "s", stale: true, lag_ms: null });
  });
});
