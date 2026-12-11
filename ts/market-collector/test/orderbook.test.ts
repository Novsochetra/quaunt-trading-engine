import { describe, expect, it } from "vitest";
import { canonicalDecimal, compareDecimal, OrderBook } from "../src/orderbook.js";

describe("decimal helpers", () => {
  it("compares decimal strings exactly", () => {
    expect(compareDecimal("46859.99000000", "46860.00000000")).toBe(-1);
    expect(compareDecimal("100.10", "100.1")).toBe(0);
    expect(compareDecimal("9.99999999", "10")).toBe(-1);
    expect(compareDecimal("0.30000000000000000001", "0.3")).toBe(1);
    expect(canonicalDecimal("00100.1000")).toBe("100.1");
    expect(canonicalDecimal("0.00000000")).toBe("0");
  });
});

describe("OrderBook", () => {
  it("loads, applies absolute quantities, removes zero levels and sorts best first", () => {
    const b = new OrderBook();
    b.load({
      lastUpdateId: 1,
      bids: [
        ["100.0", "1"],
        ["99.5", "2"],
      ],
      asks: [
        ["101.0", "1"],
        ["102.0", "3"],
      ],
    });
    b.apply(
      [
        ["100.00", "0.00000000"],
        ["99.9", "4"],
      ],
      [["100.5", "1"]],
    );
    const top = b.top(2);
    expect(top.bids).toEqual([
      ["99.9", "4"],
      ["99.5", "2"],
    ]);
    expect(top.asks).toEqual([
      ["100.5", "1"],
      ["101.0", "1"],
    ]);
    expect(b.size()).toEqual({ bids: 2, asks: 3 });
  });

  it("bounds memory by trimming far levels", () => {
    const b = new OrderBook(3);
    b.load({ lastUpdateId: 1, bids: [1, 2, 3, 4, 5].map((p) => [`${p}`, "1"]), asks: [] });
    expect(b.top(10).bids.map((l) => l[0])).toEqual(["5", "4", "3", "2", "1"]);
    expect(b.size().bids).toBe(3);
  });
});
