const TICKER_URL = "https://data-api.binance.vision/api/v3/ticker";
const SYMBOL = "BTCUSDT";
const CACHE_MS = 4_000;
const TIMEOUT_MS = 4_000;

export type FetchJson = (url: string) => Promise<unknown>;

export interface LivePrice {
  symbol: string;
  price: string;
  hour_change_pct: number;
  day_change_pct: number;
  day_high: string;
  day_low: string;
  fetched_at: string;
}

export interface PriceReading {
  status: "live" | "stale" | "unavailable";
  price: LivePrice | null;
  error: string | null;
}

export async function fetchPublicJson(url: string): Promise<unknown> {
  const response = await fetch(url, { signal: AbortSignal.timeout(TIMEOUT_MS), redirect: "error" });

  if (!response.ok) {
    throw new Error(`price feed answered HTTP ${response.status}`);
  }

  return response.json();
}

function readDecimal(ticker: unknown, field: string): string {
  const value = (ticker as Record<string, unknown> | null)?.[field];

  if (typeof value !== "string" || !/^-?\d+(\.\d+)?$/.test(value)) {
    throw new Error(`price feed sent no valid ${field}`);
  }

  return value;
}

export function parseLivePrice(hourTicker: unknown, dayTicker: unknown, fetchedAt: Date): LivePrice {
  return {
    symbol: SYMBOL,
    price: readDecimal(dayTicker, "lastPrice"),
    hour_change_pct: Number(readDecimal(hourTicker, "priceChangePercent")),
    day_change_pct: Number(readDecimal(dayTicker, "priceChangePercent")),
    day_high: readDecimal(dayTicker, "highPrice"),
    day_low: readDecimal(dayTicker, "lowPrice"),
    fetched_at: fetchedAt.toISOString(),
  };
}

export function createPriceReader(fetchJson: FetchJson, now: () => Date): () => Promise<PriceReading> {
  let lastGoodPrice: LivePrice | null = null;
  let cached: { startedAt: number; reading: Promise<PriceReading> } | null = null;

  async function readFeed(): Promise<PriceReading> {
    try {
      const [hourTicker, dayTicker] = await Promise.all([
        fetchJson(`${TICKER_URL}?symbol=${SYMBOL}&windowSize=1h`),
        fetchJson(`${TICKER_URL}/24hr?symbol=${SYMBOL}`),
      ]);
      lastGoodPrice = parseLivePrice(hourTicker, dayTicker, now());

      return { status: "live", price: lastGoodPrice, error: null };
    } catch (error) {
      const status = lastGoodPrice ? "stale" : "unavailable";

      return { status, price: lastGoodPrice, error: (error as Error).message };
    }
  }

  return () => {
    const startedAt = now().getTime();

    // Failures are cached too, so many open tabs cannot hammer a feed that is down.
    if (!cached || startedAt - cached.startedAt >= CACHE_MS) {
      cached = { startedAt, reading: readFeed() };
    }

    return cached.reading;
  };
}
