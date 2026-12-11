/** Public REST helpers: depth snapshot, server time (clock offset) and symbol trading status. */
import { type DepthSnapshot, depthSnapshotUrl, type MarketProfile, parseDepthSnapshot } from "./binance.js";

export type FetchLike = (
  url: string,
  init?: { signal?: AbortSignal },
) => Promise<{
  ok: boolean;
  status: number;
  text(): Promise<string>;
}>;

export class HttpError extends Error {
  constructor(
    readonly url: string,
    readonly status: number,
    body: string,
  ) {
    super(`GET ${url} -> HTTP ${status}: ${body.slice(0, 200)}`);
  }
}

async function getText(fetchImpl: FetchLike, url: string, timeoutMs: number): Promise<string> {
  const res = await fetchImpl(url, { signal: AbortSignal.timeout(timeoutMs) });
  const body = await res.text();
  if (!res.ok) throw new HttpError(url, res.status, body);
  return body;
}

export interface FetchedSnapshot {
  snapshot: DepthSnapshot;
  rawText: string;
  url: string;
  requestedAtMs: number;
  receivedAtMs: number;
}

export async function fetchDepthSnapshot(
  fetchImpl: FetchLike,
  profile: MarketProfile,
  symbol: string,
  limit: number,
  now: () => number = Date.now,
  timeoutMs = 10_000,
): Promise<FetchedSnapshot> {
  const url = depthSnapshotUrl(profile, symbol, limit);
  const requestedAtMs = now();
  const rawText = await getText(fetchImpl, url, timeoutMs);
  const receivedAtMs = now();
  const snapshot = parseDepthSnapshot(JSON.parse(rawText));
  if (!snapshot) throw new Error(`malformed depth snapshot from ${url}`);
  return { snapshot, rawText, url, requestedAtMs, receivedAtMs };
}

export interface ExchangeStatus {
  checked_at_ms: number;
  server_time_ms: number | null;
  /** serverTime - local midpoint of the request (positive: local clock behind exchange). */
  clock_offset_ms: number | null;
  rtt_ms: number | null;
  symbol_status: string | null;
  error: string | null;
}

export async function fetchExchangeStatus(
  fetchImpl: FetchLike,
  profile: MarketProfile,
  symbol: string,
  now: () => number = Date.now,
): Promise<ExchangeStatus> {
  const out: ExchangeStatus = {
    checked_at_ms: now(),
    server_time_ms: null,
    clock_offset_ms: null,
    rtt_ms: null,
    symbol_status: null,
    error: null,
  };
  try {
    const t0 = now();
    const body = JSON.parse(await getText(fetchImpl, `${profile.restBaseUrl}${profile.timePath}`, 5_000)) as {
      serverTime?: unknown;
    };
    const t1 = now();
    if (typeof body.serverTime === "number") {
      out.server_time_ms = body.serverTime;
      out.rtt_ms = t1 - t0;
      out.clock_offset_ms = Math.round(body.serverTime - (t0 + t1) / 2);
    }
    const info = JSON.parse(
      await getText(
        fetchImpl,
        `${profile.restBaseUrl}${profile.exchangeInfoPath}?symbol=${symbol.toUpperCase()}`,
        10_000,
      ),
    ) as { symbols?: Array<{ symbol?: string; status?: string }> };
    out.symbol_status = info.symbols?.find((s) => s.symbol === symbol.toUpperCase())?.status ?? null;
  } catch (err) {
    out.error = String(err);
  }
  return out;
}
