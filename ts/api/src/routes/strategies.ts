/** Engine 05/06 read endpoints over contract records: strategies, versions, validation, approvals. */
import type { FastifyInstance } from "fastify";
import type { Ctx } from "../context.js";
import { latestPerGroup, listContracts, type Params } from "../contracts.js";
import { cursorSchema, decodeCursor, enumSchema, idSchema, limitSchema, notFound, querySchema } from "../http.js";
import { tableList } from "../tables.js";

const BACKTEST_COLUMNS = `run_id, request_id, strategy_id, version, engine, purpose, status, time_start, time_end,
  trade_count, metrics, cost_assumptions, initial_capital, random_seed, code_commit, param_search_id, error, created_by,
  created_at`;

/** Engine tables added by later migrations: undefined_table (42P01) yields null instead of an error. */
async function optional<T>(fn: () => Promise<T>): Promise<T | null> {
  try {
    return await fn();
  } catch (err) {
    if ((err as { code?: string }).code === "42P01") return null;
    throw err;
  }
}

const STAGES = [
  "research_candidate",
  "exploratory_backtest",
  "methodology_review",
  "out_of_sample_validation",
  "walk_forward_validation",
  "paper_trading",
  "human_approval",
  "controlled_live_eligible",
  "rejected",
  "paused",
  "retired",
] as const;

/** Predicate on payload.strategy.strategy_id (most lifecycle contracts carry a StrategyRef). */
const byStrategy =
  (id: string | undefined, extra: Record<string, string | undefined> = {}) =>
  (q: Params) => {
    const c: string[] = [];
    if (id) c.push(`payload->'strategy'->>'strategy_id' = ${q.p(id)}`);
    for (const [field, value] of Object.entries(extra)) {
      if (value !== undefined) c.push(`payload->>'${field}' = ${q.p(value)}`);
    }
    return c;
  };

type ListQ = { strategy_id?: string; limit: number; before?: string } & Record<string, unknown>;

export function strategyRoutes(app: FastifyInstance, ctx: Ctx) {
  const { db, contracts } = ctx;

  app.get<{ Querystring: { stage?: string; family?: string; limit: number } }>(
    "/strategies",
    {
      schema: querySchema({
        stage: enumSchema(STAGES),
        family: enumSchema(["trend_following", "mean_reversion", "breakout", "momentum", "event_driven"]),
        limit: { ...limitSchema, default: 100 },
      }),
    },
    async (req) => {
      const { stage, family } = req.query;
      const latest = await latestPerGroup(
        db,
        contracts,
        "StrategySpecification",
        "payload->>'strategy_id'",
        "created_at",
        req.query.limit,
        (q) => {
          const c: string[] = [];
          if (stage) c.push(`payload->>'stage' = ${q.p(stage)}`);
          if (family) c.push(`payload->>'family' = ${q.p(family)}`);
          return c;
        },
      );
      const counts = await db.query<{ strategy_id: string; versions: number; candidates: number; reports: number }>(
        `SELECT s.strategy_id,
                count(*) FILTER (WHERE contract_type = 'StrategySpecification') AS versions,
                count(*) FILTER (WHERE contract_type = 'StrategyCandidate') AS candidates,
                count(*) FILTER (WHERE contract_type = 'ValidationReport') AS reports
         FROM (SELECT contract_type, COALESCE(payload->>'strategy_id', payload->'strategy'->>'strategy_id') AS strategy_id
               FROM contract_records
               WHERE contract_type IN ('StrategySpecification', 'StrategyCandidate', 'ValidationReport')) s
         WHERE s.strategy_id = ANY($1) GROUP BY s.strategy_id`,
        [latest.map((r) => (r.payload as { strategy_id?: string } | null)?.strategy_id ?? r.record_key.split("@")[0])],
      );
      const byId = new Map(counts.map((c) => [c.strategy_id, c]));
      return {
        items: latest.map((r) => {
          const id = (r.payload as { strategy_id?: string } | null)?.strategy_id ?? r.record_key.split("@")[0] ?? "";
          const c = byId.get(id);
          return {
            strategy_id: id,
            latest: r,
            version_count: c?.versions ?? 0,
            candidate_count: c?.candidates ?? 0,
            validation_report_count: c?.reports ?? 0,
          };
        }),
      };
    },
  );

  app.get<{ Params: { id: string } }>(
    "/strategies/:id/versions",
    { schema: { params: { type: "object", properties: { id: idSchema }, required: ["id"] }, ...querySchema({}) } },
    async (req) => {
      const id = req.params.id;
      const specs = await listContracts(db, contracts, "StrategySpecification", {
        limit: 200,
        where: (q) => [`payload->>'strategy_id' = ${q.p(id)}`],
      });
      if (specs.items.length === 0) throw notFound(`strategy ${id}`);
      const related = async (type: string) =>
        (await listContracts(db, contracts, type, { limit: 100, where: byStrategy(id) })).items;
      return {
        strategy_id: id,
        versions: specs.items,
        candidates: await related("StrategyCandidate"),
        backtest_requests: await related("BacktestRequest"),
        validation_reports: await related("ValidationReport"),
        approvals: await related("StrategyApproval"),
        permissions: await related("TradingPermission"),
        // Engine 05 tables (0500_strategy_research.sql); null when not migrated.
        backtest_runs: await optional(() =>
          db.query(
            `SELECT ${BACKTEST_COLUMNS} FROM backtest_runs WHERE strategy_id = $1 ORDER BY created_at DESC, run_id DESC LIMIT 200`,
            [id],
          ),
        ),
        rejections: await optional(() =>
          db.query(
            `SELECT rejection_id, version, reason, evidence, actor, created_at FROM strategy_version_rejections
             WHERE strategy_id = $1 ORDER BY created_at DESC`,
            [id],
          ),
        ),
      };
    },
  );

  const list = (path: string, type: string, extraFilters: Record<string, readonly string[]>) => {
    const extra = Object.fromEntries(Object.entries(extraFilters).map(([k, v]) => [k, enumSchema(v)]));
    app.get<{ Querystring: ListQ }>(
      path,
      { schema: querySchema({ strategy_id: idSchema, ...extra, limit: limitSchema, before: cursorSchema }) },
      async (req) => {
        const fields = Object.fromEntries(
          Object.keys(extraFilters).map((k) => [k, req.query[k] as string | undefined]),
        );
        return listContracts(db, contracts, type, {
          limit: req.query.limit,
          before: decodeCursor(req.query.before),
          where: byStrategy(req.query.strategy_id, fields),
        });
      },
    );
  };
  list("/strategies/candidates", "StrategyCandidate", {});
  list("/validation/reports", "ValidationReport", { decision: ["pass", "fail", "needs_more_research"] });
  list("/validation/approvals", "StrategyApproval", {
    decision: ["approved", "rejected", "paused", "returned_for_research"],
  });
  list("/validation/permissions", "TradingPermission", { mode: ["paper", "live"] });

  app.get<{ Querystring: { strategy_id?: string; status?: string; purpose?: string; limit: number; before?: string } }>(
    "/strategies/backtests",
    {
      schema: querySchema({
        strategy_id: idSchema,
        status: enumSchema(["completed", "failed"]),
        purpose: enumSchema(["exploration", "param_search", "validation", "report"]),
        limit: limitSchema,
        before: cursorSchema,
      }),
    },
    async (req) =>
      tableList(db, contracts, {
        from: "backtest_runs",
        columns: BACKTEST_COLUMNS,
        keyCol: "run_id",
        tsCol: "created_at",
        payload: { col: "request", type: "BacktestRequest" },
        equals: { strategy_id: req.query.strategy_id, status: req.query.status, purpose: req.query.purpose },
        limit: req.query.limit,
        before: decodeCursor(req.query.before),
      }),
  );
}
