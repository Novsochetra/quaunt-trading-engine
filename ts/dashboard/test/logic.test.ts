import { describe, expect, it } from "vitest";
import { sectionFromHash } from "../src/app/sections";
import { buildPath } from "../src/data/api";
import { formatPrice, hostOf, metricsSummary } from "../src/lib/format";
import { toneOf } from "../src/lib/status";
import { spreadInBps } from "../src/sections/market/spread";
import { groupEventsByDay } from "../src/sections/news/timeline";
import { cumulativePnl, summarizePnl } from "../src/sections/shared/pnl";

describe("paths and names", () => {
  it("leaves empty filters out of the request", () => {
    expect(buildPath("/news/events", { category: "", as_of: null, limit: 5 })).toBe("/news/events?limit=5");
    expect(buildPath("/news/calendar", { as_of: "" })).toBe("/news/calendar");
  });

  it("opens the overview for an unknown address", () => {
    expect(sectionFromHash("#risk").key).toBe("risk");
    expect(sectionFromHash("#nope").key).toBe("overview");
  });

  it("maps statuses to tones and hosts to names", () => {
    expect(toneOf("pass")).toBe("good");
    expect(toneOf("engaged")).toBe("critical");
    expect(toneOf("surprise")).toBe("neutral");
    expect(hostOf("https://example.org/a")).toBe("example.org");
    expect(hostOf("not a url")).toBe("not a url");
    expect(metricsSummary(null)).toBe("—");
  });
});

describe("derived numbers", () => {
  it("shows a price with two decimals", () => {
    expect(formatPrice("45764.15000000")).toBe("45,764.15");
    expect(formatPrice("46000")).toBe("46,000.00");
  });

  const trades = [
    { net_pnl_quote: 10, exit_time: "2026-01-01T00:00:00Z" },
    { net_pnl_quote: -4, exit_time: "2026-01-02T00:00:00Z" },
  ];

  it("sums paper profit and loss", () => {
    const response = { items: [...trades.map((payload) => ({ payload })), { payload: null }] };

    expect(summarizePnl(response)).toEqual({ tradeCount: 2, winCount: 1, netPnl: 6 });
    expect(cumulativePnl(trades).map((point) => point.v)).toEqual([10, 6]);
  });

  it("computes the spread only when both sides exist", () => {
    expect(spreadInBps("99", "101")).toBe(200);
    expect(spreadInBps("99", undefined)).toBeNull();
  });

  it("groups news by day, oldest first", () => {
    const events = [
      { available_at: "2026-01-02T10:00:00Z", verification_status: "unverified" },
      { available_at: "2026-01-01T10:00:00Z", verification_status: "corroborated" },
      { available_at: "2026-01-02T11:00:00Z", verification_status: "retracted" },
    ];

    expect(groupEventsByDay(events)).toEqual([
      { day: "2026-01-01", label: "01-01", values: { verified: 1, unverified: 0, disputed: 0 } },
      { day: "2026-01-02", label: "01-02", values: { verified: 0, unverified: 1, disputed: 1 } },
    ]);
  });
});
