import { describe, expect, it } from "vitest";
import { createPriceReader } from "../src/live/price.js";
import { parseUpdateStatus } from "../src/live/updates.js";

const SYNTHETIC_TICKER = { lastPrice: "100.5", priceChangePercent: "2.25", highPrice: "110", lowPrice: "90" };
const NOON = Date.parse("2026-01-01T12:00:00Z");

function createFeed() {
  const feed = { answer: SYNTHETIC_TICKER as unknown, isDown: false, calls: 0, time: NOON };
  const fetchJson = async () => {
    feed.calls += 1;

    if (feed.isDown) {
      throw new Error("feed is down");
    }

    return feed.answer;
  };

  return { feed, readPrice: createPriceReader(fetchJson, () => new Date(feed.time)) };
}

describe("live price reader", () => {
  it("reads the price and both changes", async () => {
    const { readPrice } = createFeed();

    expect(await readPrice()).toEqual({
      status: "live",
      error: null,
      price: {
        symbol: "BTCUSDT",
        price: "100.5",
        hour_change_pct: 2.25,
        day_change_pct: 2.25,
        day_high: "110",
        day_low: "90",
        fetched_at: "2026-01-01T12:00:00.000Z",
      },
    });
  });

  it("shares one feed read between callers for a few seconds", async () => {
    const { feed, readPrice } = createFeed();

    await Promise.all([readPrice(), readPrice()]);
    expect(feed.calls).toBe(2);

    feed.time += 5_000;
    await readPrice();
    expect(feed.calls).toBe(4);
  });

  it("keeps the last price but marks it stale when the feed goes down", async () => {
    const { feed, readPrice } = createFeed();
    await readPrice();

    feed.isDown = true;
    feed.time += 5_000;

    expect(await readPrice()).toMatchObject({ status: "stale", error: "feed is down", price: { price: "100.5" } });
  });

  it("never invents a price from a malformed answer", async () => {
    const { feed, readPrice } = createFeed();
    feed.answer = { ...SYNTHETIC_TICKER, lastPrice: "NaN" };

    expect(await readPrice()).toMatchObject({ status: "unavailable", price: null });
  });
});

describe("update status", () => {
  const statusText = JSON.stringify({ state: "waiting", pid: 42, finished_at: 1_767_268_800, next_run_at: null });

  it("reports a running updater", () => {
    expect(parseUpdateStatus(statusText, () => true)).toEqual({
      state: "waiting",
      finished_at: "2026-01-01T12:00:00.000Z",
      next_run_at: null,
    });
  });

  it("reports off when the process is gone or the state is unknown", () => {
    expect(parseUpdateStatus(statusText, () => false).state).toBe("off");
    expect(parseUpdateStatus(JSON.stringify({ state: "surprise", pid: 42 }), () => true).state).toBe("off");
  });
});
