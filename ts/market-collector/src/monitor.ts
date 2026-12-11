/**
 * Per-stream feed monitor: message counts, last event/receive times, staleness and
 * exchange-time vs receive-time drift (`receive_ms - E`, i.e. network latency + clock offset;
 * compare with `exchange.clock_offset_ms` from the REST time endpoint to separate the two).
 */

export interface StreamHealth {
  messages: number;
  last_receive_time_ms: number | null;
  last_event_time_ms: number | null;
  lag_ms: number | null;
  stale: boolean;
  stale_after_ms: number;
  stale_episodes: number;
  drift_ms_last: number | null;
  drift_ms_min: number | null;
  drift_ms_max: number | null;
  drift_ms_mean: number | null;
}

interface StreamState {
  staleAfterMs: number;
  messages: number;
  lastReceive: number | null;
  lastEvent: number | null;
  stale: boolean;
  staleEpisodes: number;
  driftLast: number | null;
  driftMin: number | null;
  driftMax: number | null;
  driftSum: number;
  driftN: number;
}

export interface StaleTransition {
  stream: string;
  stale: boolean;
  at_ms: number;
  lag_ms: number | null;
}

export class FeedMonitor {
  private readonly streams = new Map<string, StreamState>();

  constructor(
    staleAfter: Record<string, number>,
    private readonly startedAtMs: number,
  ) {
    for (const [name, ms] of Object.entries(staleAfter)) this.streams.set(name, FeedMonitor.empty(ms));
  }

  private static empty(staleAfterMs: number): StreamState {
    return {
      staleAfterMs,
      messages: 0,
      lastReceive: null,
      lastEvent: null,
      stale: false,
      staleEpisodes: 0,
      driftLast: null,
      driftMin: null,
      driftMax: null,
      driftSum: 0,
      driftN: 0,
    };
  }

  record(stream: string, eventTimeMs: number | null, receiveMs: number): void {
    let st = this.streams.get(stream);
    if (!st) {
      st = FeedMonitor.empty(Number.POSITIVE_INFINITY);
      this.streams.set(stream, st);
    }
    st.messages += 1;
    st.lastReceive = receiveMs;
    if (eventTimeMs !== null) {
      st.lastEvent = eventTimeMs;
      const drift = receiveMs - eventTimeMs;
      st.driftLast = drift;
      st.driftMin = st.driftMin === null ? drift : Math.min(st.driftMin, drift);
      st.driftMax = st.driftMax === null ? drift : Math.max(st.driftMax, drift);
      st.driftSum += drift;
      st.driftN += 1;
    }
  }

  /** Re-evaluate staleness at `nowMs`; returns streams whose stale flag changed. */
  evaluate(nowMs: number): StaleTransition[] {
    const out: StaleTransition[] = [];
    for (const [name, st] of this.streams) {
      const ref = st.lastReceive ?? this.startedAtMs;
      const stale = nowMs - ref > st.staleAfterMs;
      if (stale !== st.stale) {
        st.stale = stale;
        if (stale) st.staleEpisodes += 1;
        out.push({
          stream: name,
          stale,
          at_ms: nowMs,
          lag_ms: st.lastReceive === null ? null : nowMs - st.lastReceive,
        });
      }
    }
    return out;
  }

  staleStreams(): string[] {
    return [...this.streams].filter(([, st]) => st.stale).map(([name]) => name);
  }

  snapshot(nowMs: number): Record<string, StreamHealth> {
    const out: Record<string, StreamHealth> = {};
    for (const [name, st] of this.streams) {
      out[name] = {
        messages: st.messages,
        last_receive_time_ms: st.lastReceive,
        last_event_time_ms: st.lastEvent,
        lag_ms: st.lastReceive === null ? null : nowMs - st.lastReceive,
        stale: st.stale,
        stale_after_ms: st.staleAfterMs,
        stale_episodes: st.staleEpisodes,
        drift_ms_last: st.driftLast,
        drift_ms_min: st.driftMin,
        drift_ms_max: st.driftMax,
        drift_ms_mean: st.driftN ? Math.round((st.driftSum / st.driftN) * 10) / 10 : null,
      };
    }
    return out;
  }
}
