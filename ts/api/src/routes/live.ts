import type { FastifyInstance } from "fastify";
import type { Ctx } from "../context.js";
import type { ReadDb } from "../db.js";
import { querySchema } from "../http.js";
import { createPriceReader, type FetchJson } from "../live/price.js";
import { readUpdateStatus } from "../live/updates.js";

async function readLastDataUpdate(db: ReadDb) {
  try {
    const rows = await db.query<{ finished_at: Date | null }>(
      `SELECT max(finished_at) AS finished_at FROM ingestion_jobs
       WHERE job_type = 'market.ingest_candles' AND status = 'succeeded'`,
    );

    return { database_ok: true, last_data_update_at: rows[0]?.finished_at?.toISOString() ?? null };
  } catch {
    return { database_ok: false, last_data_update_at: null };
  }
}

export function liveRoutes(app: FastifyInstance, ctx: Ctx, fetchJson: FetchJson) {
  const readPrice = createPriceReader(fetchJson, ctx.now);

  // Open pages ask every few seconds; normal request logs would bury everything else.
  app.get("/live", { schema: querySchema({}), logLevel: "warn" }, async () => {
    const [price, updates, savedData] = await Promise.all([
      readPrice(),
      readUpdateStatus(ctx.config.dataDir),
      readLastDataUpdate(ctx.db),
    ]);

    return { checked_at: ctx.now().toISOString(), price, updates, ...savedData };
  });
}
