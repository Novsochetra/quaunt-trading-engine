/** Collector configuration from CLI flags (preferred) and `QUANTLAB_COLLECTOR_*` environment variables. */
import { existsSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import type { MarketType, StreamKind } from "./binance.js";

export interface CollectorConfig {
  market: MarketType;
  symbol: string;
  streams: StreamKind[];
  wsBaseUrl: string | null;
  restBaseUrl: string | null;
  outDir: string;
  bookDir: string;
  healthFile: string;
  healthPort: number | null;
  healthHost: string;
  sampleMs: number;
  depthLimit: number;
  snapshotLimit: number;
  durationSec: number | null;
  healthIntervalMs: number;
  exchangeStatusIntervalMs: number;
  idleTimeoutMs: number;
  pingIntervalMs: number;
  pongTimeoutMs: number;
  rotateAfterMs: number;
  staleMs: { depth: number; aggTrade: number; kline: number };
}

export function repoRoot(): string {
  if (process.env.QUANTLAB_REPO_ROOT) return resolve(process.env.QUANTLAB_REPO_ROOT);
  let dir = dirname(fileURLToPath(import.meta.url));
  for (;;) {
    if (existsSync(join(dir, "contracts", "schemas"))) return dir;
    const parent = dirname(dir);
    if (parent === dir) throw new Error("cannot locate repository root; set QUANTLAB_REPO_ROOT");
    dir = parent;
  }
}

const OPTIONS = {
  market: { type: "string" },
  symbol: { type: "string" },
  streams: { type: "string" },
  "ws-url": { type: "string" },
  "rest-url": { type: "string" },
  "out-dir": { type: "string" },
  "book-dir": { type: "string" },
  "health-file": { type: "string" },
  "health-port": { type: "string" },
  "health-host": { type: "string" },
  "sample-ms": { type: "string" },
  "depth-limit": { type: "string" },
  "snapshot-limit": { type: "string" },
  duration: { type: "string" },
  "rotate-after-ms": { type: "string" },
  help: { type: "boolean" },
} as const;

export const USAGE = `Usage: pnpm --filter @quantlab/market-collector start [-- options]
  --market spot|usdm_perp     (env QUANTLAB_COLLECTOR_MARKET, default spot)
  --symbol BTCUSDT            (env QUANTLAB_COLLECTOR_SYMBOL)
  --streams kline_1h,kline_4h,aggTrade,depth   (env QUANTLAB_COLLECTOR_STREAMS)
  --ws-url / --rest-url       override base URLs (env QUANTLAB_COLLECTOR_WS_URL / _REST_URL)
  --out-dir DIR               raw JSONL root (default $QUANTLAB_DATA_DIR/live/raw or <repo>/data/live/raw)
  --book-dir DIR              OrderBookSnapshot JSONL root (default <data>/live/book_snapshots)
  --health-file FILE          heartbeat JSON (default <data>/live/health.json)
  --health-port N             serve GET /health on N (default: disabled)
  --health-host HOST          bind address for /health (default 127.0.0.1)
  --sample-ms N               book sampling interval (default 1000)
  --depth-limit N             levels per side in emitted snapshots (default 20)
  --snapshot-limit N          REST snapshot depth (default 1000)
  --duration SECONDS          stop gracefully after N seconds (default: run until SIGINT/SIGTERM)`;

function int(name: string, raw: string | undefined, fallback: number, min = 0): number {
  if (raw === undefined || raw === "") return fallback;
  const v = Number(raw);
  if (!Number.isInteger(v) || v < min) throw new Error(`--${name} must be an integer >= ${min}, got ${raw}`);
  return v;
}

export function parseConfig(argv: string[], env: NodeJS.ProcessEnv = process.env): CollectorConfig & { help: boolean } {
  const { values } = parseArgs({ args: argv, options: OPTIONS, allowPositionals: false, strict: true });
  const e = (k: string) => env[`QUANTLAB_COLLECTOR_${k}`];
  const market = (values.market ?? e("MARKET") ?? "spot") as MarketType;
  if (market !== "spot" && market !== "usdm_perp") throw new Error(`--market must be spot or usdm_perp, got ${market}`);
  const symbol = (values.symbol ?? e("SYMBOL") ?? "BTCUSDT").toUpperCase();
  if (!/^[A-Z0-9]{5,20}$/.test(symbol)) throw new Error(`invalid symbol ${symbol}`);
  const streams = (values.streams ?? e("STREAMS") ?? "kline_1h,kline_4h,aggTrade,depth")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean) as StreamKind[];
  for (const s of streams) {
    if (!(s === "aggTrade" || s === "depth" || /^kline_(1m|3m|5m|15m|30m|1h|2h|4h|6h|8h|12h|1d)$/.test(s))) {
      throw new Error(`unsupported stream kind ${s}`);
    }
  }
  const dataDir = env.QUANTLAB_DATA_DIR ? resolve(env.QUANTLAB_DATA_DIR) : join(repoRoot(), "data");
  const portRaw = values["health-port"] ?? e("HEALTH_PORT");
  const durationRaw = values.duration ?? e("DURATION");
  return {
    help: values.help ?? false,
    market,
    symbol,
    streams,
    wsBaseUrl: values["ws-url"] ?? e("WS_URL") ?? null,
    restBaseUrl: values["rest-url"] ?? e("REST_URL") ?? null,
    outDir: resolve(values["out-dir"] ?? e("OUT_DIR") ?? join(dataDir, "live", "raw")),
    bookDir: resolve(values["book-dir"] ?? e("BOOK_DIR") ?? join(dataDir, "live", "book_snapshots")),
    healthFile: resolve(values["health-file"] ?? e("HEALTH_FILE") ?? join(dataDir, "live", "health.json")),
    healthPort: portRaw === undefined || portRaw === "" ? null : int("health-port", portRaw, 0),
    healthHost: values["health-host"] ?? e("HEALTH_HOST") ?? "127.0.0.1",
    sampleMs: int("sample-ms", values["sample-ms"] ?? e("SAMPLE_MS"), 1000, 100),
    depthLimit: int("depth-limit", values["depth-limit"] ?? e("DEPTH_LIMIT"), 20, 1),
    snapshotLimit: int("snapshot-limit", values["snapshot-limit"] ?? e("SNAPSHOT_LIMIT"), 1000, 5),
    durationSec: durationRaw === undefined || durationRaw === "" ? null : int("duration", durationRaw, 0, 1),
    healthIntervalMs: 5_000,
    exchangeStatusIntervalMs: 10 * 60_000,
    idleTimeoutMs: 30_000,
    pingIntervalMs: 30_000,
    pongTimeoutMs: 10_000,
    rotateAfterMs: int(
      "rotate-after-ms",
      values["rotate-after-ms"] ?? e("ROTATE_AFTER_MS"),
      (23 * 60 + 50) * 60_000,
      1000,
    ),
    staleMs: { depth: 5_000, aggTrade: 60_000, kline: 15_000 },
  };
}
