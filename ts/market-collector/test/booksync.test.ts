import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type DepthSnapshot, type DepthUpdate, parseDepthSnapshot } from "../src/binance.js";
import { type BookSyncEvent, BookSynchronizer, sequenceDecision } from "../src/booksync.js";
import { compareDecimal } from "../src/orderbook.js";
import { depthEvents, fixtureSnapshotText, syntheticFuturesEvents } from "./helpers.js";

const realSnapshot = parseDepthSnapshot(JSON.parse(fixtureSnapshotText())) as DepthSnapshot;

function makeSync(market: "spot" | "usdm_perp", snapshots: Array<DepthSnapshot | Error>) {
  const events: BookSyncEvent[] = [];
  const fetchSnapshot = vi.fn(async () => {
    const next = snapshots.length > 1 ? snapshots.shift() : snapshots[0];
    if (next instanceof Error) throw next;
    if (!next) throw new Error("no snapshot");
    return structuredClone(next);
  });
  const sync = new BookSynchronizer({ market, fetchSnapshot, onEvent: (e) => events.push(e), retryDelayMs: () => 10 });
  /** Replace what the next snapshot fetches return. */
  const serve = (...next: Array<DepthSnapshot | Error>) => snapshots.splice(0, snapshots.length, ...next);
  return { sync, events, fetchSnapshot, serve };
}

function expectUncrossed(sync: BookSynchronizer) {
  const s = sync.sample(5);
  expect(s).not.toBeNull();
  const bid = s?.bids[0]?.[0] as string;
  const ask = s?.asks[0]?.[0] as string;
  expect(compareDecimal(bid, ask)).toBe(-1);
  return s;
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("sequenceDecision", () => {
  it("implements the spot U/u rules", () => {
    expect(sequenceDecision("spot", { U: 5, u: 10 }, 10, true)).toBe("skip");
    expect(sequenceDecision("spot", { U: 5, u: 12 }, 10, true)).toBe("apply");
    expect(sequenceDecision("spot", { U: 11, u: 12 }, 10, false)).toBe("apply");
    expect(sequenceDecision("spot", { U: 13, u: 15 }, 10, false)).toBe("gap");
  });

  it("implements the futures pu rules", () => {
    expect(sequenceDecision("usdm_perp", { U: 1, u: 9, pu: 0 }, 10, true)).toBe("skip");
    expect(sequenceDecision("usdm_perp", { U: 8, u: 12, pu: 7 }, 10, true)).toBe("apply");
    expect(sequenceDecision("usdm_perp", { U: 13, u: 15, pu: 10 }, 10, true)).toBe("apply");
    expect(sequenceDecision("usdm_perp", { U: 13, u: 15, pu: 11 }, 10, true)).toBe("gap");
    expect(sequenceDecision("usdm_perp", { U: 14, u: 20, pu: 12 }, 12, false)).toBe("apply");
    expect(sequenceDecision("usdm_perp", { U: 14, u: 20, pu: 13 }, 12, false)).toBe("gap");
    expect(sequenceDecision("usdm_perp", { U: 9, u: 12, pu: 8 }, 12, false)).toBe("skip");
  });
});

describe("spot sync with recorded real data", () => {
  it("buffers, fetches the snapshot, drops old events and applies the rest in sync", async () => {
    const evs = depthEvents();
    const { sync, events, fetchSnapshot } = makeSync("spot", [realSnapshot]);
    // the first 8 events were buffered before the snapshot was requested (as in the recording)
    for (const ev of evs.slice(0, 8)) sync.onDepth(ev, ev.E + 50);
    expect(sync.sample(5)).toBeNull(); // nothing before the first sync
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchSnapshot).toHaveBeenCalledTimes(1);
    expect(sync.isSynced()).toBe(true);
    for (const ev of evs.slice(8)) sync.onDepth(ev, ev.E + 50);
    const st = sync.stats();
    expect(st.gaps).toBe(0);
    expect(st.initial_syncs).toBe(1);
    expect(st.last_update_id).toBe(evs.at(-1)?.u);
    // events with u <= snapshot.lastUpdateId (105142811971) were not applied
    expect(st.events_applied).toBe(evs.filter((e) => e.u > realSnapshot.lastUpdateId).length);
    const s = expectUncrossed(sync);
    expect(s?.status).toBe("in_sync");
    expect(s?.exchangeTimeMs).toBe(evs.at(-1)?.E);
    expect(events.map((e) => e.type)).toEqual(["synced"]);
  });

  it("refetches when the snapshot is older than the buffered stream", async () => {
    const evs = depthEvents();
    const tooOld: DepthSnapshot = { ...realSnapshot, lastUpdateId: (evs[0] as DepthUpdate).U - 1000 };
    const { sync, events, fetchSnapshot } = makeSync("spot", [tooOld, realSnapshot]);
    for (const ev of evs.slice(0, 8)) sync.onDepth(ev, ev.E);
    await vi.advanceTimersByTimeAsync(0);
    expect(sync.isSynced()).toBe(false);
    expect(events[0]?.type).toBe("snapshot_stale");
    await vi.advanceTimersByTimeAsync(10);
    expect(fetchSnapshot).toHaveBeenCalledTimes(2);
    expect(sync.isSynced()).toBe(true);
    expect(sync.stats().stale_snapshots).toBe(1);
  });

  it("detects a missing (dropped) update, marks the gap and resyncs", async () => {
    const evs = depthEvents();
    const { sync, events, serve } = makeSync("spot", [realSnapshot]);
    for (const ev of evs.slice(0, 20)) sync.onDepth(ev, ev.E);
    await vi.advanceTimersByTimeAsync(0);
    expect(sync.sample(5)?.status).toBe("in_sync");
    // drop event #20 (index 20) -> event #21 has U > local + 1
    sync.onDepth(evs[21] as DepthUpdate, 1);
    expect(sync.stats().gaps).toBe(1);
    expect(events.at(-1)?.type).toBe("gap");
    const marker = sync.sample(5);
    expect(marker?.status).toBe("gap_detected");
    expect(marker?.bids).toEqual([]); // invalid book is never published
    // resync: the (same) recorded snapshot is now older than the buffered event -> stale; a newer one
    // is needed. Simulate a newer snapshot consistent with the stream position.
    const newer: DepthSnapshot = { ...realSnapshot, lastUpdateId: (evs[21] as DepthUpdate).u };
    serve(newer);
    await vi.advanceTimersByTimeAsync(20);
    for (const ev of evs.slice(22)) sync.onDepth(ev, ev.E);
    expect(sync.isSynced()).toBe(true);
    expect(sync.sample(5)?.status).toBe("resynced");
    expect(sync.sample(5)?.status).toBe("in_sync");
    expect(sync.stats().resyncs).toBe(1);
  });

  it("ignores duplicate (replayed) events", async () => {
    const evs = depthEvents();
    const { sync } = makeSync("spot", [realSnapshot]);
    for (const ev of evs.slice(0, 20)) sync.onDepth(ev, ev.E);
    await vi.advanceTimersByTimeAsync(0);
    const before = sync.stats();
    for (const ev of evs.slice(15, 20)) sync.onDepth(ev, ev.E);
    expect(sync.stats().events_skipped).toBe(before.events_skipped + 5);
    expect(sync.stats().gaps).toBe(0);
  });

  it("invalidates on disconnect and reports gap_detected until resynced", async () => {
    const evs = depthEvents();
    const { sync, events } = makeSync("spot", [realSnapshot]);
    for (const ev of evs.slice(0, 20)) sync.onDepth(ev, ev.E);
    await vi.advanceTimersByTimeAsync(0);
    sync.invalidate("websocket disconnected");
    expect(sync.sample(5)?.status).toBe("gap_detected");
    expect(events.at(-1)?.type).toBe("invalidated");
    expect(sync.stats().gap_open_since_ms).not.toBeNull();
    // after reconnect the stream restarts; the recorded snapshot still lies within the new events
    for (const ev of evs.slice(10, 25)) sync.onDepth(ev, ev.E);
    await vi.advanceTimersByTimeAsync(0);
    expect(sync.isSynced()).toBe(true);
    expect(sync.sample(5)?.status).toBe("resynced");
    expect(sync.stats().gap_open_since_ms).toBeNull();
  });

  it("retries snapshot failures with backoff", async () => {
    const evs = depthEvents();
    const { sync, events, fetchSnapshot } = makeSync("spot", [new Error("HTTP 429"), realSnapshot]);
    for (const ev of evs.slice(0, 18)) sync.onDepth(ev, ev.E);
    await vi.advanceTimersByTimeAsync(0);
    expect(events[0]?.type).toBe("snapshot_error");
    await vi.advanceTimersByTimeAsync(10);
    expect(fetchSnapshot).toHaveBeenCalledTimes(2);
    expect(sync.isSynced()).toBe(true);
  });
});

describe("futures (pu) sync with SYNTHETIC events", () => {
  it("syncs, applies pu-linked events and resyncs on a pu break", async () => {
    const syntheticEvents = syntheticFuturesEvents(1000, 12);
    const e3 = syntheticEvents[3] as DepthUpdate;
    // snapshot taken in the middle of event 3's range: U <= lastUpdateId <= u
    const syntheticSnapshot: DepthSnapshot = {
      lastUpdateId: e3.U + 2,
      bids: [["99.00", "5"]],
      asks: [["300.00", "5"]],
    };
    const { sync, events, serve } = makeSync("usdm_perp", [syntheticSnapshot]);
    for (const ev of syntheticEvents.slice(0, 6)) sync.onDepth(ev, ev.E);
    await vi.advanceTimersByTimeAsync(0);
    expect(sync.isSynced()).toBe(true);
    expect(sync.stats().events_applied).toBe(3); // events 3,4,5
    sync.onDepth(syntheticEvents[6] as DepthUpdate, 0);
    sync.onDepth(syntheticEvents[6] as DepthUpdate, 0); // duplicate -> skipped
    expect(sync.stats().events_skipped).toBe(1);
    // drop event 7 -> event 8's pu != local u
    sync.onDepth(syntheticEvents[8] as DepthUpdate, 0);
    expect(sync.stats().gaps).toBe(1);
    expect(events.at(-1)?.type).toBe("gap");
    expect(sync.sample(5)?.status).toBe("gap_detected");
    const e8 = syntheticEvents[8] as DepthUpdate;
    serve({ lastUpdateId: e8.u, bids: [["99.00", "5"]], asks: [["300.00", "5"]] });
    await vi.advanceTimersByTimeAsync(0);
    for (const ev of syntheticEvents.slice(9)) sync.onDepth(ev, ev.E);
    expect(sync.isSynced()).toBe(true);
    expect(sync.sample(5)?.status).toBe("resynced");
    expect(sync.stats().last_update_id).toBe(syntheticEvents.at(-1)?.u);
  });
});
