import type { DepthSnapshot, Level } from "./binance.js";

/** Canonical form of a non-negative decimal string (no leading/trailing zeros), used as map key. */
export function canonicalDecimal(value: string): string {
  const [rawInt = "0", rawFrac = ""] = value.split(".");
  const int = rawInt.replace(/^0+(?=\d)/, "");
  const frac = rawFrac.replace(/0+$/, "");
  return frac ? `${int}.${frac}` : int;
}

/** Exact comparison of non-negative decimal strings (no float rounding). */
export function compareDecimal(a: string, b: string): number {
  const [ai = "0", af = ""] = canonicalDecimal(a).split(".");
  const [bi = "0", bf = ""] = canonicalDecimal(b).split(".");
  if (ai.length !== bi.length) return ai.length < bi.length ? -1 : 1;
  if (ai !== bi) return ai < bi ? -1 : 1;
  const len = Math.max(af.length, bf.length);
  const ap = af.padEnd(len, "0");
  const bp = bf.padEnd(len, "0");
  return ap === bp ? 0 : ap < bp ? -1 : 1;
}

export function isZeroDecimal(value: string): boolean {
  return canonicalDecimal(value) === "0";
}

/** In-memory L2 book. Quantities are absolute; a zero quantity removes the level. */
export class OrderBook {
  private readonly bids = new Map<string, Level>();
  private readonly asks = new Map<string, Level>();

  constructor(private readonly maxLevelsPerSide = 5000) {}

  load(snapshot: DepthSnapshot): void {
    this.bids.clear();
    this.asks.clear();
    this.applySide(this.bids, snapshot.bids);
    this.applySide(this.asks, snapshot.asks);
  }

  clear(): void {
    this.bids.clear();
    this.asks.clear();
  }

  apply(bids: Level[], asks: Level[]): void {
    this.applySide(this.bids, bids);
    this.applySide(this.asks, asks);
  }

  size(): { bids: number; asks: number } {
    return { bids: this.bids.size, asks: this.asks.size };
  }

  /** Best `depth` levels per side, best first: bids descending, asks ascending. */
  top(depth: number): { bids: Level[]; asks: Level[] } {
    const bids = [...this.bids.values()].sort((x, y) => compareDecimal(y[0], x[0]));
    const asks = [...this.asks.values()].sort((x, y) => compareDecimal(x[0], y[0]));
    this.trim(this.bids, bids);
    this.trim(this.asks, asks);
    return { bids: bids.slice(0, depth), asks: asks.slice(0, depth) };
  }

  private applySide(side: Map<string, Level>, levels: Level[]): void {
    for (const [price, qty] of levels) {
      const key = canonicalDecimal(price);
      if (isZeroDecimal(qty)) side.delete(key);
      else side.set(key, [price, qty]);
    }
  }

  /** Bound memory: drop the levels furthest from the touch beyond `maxLevelsPerSide`. */
  private trim(side: Map<string, Level>, sorted: Level[]): void {
    for (const [price] of sorted.slice(this.maxLevelsPerSide)) side.delete(canonicalDecimal(price));
  }
}
