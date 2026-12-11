/** Engine 01 read endpoints: snapshots, datasets (metadata only, no Parquet), data quality. */
import type { FastifyInstance } from "fastify";
import type { Ctx } from "../context.js";
import { latestPerGroup, listContracts, Params } from "../contracts.js";
import { cursorSchema, decodeCursor, enumSchema, idSchema, limitSchema, page, querySchema, tsText } from "../http.js";

const MARKET_TYPES = ["spot", "usdm_perp"] as const;
const TIMEFRAMES = ["1m", "5m", "15m", "1h", "4h", "1d"] as const;
const symbolSchema = { type: "string", pattern: "^[A-Z0-9]{2,20}$" } as const;

interface InstrumentFilter {
  symbol?: string;
  market_type?: string;
  timeframe?: string;
}

function instrumentWhere(f: InstrumentFilter) {
  return (q: Params) => {
    const c: string[] = [];
    if (f.symbol) c.push(`payload->'instrument'->>'symbol' = ${q.p(f.symbol)}`);
    if (f.market_type) c.push(`payload->'instrument'->>'market_type' = ${q.p(f.market_type)}`);
    if (f.timeframe) c.push(`payload->>'timeframe' = ${q.p(f.timeframe)}`);
    return c;
  };
}

const INSTRUMENT_GROUP = "payload->'instrument'->>'market_type', payload->'instrument'->>'symbol'";

export function marketRoutes(app: FastifyInstance, ctx: Ctx) {
  const { db, contracts } = ctx;

  app.get<{ Querystring: InstrumentFilter }>(
    "/market/snapshot/latest",
    {
      schema: querySchema({
        symbol: symbolSchema,
        market_type: enumSchema(MARKET_TYPES),
        timeframe: enumSchema(TIMEFRAMES),
      }),
    },
    async (req) => {
      const f = req.query;
      const inst = instrumentWhere({ symbol: f.symbol, market_type: f.market_type });
      return {
        snapshots: await latestPerGroup(
          db,
          contracts,
          "MarketSnapshot",
          `${INSTRUMENT_GROUP}, payload->>'timeframe'`,
          "(payload->>'as_of')::timestamptz",
          50,
          instrumentWhere(f),
        ),
        derivatives: await latestPerGroup(
          db,
          contracts,
          "DerivativesSnapshot",
          INSTRUMENT_GROUP,
          "(payload->>'as_of')::timestamptz",
          50,
          inst,
        ),
        order_books: await latestPerGroup(
          db,
          contracts,
          "OrderBookSnapshot",
          INSTRUMENT_GROUP,
          "(payload->>'receive_time')::timestamptz",
          50,
          inst,
        ),
      };
    },
  );

  for (const [path, type] of [
    ["/market/snapshots", "MarketSnapshot"],
    ["/market/derivatives", "DerivativesSnapshot"],
  ] as const) {
    app.get<{ Querystring: InstrumentFilter & { limit: number; before?: string } }>(
      path,
      {
        schema: querySchema({
          symbol: symbolSchema,
          market_type: enumSchema(MARKET_TYPES),
          ...(type === "MarketSnapshot" ? { timeframe: enumSchema(TIMEFRAMES) } : {}),
          limit: limitSchema,
          before: cursorSchema,
        }),
      },
      async (req) =>
        listContracts(db, contracts, type, {
          limit: req.query.limit,
          before: decodeCursor(req.query.before),
          where: instrumentWhere(req.query),
        }),
    );
  }

  app.get<{
    Querystring: {
      layer?: string;
      dataset_kind?: string;
      instrument_id?: string;
      all_versions: boolean;
      limit: number;
    };
  }>(
    "/market/datasets",
    {
      schema: querySchema({
        layer: enumSchema(["raw", "normalized", "derived"]),
        dataset_kind: idSchema,
        instrument_id: idSchema,
        all_versions: { type: "boolean", default: false },
        limit: { ...limitSchema, default: 200 },
      }),
    },
    async (req) => {
      const f = req.query;
      const q = new Params();
      const c: string[] = ["TRUE"];
      if (f.layer) c.push(`layer = ${q.p(f.layer)}`);
      if (f.dataset_kind) c.push(`dataset_kind = ${q.p(f.dataset_kind)}`);
      if (f.instrument_id) c.push(`instrument_id = ${q.p(f.instrument_id)}`);
      const cols = `dataset_id, dataset_version, dataset_kind, layer, instrument_id, timeframe, time_start, time_end,
        row_count, uri, content_hash, schema_version, source_id, parent_refs, metadata, created_at`;
      const sql = f.all_versions
        ? `SELECT ${cols} FROM dataset_versions WHERE ${c.join(" AND ")} ORDER BY dataset_id, dataset_version DESC`
        : `SELECT DISTINCT ON (dataset_id) ${cols}, count(*) OVER (PARTITION BY dataset_id) AS version_count
           FROM dataset_versions WHERE ${c.join(" AND ")} ORDER BY dataset_id, dataset_version DESC`;
      const rows = await db.query(`${sql} LIMIT ${q.p(f.limit)}`, q.values);
      return {
        items: rows,
        note: "Metadata only. Time series are immutable Parquet files under QUANTLAB_DATA_DIR (uri is relative to it).",
      };
    },
  );

  app.get<{
    Querystring: { instrument_id?: string; dataset_kind?: string; status?: string; limit: number; before?: string };
  }>(
    "/market/quality",
    {
      schema: querySchema({
        instrument_id: idSchema,
        dataset_kind: idSchema,
        status: enumSchema(["pass", "warn", "fail"]),
        limit: limitSchema,
        before: cursorSchema,
      }),
    },
    async (req) => {
      const f = req.query;
      const before = decodeCursor(f.before);
      const q = new Params();
      const c: string[] = ["TRUE"];
      if (f.instrument_id) c.push(`instrument_id = ${q.p(f.instrument_id)}`);
      if (f.dataset_kind) c.push(`dataset_kind = ${q.p(f.dataset_kind)}`);
      if (f.status) c.push(`status = ${q.p(f.status)}`);
      if (before) c.push(`(checked_at, report_id) < (${q.p(before.ts)}::timestamptz, ${q.p(before.key)})`);
      const rows = await db.query<{ report_id: string; cursor_ts: string; payload: unknown }>(
        `SELECT report_id, instrument_id, dataset_kind, timeframe, dataset_id, dataset_version, job_id, status,
                checked_at, time_start, time_end, expected_rows, observed_rows, missing_count, duplicate_count,
                outlier_count, malformed_count, stale, max_timestamp_drift_ms, payload, ${tsText("checked_at")} AS cursor_ts
         FROM data_quality_reports WHERE ${c.join(" AND ")}
         ORDER BY checked_at DESC, report_id DESC LIMIT ${q.p(f.limit + 1)}`,
        q.values,
      );
      const p = page(rows, f.limit, (r) => ({ ts: r.cursor_ts, key: r.report_id }));
      return {
        items: p.items.map(({ cursor_ts: _c, payload, ...r }) => {
          const chk = contracts.check("DataQualityReport", r.report_id, payload);
          return { ...r, report: chk.payload, validation: chk.validation };
        }),
        page: p.page,
      };
    },
  );
}
