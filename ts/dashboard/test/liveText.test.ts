import { describe, expect, it } from "vitest";
import {
  describeConnection,
  describePrice,
  describeRegime,
  describeSavedData,
  directionOf,
  type LiveData,
  savedDataKey,
} from "../src/live/liveText";

const NOW = Date.parse("2026-01-01T12:00:00Z");

const SYNTHETIC_PRICE = {
  symbol: "BTCUSDT",
  price: "100.5",
  hour_change_pct: 0.04,
  day_change_pct: -3.294,
  day_high: "110",
  day_low: "90",
  fetched_at: "2026-01-01T12:00:00Z",
};

function liveData(changes: Partial<LiveData> = {}): LiveData {
  return {
    checked_at: "2026-01-01T12:00:00Z",
    price: { status: "live", price: SYNTHETIC_PRICE, error: null },
    updates: { state: "waiting", finished_at: "2026-01-01T11:30:00Z", next_run_at: "2026-01-01T12:05:00Z" },
    database_ok: true,
    last_data_update_at: "2026-01-01T11:30:00Z",
    ...changes,
  };
}

describe("price words", () => {
  it("says UP, DOWN or FLAT", () => {
    expect(directionOf(1.2)).toBe("UP");
    expect(directionOf(-1.2)).toBe("DOWN");
    expect(directionOf(-0.04)).toBe("FLAT");
  });

  it("explains both changes in one line", () => {
    expect(describePrice(SYNTHETIC_PRICE)).toBe(
      "In the last 24 hours, Bitcoin went DOWN 3.29%. In the last hour, it almost did not move.",
    );
  });

  it("explains the saved market mood", () => {
    expect(describeRegime("sideways_high_vol")).toBe("big moves, no clear direction");
    expect(describeRegime("bullish_low_vol")).toBe("small moves, the price mostly goes up");
    expect(describeRegime("unknown")).toBe("not known yet");
  });
});

describe("connection words", () => {
  it("names the part that is off", () => {
    const noPrice = { status: "unavailable" as const, price: null, error: "feed is down" };

    expect(describeConnection({ data: liveData(), isServerUp: true }).label).toBe("live");
    expect(describeConnection({ data: null, isServerUp: true }).label).toBe("connecting");
    expect(describeConnection({ data: liveData(), isServerUp: false }).label).toBe("dashboard off");
    expect(describeConnection({ data: liveData({ database_ok: false }), isServerUp: true }).label).toBe("database off");
    expect(describeConnection({ data: liveData({ price: noPrice }), isServerUp: true }).label).toBe("no live price");
  });
});

describe("saved data words", () => {
  const updatesOff = { state: "off" as const, finished_at: null, next_run_at: null };

  it("says fresh only when the last update is recent", () => {
    expect(describeSavedData(liveData(), NOW)).toMatchObject({ tone: "good", label: "fresh" });
    expect(describeSavedData(liveData(), NOW + 3 * 3_600_000)).toMatchObject({ tone: "serious", label: "old" });
    expect(describeSavedData(liveData({ last_data_update_at: null, updates: updatesOff }), NOW).label).toBe("old");
  });

  it("reports failed, running and stopped updates", () => {
    const failed = { ...liveData().updates, state: "failed" as const };

    expect(describeSavedData(liveData({ updates: failed }), NOW).text).toContain("did not work. Next update in 5 min");
    expect(describeSavedData(liveData({ updates: { ...failed, state: "updating" } }), NOW).label).toBe("updating");
    expect(describeSavedData(liveData({ updates: updatesOff }), NOW).label).toBe("fresh, hourly updates off");
  });

  it("gives the page a new key after each finished update", () => {
    expect(savedDataKey({ data: null, isServerUp: true })).toBeNull();
    expect(savedDataKey({ data: liveData(), isServerUp: true })).toBe("2026-01-01T11:30:00Z");
  });
});
