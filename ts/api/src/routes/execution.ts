/** Engine 07 read endpoints over contract records (paper/live execution outputs). Read only. */
import type { FastifyInstance } from "fastify";
import type { Ctx } from "../context.js";
import { latestPerGroup, listContracts, type Params } from "../contracts.js";
import { cursorSchema, decodeCursor, enumSchema, idSchema, limitSchema, querySchema } from "../http.js";

const MODES = ["paper", "live"] as const;
const ORDER_STATUSES = ["new", "submitted", "partially_filled", "filled", "cancelled", "rejected", "expired"] as const;

type Q = { strategy_id?: string; mode?: string; status?: string; limit: number; before?: string };

const where = (f: Q) => (q: Params) => {
  const c: string[] = [];
  if (f.strategy_id) c.push(`payload->'strategy'->>'strategy_id' = ${q.p(f.strategy_id)}`);
  if (f.mode) c.push(`payload->>'mode' = ${q.p(f.mode)}`);
  if (f.status) c.push(`payload->>'status' = ${q.p(f.status)}`);
  return c;
};

export function executionRoutes(app: FastifyInstance, ctx: Ctx) {
  const { db, contracts } = ctx;

  // Latest snapshot per (mode, instrument, strategy version).
  app.get<{ Querystring: Q }>(
    "/execution/positions",
    {
      schema: querySchema({
        mode: enumSchema(MODES),
        strategy_id: idSchema,
        limit: { ...limitSchema, default: 100 },
      }),
    },
    async (req) => ({
      items: await latestPerGroup(
        db,
        contracts,
        "PositionSnapshot",
        `payload->>'mode', payload->'instrument'->>'market_type', payload->'instrument'->>'symbol',
         payload->'strategy'->>'strategy_id', payload->'strategy'->>'strategy_version'`,
        "(payload->>'as_of')::timestamptz",
        req.query.limit,
        where(req.query),
      ),
    }),
  );

  const list = (path: string, type: string, filters: Record<string, unknown>) =>
    app.get<{ Querystring: Q }>(
      path,
      { schema: querySchema({ strategy_id: idSchema, ...filters, limit: limitSchema, before: cursorSchema }) },
      async (req) =>
        listContracts(db, contracts, type, {
          limit: req.query.limit,
          before: decodeCursor(req.query.before),
          where: where(req.query),
        }),
    );

  list("/execution/orders", "OrderRecord", { mode: enumSchema(MODES), status: enumSchema(ORDER_STATUSES) });
  list("/execution/outcomes", "TradeOutcome", { mode: enumSchema(["backtest", ...MODES]) });
  list("/execution/health", "StrategyHealthReport", {
    mode: enumSchema(MODES),
    status: enumSchema(["healthy", "watch", "degraded", "halted"]),
  });
  list("/execution/quality", "ExecutionQualityReport", { mode: enumSchema(MODES) });
  list("/execution/feedback", "ResearchFeedbackTask", {
    status: enumSchema(["open", "in_progress", "done", "wont_do"]),
  });
}
