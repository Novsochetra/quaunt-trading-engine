/**
 * Binance market profiles (spot vs USD-M futures) and message parsing helpers.
 *
 * Only public market-data endpoints are used; no API keys are ever needed or read.
 */

export type MarketType = "spot" | "usdm_perp";
export type StreamKind = `kline_${string}` | "aggTrade" | "depth";
export type Level = [string, string];

export interface MarketProfile {
  readonly market: MarketType;
  readonly wsBaseUrl: string;
  readonly restBaseUrl: string;
  readonly depthPath: string;
  readonly timePath: string;
  readonly exchangeInfoPath: string;
  /** Suffix appended to `<symbol>@depth` (update speed). */
  readonly depthSpeed: string;
}

export const SPOT_PROFILE: MarketProfile = {
  market: "spot",
  wsBaseUrl: "wss://data-stream.binance.vision",
  restBaseUrl: "https://data-api.binance.vision",
  depthPath: "/api/v3/depth",
  timePath: "/api/v3/time",
  exchangeInfoPath: "/api/v3/exchangeInfo",
  depthSpeed: "@100ms",
};

/** USD-M futures. Unreachable from the development environment (HTTP 451); see ADR 0005. */
export const USDM_PROFILE: MarketProfile = {
  market: "usdm_perp",
  wsBaseUrl: "wss://fstream.binance.com",
  restBaseUrl: "https://fapi.binance.com",
  depthPath: "/fapi/v1/depth",
  timePath: "/fapi/v1/time",
  exchangeInfoPath: "/fapi/v1/exchangeInfo",
  depthSpeed: "@100ms",
};

export function profileFor(market: MarketType, overrides: { wsBaseUrl?: string; restBaseUrl?: string } = {}) {
  const base = market === "spot" ? SPOT_PROFILE : USDM_PROFILE;
  return {
    ...base,
    ...(overrides.wsBaseUrl ? { wsBaseUrl: overrides.wsBaseUrl.replace(/\/+$/, "") } : {}),
    ...(overrides.restBaseUrl ? { restBaseUrl: overrides.restBaseUrl.replace(/\/+$/, "") } : {}),
  } satisfies MarketProfile;
}

export function streamName(symbol: string, kind: StreamKind, profile: MarketProfile): string {
  const s = symbol.toLowerCase();
  return kind === "depth" ? `${s}@depth${profile.depthSpeed}` : `${s}@${kind}`;
}

export function combinedStreamUrl(profile: MarketProfile, streams: readonly string[]): string {
  return `${profile.wsBaseUrl}/stream?streams=${streams.join("/")}`;
}

export function depthSnapshotUrl(profile: MarketProfile, symbol: string, limit: number): string {
  return `${profile.restBaseUrl}${profile.depthPath}?symbol=${symbol.toUpperCase()}&limit=${limit}`;
}

/** Diff depth event (`depthUpdate`). `pu` (previous final update id) exists on USD-M futures only. */
export interface DepthUpdate {
  E: number;
  U: number;
  u: number;
  pu?: number;
  b: Level[];
  a: Level[];
}

export interface DepthSnapshot {
  lastUpdateId: number;
  bids: Level[];
  asks: Level[];
  /** Futures only: message output time / transaction time. */
  E?: number;
  T?: number;
}

const DECIMAL_RE = /^\d+(\.\d+)?$/;

function isLevels(value: unknown): value is Level[] {
  return (
    Array.isArray(value) &&
    value.every(
      (l) =>
        Array.isArray(l) &&
        l.length >= 2 &&
        typeof l[0] === "string" &&
        typeof l[1] === "string" &&
        DECIMAL_RE.test(l[0]) &&
        DECIMAL_RE.test(l[1]),
    )
  );
}

function isSafeInt(v: unknown): v is number {
  return typeof v === "number" && Number.isSafeInteger(v) && v >= 0;
}

/** Validates and narrows a `depthUpdate` payload; returns null when malformed. */
export function parseDepthUpdate(data: unknown, market: MarketType): DepthUpdate | null {
  if (typeof data !== "object" || data === null) return null;
  const d = data as Record<string, unknown>;
  if (d.e !== "depthUpdate" || !isSafeInt(d.E) || !isSafeInt(d.U) || !isSafeInt(d.u) || d.U > d.u) return null;
  if (!isLevels(d.b) || !isLevels(d.a)) return null;
  if (market === "usdm_perp" && !isSafeInt(d.pu)) return null;
  const out: DepthUpdate = { E: d.E, U: d.U, u: d.u, b: d.b, a: d.a };
  if (isSafeInt(d.pu)) out.pu = d.pu;
  return out;
}

export function parseDepthSnapshot(data: unknown): DepthSnapshot | null {
  if (typeof data !== "object" || data === null) return null;
  const d = data as Record<string, unknown>;
  if (!isSafeInt(d.lastUpdateId) || !isLevels(d.bids) || !isLevels(d.asks)) return null;
  const out: DepthSnapshot = { lastUpdateId: d.lastUpdateId, bids: d.bids, asks: d.asks };
  if (isSafeInt(d.E)) out.E = d.E;
  if (isSafeInt(d.T)) out.T = d.T;
  return out;
}

/** Exchange event time (`E`, ms) of a stream payload, or null. */
export function eventTimeOf(data: unknown): number | null {
  if (typeof data !== "object" || data === null) return null;
  const e = (data as Record<string, unknown>).E;
  return typeof e === "number" && Number.isFinite(e) ? e : null;
}

/** True for a kline payload whose candle is closed (`k.x === true`). */
export function isClosedKline(data: unknown): boolean {
  if (typeof data !== "object" || data === null) return false;
  const k = (data as Record<string, unknown>).k;
  return typeof k === "object" && k !== null && (k as Record<string, unknown>).x === true;
}

const QUOTES = ["USDT", "USDC", "FDUSD", "BUSD", "TUSD", "BTC", "ETH", "BNB", "EUR"];

export function splitSymbol(symbol: string): { base: string; quote: string } {
  const s = symbol.toUpperCase();
  for (const q of QUOTES) {
    if (s.endsWith(q) && s.length > q.length) return { base: s.slice(0, -q.length), quote: q };
  }
  throw new Error(`cannot derive base/quote asset from symbol ${symbol}`);
}
