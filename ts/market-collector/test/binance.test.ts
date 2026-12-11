import { describe, expect, it } from "vitest";
import {
  combinedStreamUrl,
  eventTimeOf,
  isClosedKline,
  parseDepthSnapshot,
  parseDepthUpdate,
  profileFor,
  SPOT_PROFILE,
  splitSymbol,
  streamName,
  USDM_PROFILE,
} from "../src/binance.js";
import { fixtureFrames, fixtureSnapshotText, framesOf, syntheticFuturesEvents } from "./helpers.js";

describe("stream naming and URLs", () => {
  it("builds the spot combined stream URL", () => {
    const streams = (["kline_1h", "kline_4h", "aggTrade", "depth"] as const).map((k) =>
      streamName("BTCUSDT", k, SPOT_PROFILE),
    );
    expect(streams).toEqual(["btcusdt@kline_1h", "btcusdt@kline_4h", "btcusdt@aggTrade", "btcusdt@depth@100ms"]);
    expect(combinedStreamUrl(SPOT_PROFILE, streams)).toBe(
      "wss://data-stream.binance.vision/stream?streams=btcusdt@kline_1h/btcusdt@kline_4h/btcusdt@aggTrade/btcusdt@depth@100ms",
    );
  });

  it("supports configurable futures base URLs", () => {
    expect(USDM_PROFILE.wsBaseUrl).toBe("wss://fstream.binance.com");
    const p = profileFor("usdm_perp", { wsBaseUrl: "wss://example.invalid/", restBaseUrl: "https://rest.invalid" });
    expect(p.wsBaseUrl).toBe("wss://example.invalid");
    expect(p.depthPath).toBe("/fapi/v1/depth");
    expect(splitSymbol("BTCUSDT")).toEqual({ base: "BTC", quote: "USDT" });
    expect(() => splitSymbol("XYZ")).toThrow();
  });
});

describe("parsing recorded real messages", () => {
  it("parses every recorded depth update and the REST snapshot", () => {
    const depth = framesOf("btcusdt@depth@100ms");
    expect(depth.length).toBe(28);
    for (const f of depth) {
      const ev = parseDepthUpdate((JSON.parse(f) as { data: unknown }).data, "spot");
      expect(ev).not.toBeNull();
      expect(ev?.pu).toBeUndefined();
    }
    const snap = parseDepthSnapshot(JSON.parse(fixtureSnapshotText()));
    expect(snap?.lastUpdateId).toBe(105142811971);
    expect(snap?.bids.length).toBe(100);
  });

  it("flags closed klines only via k.x", () => {
    const klines = fixtureFrames()
      .map((f) => JSON.parse(f) as { stream: string; data: unknown })
      .filter((m) => m.stream.includes("@kline_"));
    const closed = klines.filter((m) => isClosedKline(m.data));
    expect(closed.map((m) => m.stream)).toEqual(["btcusdt@kline_1m"]);
    expect(klines.length).toBeGreaterThan(closed.length);
  });

  it("extracts exchange event time", () => {
    const trade = JSON.parse(framesOf("btcusdt@aggTrade")[0] as string) as { data: { E: number } };
    expect(eventTimeOf(trade.data)).toBe(trade.data.E);
    expect(eventTimeOf({})).toBeNull();
    expect(eventTimeOf(null)).toBeNull();
  });

  it("rejects malformed depth payloads", () => {
    const good = (JSON.parse(framesOf("btcusdt@depth@100ms")[0] as string) as { data: Record<string, unknown> }).data;
    expect(parseDepthUpdate({ ...good, U: "x" }, "spot")).toBeNull();
    expect(parseDepthUpdate({ ...good, U: (good.u as number) + 1 }, "spot")).toBeNull();
    expect(parseDepthUpdate({ ...good, b: [["1.0", 2]] }, "spot")).toBeNull();
    expect(parseDepthUpdate({ ...good, b: [["-1.0", "2"]] }, "spot")).toBeNull();
    expect(parseDepthUpdate("garbage", "spot")).toBeNull();
    // futures events require pu
    expect(parseDepthUpdate(good, "usdm_perp")).toBeNull();
    const synthetic = syntheticFuturesEvents(1000, 1)[0];
    expect(parseDepthUpdate({ e: "depthUpdate", ...synthetic }, "usdm_perp")?.pu).toBe(999);
  });
});
