/** Engine 04 read endpoints: current regime per series and history (observations, transitions, stats). */
import type { FastifyInstance } from "fastify";
import type { Ctx } from "../context.js";
import { latestPerGroup, Params } from "../contracts.js";
import { badRequest, enumSchema, idSchema, parseTs, querySchema, timestampSchema } from "../http.js";

const TIMEFRAMES = ["1m", "5m", "15m", "1h", "4h", "1d"] as const;
/**
 * Engine 04's default model (docs/engines/engine04_market_regime.md §5.1): the rule baseline. Other
 * stored models (k-means, GMM, HMM) are research alternatives and are always listed after it.
 */
export const DEFAULT_REGIME_MODEL = "regime_rules";
type ModelRole = "default" | "alternative";
const roleOf = (modelId: unknown): ModelRole => (modelId === DEFAULT_REGIME_MODEL ? "default" : "alternative");
const OBS_COLS = `instrument_id, timeframe, model_id, model_version, feature_timestamp, open_time, regime_id,
  regime_label, raw_label, trend_state, volatility_state, momentum_state, liquidity_state, funding_rate_zscore,
  open_interest_change_pct, derivatives_status, confidence, confidence_calibrated, in_warmup, classified_at, run_id`;

interface SeriesFilter {
  instrument_id?: string;
  timeframe?: string;
  model_id?: string;
  model_version?: string;
}

function seriesWhere(q: Params, f: SeriesFilter): string[] {
  const c: string[] = ["TRUE"];
  if (f.instrument_id) c.push(`instrument_id = ${q.p(f.instrument_id)}`);
  if (f.timeframe) c.push(`timeframe = ${q.p(f.timeframe)}`);
  if (f.model_id) c.push(`model_id = ${q.p(f.model_id)}`);
  if (f.model_version) c.push(`model_version = ${q.p(f.model_version)}`);
  return c;
}

const seriesSchema = {
  instrument_id: idSchema,
  timeframe: enumSchema(TIMEFRAMES),
  model_id: idSchema,
  model_version: { type: "string", pattern: "^\\d+\\.\\d+\\.\\d+$" },
};

export function regimeRoutes(app: FastifyInstance, ctx: Ctx) {
  const { db, contracts } = ctx;

  app.get<{ Querystring: SeriesFilter }>("/regimes/latest", { schema: querySchema(seriesSchema) }, async (req) => {
    const q = new Params();
    const rows = await db.query<{ regime_id: string; contract_payload: unknown }>(
      `SELECT o.*, cr.payload AS contract_payload FROM (
         SELECT DISTINCT ON (instrument_id, timeframe, model_id, model_version) ${OBS_COLS}
         FROM regime_observations WHERE ${seriesWhere(q, req.query).join(" AND ")}
         ORDER BY instrument_id, timeframe, model_id, model_version, feature_timestamp DESC
       ) o LEFT JOIN contract_records cr ON cr.contract_type = 'MarketRegime' AND cr.record_key = o.regime_id
       ORDER BY (o.model_id = ${q.p(DEFAULT_REGIME_MODEL)}) DESC, o.feature_timestamp DESC,
                o.instrument_id, o.timeframe, o.model_id, o.model_version
       LIMIT 50`,
      q.values,
    );
    if (rows.length > 0) {
      return {
        source: "regime_observations",
        default_model_id: DEFAULT_REGIME_MODEL,
        items: rows.map(({ contract_payload, ...r }) => {
          const chk =
            contract_payload === null
              ? { payload: null, validation: null }
              : contracts.check("MarketRegime", r.regime_id, contract_payload);
          return {
            ...r,
            model_role: roleOf((r as { model_id?: unknown }).model_id),
            contract: chk.payload,
            validation: chk.validation,
          };
        }),
      };
    }
    // No engine table rows: fall back to MarketRegime contract records.
    const recs = await latestPerGroup(
      db,
      contracts,
      "MarketRegime",
      "payload->'instrument'->>'market_type', payload->'instrument'->>'symbol', payload->>'timeframe', payload->'model'->>'model_id'",
      "(payload->>'feature_timestamp')::timestamptz",
      50,
      (p) => (req.query.timeframe ? [`payload->>'timeframe' = ${p.p(req.query.timeframe)}`] : []),
    );
    const modelOf = (r: { payload: unknown }) =>
      (r.payload as { model?: { model_id?: unknown } } | null)?.model?.model_id ?? null;
    const items = recs
      .map((r, i) => ({ r, i, role: roleOf(modelOf(r)) }))
      // default model first, otherwise keep the newest-first order (stable)
      .sort((a, b) => Number(b.role === "default") - Number(a.role === "default") || a.i - b.i)
      .map(({ r, role }) => ({ ...r, model_role: role }));
    return { source: "contract_records", default_model_id: DEFAULT_REGIME_MODEL, items };
  });

  app.get<{ Querystring: SeriesFilter & { from?: string; to?: string; limit: number } }>(
    "/regimes/history",
    {
      schema: querySchema({
        ...seriesSchema,
        from: timestampSchema,
        to: timestampSchema,
        limit: { type: "integer", minimum: 1, maximum: 10000, default: 2000 },
      }),
    },
    async (req) => {
      const f = req.query;
      const from = parseTs("from", f.from);
      const to = parseTs("to", f.to);
      if (from && to && Date.parse(to) <= Date.parse(from)) throw badRequest("to must be after from");
      // Resolve one series: the filters given, completed by the default model's most recently
      // classified series (an alternative model only when no default-model series matches).
      const q0 = new Params();
      const series = (
        await db.query<{ instrument_id: string; timeframe: string; model_id: string; model_version: string }>(
          `SELECT instrument_id, timeframe, model_id, model_version FROM regime_observations
           WHERE ${seriesWhere(q0, f).join(" AND ")}
           ORDER BY (model_id = ${q0.p(DEFAULT_REGIME_MODEL)}) DESC, feature_timestamp DESC, classified_at DESC LIMIT 1`,
          q0.values,
        )
      )[0];
      if (!series) return { series: null, observations: [], transitions: [], label_stats: [], truncated: false };
      const q = new Params();
      const conds = seriesWhere(q, series);
      if (from) conds.push(`feature_timestamp >= ${q.p(from)}::timestamptz`);
      if (to) conds.push(`feature_timestamp < ${q.p(to)}::timestamptz`);
      const where = conds.join(" AND ");
      const obs = await db.query(
        `SELECT * FROM (
           SELECT feature_timestamp, regime_id, regime_label, trend_state, volatility_state, momentum_state,
                  liquidity_state, confidence, in_warmup
           FROM regime_observations WHERE ${where} ORDER BY feature_timestamp DESC LIMIT ${q.p(f.limit + 1)}
         ) t ORDER BY feature_timestamp`,
        q.values,
      );
      const truncated = obs.length > f.limit;
      if (truncated) obs.shift();
      const range =
        obs.length > 0 ? { start: obs[0]?.feature_timestamp, end: obs[obs.length - 1]?.feature_timestamp } : null;
      const q2 = new Params();
      const tConds = seriesWhere(q2, series);
      if (range) {
        tConds.push(`transition_time >= ${q2.p(range.start)}`, `transition_time <= ${q2.p(range.end)}`);
      }
      const transitions = await db.query(
        `SELECT transition_time, from_label, to_label, previous_started_at, previous_dwell_bars, gap_bars, confidence
         FROM regime_transitions WHERE ${tConds.join(" AND ")} ORDER BY transition_time`,
        q2.values,
      );
      const q3 = new Params();
      const sConds = seriesWhere(q3, series);
      if (range) sConds.push(`feature_timestamp >= ${q3.p(range.start)}`, `feature_timestamp <= ${q3.p(range.end)}`);
      const stats = await db.query(
        `SELECT regime_label, count(*) AS bars, avg(confidence) AS avg_confidence,
                count(*) FILTER (WHERE in_warmup) AS warmup_bars
         FROM regime_observations WHERE ${sConds.join(" AND ")} GROUP BY regime_label ORDER BY bars DESC`,
        q3.values,
      );
      return { series, range, truncated, observations: obs, transitions, label_stats: stats };
    },
  );
}
