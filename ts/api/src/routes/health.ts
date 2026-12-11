/** GET /health: DB reachability, latest ingestion per job type, dataset freshness, stale flags. */
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import type { FastifyInstance } from "fastify";
import type { Ctx } from "../context.js";
import { querySchema } from "../http.js";
import { readKillSwitch } from "../killswitch.js";
import { redact } from "../log.js";

const HOUR_MS = 3_600_000;

async function section<T>(fn: () => Promise<T>): Promise<T | { error: string }> {
  try {
    return await fn();
  } catch (err) {
    const e = err as Error;
    return { error: String(redact(`${e.name}: ${e.message}`)) };
  }
}

const hoursSince = (now: Date, t: Date | null) =>
  t === null ? null : Math.round(((now.getTime() - t.getTime()) / HOUR_MS) * 100) / 100;

/** Live collector heartbeat (written by ts/market-collector). Only summary fields are exposed. */
async function liveCollector(dataDir: string, now: Date) {
  let raw: string;
  try {
    raw = await readFile(join(dataDir, "live", "health.json"), "utf8");
  } catch {
    return { present: false };
  }
  try {
    const h = JSON.parse(raw.slice(0, 1_000_000)) as Record<string, unknown>;
    const generated = typeof h.generated_at === "string" ? new Date(h.generated_at) : null;
    return {
      present: true,
      status: typeof h.status === "string" ? h.status : null,
      generated_at: generated && !Number.isNaN(generated.getTime()) ? generated.toISOString() : null,
      age_seconds: generated ? Math.round((now.getTime() - generated.getTime()) / 1000) : null,
      market: typeof h.market === "string" ? h.market : null,
      symbol: typeof h.symbol === "string" ? h.symbol : null,
      stale_streams: Array.isArray(h.stale_streams) ? h.stale_streams.filter((s) => typeof s === "string") : [],
    };
  } catch {
    return { present: true, status: "unreadable" };
  }
}

export function healthRoutes(app: FastifyInstance, ctx: Ctx) {
  app.get("/health", { schema: querySchema({}) }, async (_req, reply) => {
    const now = ctx.now();
    const staleMs = ctx.config.staleAfterHours * HOUR_MS;
    const t0 = performance.now();
    let reachable = true;
    let dbError: string | null = null;
    try {
      await ctx.db.query("SELECT 1");
    } catch (err) {
      reachable = false;
      dbError = String(redact((err as Error).message));
    }
    const latency = Math.round((performance.now() - t0) * 10) / 10;
    const flags: string[] = [];
    const killSwitch = await readKillSwitch(ctx.db, ctx.config.dataDir, 1);
    const live = await liveCollector(ctx.config.dataDir, now);

    if (!reachable) {
      reply.code(503);
      return {
        status: "down",
        checked_at: now.toISOString(),
        database: { reachable, latency_ms: latency, error: dbError },
        kill_switch: { engaged: killSwitch.engaged, source: killSwitch.source },
        live_collector: live,
        stale_flags: ["database_unreachable"],
      };
    }

    const migrations = await section(() =>
      ctx.db.query(`SELECT version, name, applied_at FROM schema_migrations ORDER BY version`),
    );
    const ingestion = await section(async () => {
      const rows = await ctx.db.query<{
        job_type: string;
        last_started_at: Date;
        last_status: string;
        last_finished_at: Date | null;
        last_success_at: Date | null;
        jobs: number;
        failed_24h: number;
      }>(
        `SELECT job_type,
                max(started_at) AS last_started_at,
                (array_agg(status ORDER BY started_at DESC))[1] AS last_status,
                max(finished_at) AS last_finished_at,
                max(finished_at) FILTER (WHERE status = 'succeeded') AS last_success_at,
                count(*) AS jobs,
                count(*) FILTER (WHERE status = 'failed' AND started_at > now() - interval '24 hours') AS failed_24h
         FROM ingestion_jobs GROUP BY job_type ORDER BY job_type`,
      );
      return rows.map((r) => {
        const stale = r.last_success_at === null || now.getTime() - r.last_success_at.getTime() > staleMs;
        if (stale) flags.push(`ingestion_stale:${r.job_type}`);
        if (r.last_status === "failed") flags.push(`ingestion_last_failed:${r.job_type}`);
        return { ...r, hours_since_success: hoursSince(now, r.last_success_at), stale };
      });
    });
    const datasets = await section(async () => {
      const rows = await ctx.db.query<{
        dataset_id: string;
        dataset_kind: string;
        instrument_id: string | null;
        timeframe: string | null;
        dataset_version: number;
        time_end: Date | null;
        row_count: number;
        created_at: Date;
      }>(
        `SELECT DISTINCT ON (dataset_id) dataset_id, dataset_kind, instrument_id, timeframe, dataset_version,
                time_end, row_count, created_at
         FROM dataset_versions WHERE layer = 'normalized'
         ORDER BY dataset_id, dataset_version DESC`,
      );
      return rows.map((r) => {
        const stale = r.time_end === null || now.getTime() - r.time_end.getTime() > staleMs;
        if (stale) flags.push(`dataset_stale:${r.dataset_id}`);
        return { ...r, data_lag_hours: hoursSince(now, r.time_end), stale };
      });
    });
    const quality = await section(async () => {
      const rows = await ctx.db.query<{ status: string; n: number; stale: number; latest: Date | null }>(
        `SELECT status, count(*) AS n, count(*) FILTER (WHERE stale) AS stale, max(checked_at) AS latest
         FROM data_quality_reports WHERE checked_at > now() - interval '7 days' GROUP BY status ORDER BY status`,
      );
      const fail = rows.find((r) => r.status === "fail")?.n ?? 0;
      const staleReports = rows.reduce((s, r) => s + r.stale, 0);
      if (fail > 0) flags.push("data_quality_failures_7d");
      if (staleReports > 0) flags.push("data_quality_stale_reports_7d");
      return { window: "7d", by_status: rows };
    });
    if (live.present && "stale_streams" in live && (live.stale_streams?.length ?? 0) > 0)
      flags.push("live_stale_streams");
    if (killSwitch.engaged) flags.push("kill_switch_engaged");
    return {
      status: flags.length === 0 ? "ok" : "degraded",
      checked_at: now.toISOString(),
      stale_after_hours: ctx.config.staleAfterHours,
      database: { reachable, latency_ms: latency, error: null, migrations },
      ingestion,
      datasets,
      data_quality: quality,
      live_collector: live,
      kill_switch: { engaged: killSwitch.engaged, source: killSwitch.source, error: killSwitch.error },
      stale_flags: flags,
    };
  });
}
