/** Runtime configuration from environment variables (no config files, no secrets in code). */
import { existsSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const DEFAULT_DATABASE_URL = "postgresql://quantlab:quantlab@localhost:5432/quantlab";
export const DEFAULT_PORT = 8710;
export const DEFAULT_HOST = "127.0.0.1";
const LOOPBACK = new Set(["127.0.0.1", "::1", "localhost"]);

export interface ApiConfig {
  databaseUrl: string;
  host: string;
  port: number;
  dataDir: string;
  logLevel: string;
  /** A dataset / ingestion job older than this (hours) is flagged stale by /health. */
  staleAfterHours: number;
  /** Per-statement timeout for read queries (ms). */
  statementTimeoutMs: number;
}

export class ConfigError extends Error {}

/** Repository root: QUANTLAB_REPO_ROOT, else the first ancestor containing contracts/schemas. */
export function repoRoot(env: NodeJS.ProcessEnv = process.env): string {
  if (env.QUANTLAB_REPO_ROOT) return resolve(env.QUANTLAB_REPO_ROOT);
  let dir = dirname(fileURLToPath(import.meta.url));
  for (;;) {
    if (existsSync(join(dir, "contracts", "schemas"))) return dir;
    const parent = dirname(dir);
    if (parent === dir) throw new ConfigError("cannot locate repository root; set QUANTLAB_REPO_ROOT");
    dir = parent;
  }
}

function intEnv(env: NodeJS.ProcessEnv, name: string, fallback: number, min: number, max: number): number {
  const raw = env[name];
  if (raw === undefined || raw === "") return fallback;
  if (!/^\d+$/.test(raw)) throw new ConfigError(`${name} must be an integer`);
  const n = Number(raw);
  if (n < min || n > max) throw new ConfigError(`${name} must be in [${min}, ${max}]`);
  return n;
}

export function loadConfig(env: NodeJS.ProcessEnv = process.env): ApiConfig {
  const host = env.QUANTLAB_API_HOST || DEFAULT_HOST;
  if (!LOOPBACK.has(host) && env.QUANTLAB_API_ALLOW_REMOTE !== "true") {
    throw new ConfigError(
      `refusing to bind to non-loopback host ${host}: the API has no authentication. ` +
        "Set QUANTLAB_API_ALLOW_REMOTE=true only behind an authenticating proxy.",
    );
  }
  return {
    databaseUrl: env.QUANTLAB_DATABASE_URL || DEFAULT_DATABASE_URL,
    host,
    port: intEnv(env, "QUANTLAB_API_PORT", DEFAULT_PORT, 0, 65535),
    dataDir: resolve(env.QUANTLAB_DATA_DIR || join(repoRoot(env), "data")),
    logLevel: env.QUANTLAB_LOG_LEVEL?.toLowerCase() || "info",
    staleAfterHours: intEnv(env, "QUANTLAB_API_STALE_AFTER_HOURS", 48, 1, 24 * 365),
    statementTimeoutMs: intEnv(env, "QUANTLAB_API_STATEMENT_TIMEOUT_MS", 5000, 100, 600_000),
  };
}
