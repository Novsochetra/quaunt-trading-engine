/**
 * Local order book synchronisation following Binance's "how to manage a local order book" procedure.
 *
 * Spot (`U`/`u` rules):
 *   1. buffer diff events; 2. fetch a REST snapshot; 3. if the snapshot is older than the first
 *   buffered event (`lastUpdateId < U` of the first relevant event) fetch again; 4. drop buffered
 *   events with `u <= lastUpdateId`; 5. apply the rest. Live: ignore `u <= local`; if
 *   `U > local + 1` an update was missed -> gap -> discard the book and resync.
 *
 * USD-M futures (`pu` rule): drop events with `u < lastUpdateId`; the first applied event must
 *   satisfy `U <= lastUpdateId <= u` (or continue it via `pu == lastUpdateId`); afterwards every
 *   event's `pu` must equal the previous event's `u`, otherwise gap -> resync.
 */
import type { DepthSnapshot, DepthUpdate, Level, MarketType } from "./binance.js";
import { OrderBook } from "./orderbook.js";

export type SequenceStatus = "in_sync" | "resynced" | "gap_detected";
export type SeqDecision = "apply" | "skip" | "gap";

/** Pure sequencing rule for one diff event against the local book's last applied update id. */
export function sequenceDecision(
  market: MarketType,
  ev: Pick<DepthUpdate, "U" | "u" | "pu">,
  lastUpdateId: number,
  firstAfterSnapshot: boolean,
): SeqDecision {
  if (market === "spot") {
    if (ev.u <= lastUpdateId) return "skip";
    if (ev.U > lastUpdateId + 1) return "gap";
    return "apply";
  }
  if (firstAfterSnapshot) {
    if (ev.u < lastUpdateId) return "skip";
    if (ev.U <= lastUpdateId && ev.u >= lastUpdateId) return "apply";
    if (ev.pu === lastUpdateId) return "apply";
    return "gap";
  }
  if (ev.u <= lastUpdateId) return "skip"; // duplicate (e.g. overlapping connections during rotation)
  return ev.pu === lastUpdateId ? "apply" : "gap";
}

export interface BookSyncEvent {
  type: "synced" | "gap" | "invalidated" | "snapshot_error" | "snapshot_stale" | "buffer_overflow";
  at_ms: number;
  [key: string]: unknown;
}

export interface BookSample {
  status: SequenceStatus;
  lastUpdateId: number;
  exchangeTimeMs: number | null;
  receiveTimeMs: number;
  bids: Level[];
  asks: Level[];
}

export interface BookSyncStats {
  state: "idle" | "buffering" | "synced";
  initial_syncs: number;
  resyncs: number;
  gaps: number;
  invalidations: number;
  snapshots_fetched: number;
  snapshot_failures: number;
  stale_snapshots: number;
  events_applied: number;
  events_skipped: number;
  buffer_overflows: number;
  last_update_id: number | null;
  last_event_time_ms: number | null;
  gap_open_since_ms: number | null;
}

export interface BookSyncOptions {
  market: MarketType;
  fetchSnapshot: () => Promise<DepthSnapshot>;
  onEvent?: (ev: BookSyncEvent) => void;
  now?: () => number;
  /** Delay before snapshot attempt n (1-based) after a failure / stale snapshot. */
  retryDelayMs?: (attempt: number) => number;
  maxBuffer?: number;
}

interface Buffered {
  ev: DepthUpdate;
  receiveMs: number;
}

export class BookSynchronizer {
  readonly book = new OrderBook();
  private state: BookSyncStats["state"] = "idle";
  private buffer: Buffered[] = [];
  private generation = 0;
  private fetching = false;
  private attempts = 0;
  private hadBook = false;
  private pendingResynced = false;
  private gapSinceMs: number | null = null;
  private lastUpdateId = 0;
  private lastEventMs: number | null = null;
  private lastReceiveMs = 0;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private stopped = false;
  private readonly now: () => number;
  private readonly retryDelayMs: (attempt: number) => number;
  private readonly maxBuffer: number;
  private readonly counters = {
    initial_syncs: 0,
    resyncs: 0,
    gaps: 0,
    invalidations: 0,
    snapshots_fetched: 0,
    snapshot_failures: 0,
    stale_snapshots: 0,
    events_applied: 0,
    events_skipped: 0,
    buffer_overflows: 0,
  };

  constructor(private readonly opts: BookSyncOptions) {
    this.now = opts.now ?? Date.now;
    this.retryDelayMs = opts.retryDelayMs ?? ((n) => Math.min(30_000, 250 * 2 ** (n - 1)));
    this.maxBuffer = opts.maxBuffer ?? 10_000;
  }

  stats(): BookSyncStats {
    return {
      state: this.state,
      ...this.counters,
      last_update_id: this.hadBook ? this.lastUpdateId : null,
      last_event_time_ms: this.lastEventMs,
      gap_open_since_ms: this.gapSinceMs,
    };
  }

  isSynced(): boolean {
    return this.state === "synced";
  }

  onDepth(ev: DepthUpdate, receiveMs: number): void {
    if (this.stopped) return;
    if (this.state === "synced") {
      this.applyLive(ev, receiveMs);
      return;
    }
    this.state = "buffering";
    this.buffer.push({ ev, receiveMs });
    if (this.buffer.length > this.maxBuffer) {
      this.buffer.shift();
      this.counters.buffer_overflows += 1;
      this.emit({ type: "buffer_overflow", at_ms: this.now(), max_buffer: this.maxBuffer });
    }
    if (!this.fetching) this.scheduleFetch(0);
  }

  /** The stream was interrupted (disconnect): the local book can no longer be trusted. */
  invalidate(reason: string): void {
    this.cancel();
    this.buffer = [];
    if (this.state === "idle" && !this.hadBook) return;
    this.counters.invalidations += 1;
    this.state = "idle";
    if (this.hadBook) this.gapSinceMs ??= this.now();
    this.book.clear();
    this.emit({ type: "invalidated", at_ms: this.now(), reason, last_update_id: this.lastUpdateId });
  }

  stop(): void {
    this.stopped = true;
    this.cancel();
  }

  /**
   * Point-in-time sample. `null` before the first successful sync. After a gap/disconnect and
   * until resync, returns a `gap_detected` marker with NO levels (the local book is invalid).
   */
  sample(depth: number): BookSample | null {
    if (this.state === "synced") {
      const status: SequenceStatus = this.pendingResynced ? "resynced" : "in_sync";
      this.pendingResynced = false;
      const top = this.book.top(depth);
      return {
        status,
        lastUpdateId: this.lastUpdateId,
        exchangeTimeMs: this.lastEventMs,
        receiveTimeMs: this.lastReceiveMs,
        ...top,
      };
    }
    if (!this.hadBook) return null;
    return {
      status: "gap_detected",
      lastUpdateId: this.lastUpdateId,
      exchangeTimeMs: this.lastEventMs,
      receiveTimeMs: this.now(),
      bids: [],
      asks: [],
    };
  }

  private cancel(): void {
    this.generation += 1;
    this.fetching = false;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
  }

  private emit(ev: BookSyncEvent): void {
    this.opts.onEvent?.(ev);
  }

  private scheduleFetch(delayMs: number): void {
    this.fetching = true;
    const gen = this.generation;
    this.timer = setTimeout(() => {
      this.timer = null;
      void this.fetchOnce(gen);
    }, delayMs);
  }

  private async fetchOnce(gen: number): Promise<void> {
    let snapshot: DepthSnapshot;
    const requestedAt = this.now();
    try {
      snapshot = await this.opts.fetchSnapshot();
    } catch (err) {
      if (gen !== this.generation || this.stopped) return;
      this.counters.snapshot_failures += 1;
      this.attempts += 1;
      this.emit({ type: "snapshot_error", at_ms: this.now(), error: String(err), attempt: this.attempts });
      this.scheduleFetch(this.retryDelayMs(this.attempts));
      return;
    }
    if (gen !== this.generation || this.stopped) return;
    this.counters.snapshots_fetched += 1;
    this.initFrom(snapshot, requestedAt);
  }

  private initFrom(snapshot: DepthSnapshot, receiveMs: number): void {
    const market = this.opts.market;
    let last = snapshot.lastUpdateId;
    let first = true;
    const pending = this.buffer;
    // Decide on a scratch book first so a stale snapshot does not disturb anything.
    const toApply: Buffered[] = [];
    for (let i = 0; i < pending.length; i++) {
      const item = pending[i] as Buffered;
      const d = sequenceDecision(market, item.ev, last, first);
      if (d === "skip") continue;
      if (d === "gap") {
        if (first) {
          // Snapshot older than the buffered stream: keep buffering, fetch a newer snapshot.
          this.counters.stale_snapshots += 1;
          this.attempts += 1;
          this.buffer = pending.slice(i);
          this.emit({
            type: "snapshot_stale",
            at_ms: this.now(),
            snapshot_last_update_id: snapshot.lastUpdateId,
            first_buffered_U: item.ev.U,
          });
          this.scheduleFetch(this.retryDelayMs(this.attempts));
          return;
        }
        // Missing update inside the buffered stream itself: restart from this event.
        this.counters.gaps += 1;
        this.buffer = pending.slice(i);
        this.emit({
          type: "gap",
          at_ms: this.now(),
          expected_after: last,
          got_U: item.ev.U,
          got_pu: item.ev.pu ?? null,
        });
        this.cancel();
        this.scheduleFetch(this.retryDelayMs(1));
        return;
      }
      toApply.push(item);
      last = item.ev.u;
      first = false;
    }
    this.book.load(snapshot);
    this.lastUpdateId = snapshot.lastUpdateId;
    this.lastEventMs = snapshot.E ?? null;
    this.lastReceiveMs = receiveMs;
    for (const item of toApply) this.applyEvent(item.ev, item.receiveMs);
    this.buffer = [];
    this.fetching = false;
    this.attempts = 0;
    this.state = "synced";
    const resync = this.hadBook;
    if (resync) {
      this.counters.resyncs += 1;
      this.pendingResynced = true;
    } else {
      this.counters.initial_syncs += 1;
    }
    this.emit({
      type: "synced",
      at_ms: this.now(),
      resync,
      snapshot_last_update_id: snapshot.lastUpdateId,
      applied_buffered: toApply.length,
      last_update_id: this.lastUpdateId,
      gap_started_ms: this.gapSinceMs,
    });
    this.hadBook = true;
    this.gapSinceMs = null;
  }

  private applyEvent(ev: DepthUpdate, receiveMs: number): void {
    this.book.apply(ev.b, ev.a);
    this.lastUpdateId = ev.u;
    this.lastEventMs = ev.E;
    this.lastReceiveMs = receiveMs;
    this.counters.events_applied += 1;
  }

  private applyLive(ev: DepthUpdate, receiveMs: number): void {
    const d = sequenceDecision(this.opts.market, ev, this.lastUpdateId, false);
    if (d === "skip") {
      this.counters.events_skipped += 1;
      return;
    }
    if (d === "apply") {
      this.applyEvent(ev, receiveMs);
      return;
    }
    this.counters.gaps += 1;
    this.gapSinceMs ??= this.now();
    this.emit({
      type: "gap",
      at_ms: this.now(),
      expected_after: this.lastUpdateId,
      got_U: ev.U,
      got_pu: ev.pu ?? null,
    });
    this.cancel();
    this.book.clear();
    this.state = "buffering";
    this.buffer = [{ ev, receiveMs }];
    this.scheduleFetch(0);
  }
}
