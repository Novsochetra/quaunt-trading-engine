/** Engine 03 read endpoints over the research knowledge base tables (0300_research.sql). */
import type { FastifyInstance } from "fastify";
import type { Ctx } from "../context.js";
import { cursorSchema, decodeCursor, enumSchema, idSchema, limitSchema, querySchema } from "../http.js";
import { tableList } from "../tables.js";

type Q = Record<string, string | undefined> & { limit: number; before?: string };

export function researchRoutes(app: FastifyInstance, ctx: Ctx) {
  const { db, contracts } = ctx;

  app.get<{ Querystring: Q }>(
    "/research/questions",
    {
      schema: querySchema({
        status: enumSchema(["open", "in_progress", "answered", "abandoned"]),
        limit: limitSchema,
        before: cursorSchema,
      }),
    },
    async (req) =>
      tableList(db, contracts, {
        from: "research_questions q",
        columns: `q.question_id, q.title, q.description, q.observation, q.status, q.priority, q.tags, q.origin,
          q.ai_output_id, q.review_status, q.created_at, q.updated_at,
          (SELECT count(*) FROM hypotheses h WHERE h.question_id = q.question_id) AS hypothesis_count`,
        keyCol: "q.question_id",
        tsCol: "q.created_at",
        payload: { col: "q.payload", type: "ResearchQuestion" },
        equals: { "q.status": req.query.status },
        limit: req.query.limit,
        before: decodeCursor(req.query.before),
      }),
  );

  app.get<{ Querystring: Q }>(
    "/research/hypotheses",
    {
      schema: querySchema({
        status: enumSchema(["proposed", "testing", "accepted", "rejected", "inconclusive"]),
        question_id: idSchema,
        limit: limitSchema,
        before: cursorSchema,
      }),
    },
    async (req) =>
      tableList(db, contracts, {
        from: "hypotheses h",
        columns: `h.hypothesis_id, h.question_id, h.statement, h.stage, h.status, h.origin, h.ai_output_id,
          h.review_status, h.expected_direction, h.feature_refs, h.tags, h.created_at, h.updated_at,
          (SELECT count(*) FROM experiments x WHERE x.hypothesis_id = h.hypothesis_id) AS experiment_count`,
        keyCol: "h.hypothesis_id",
        tsCol: "h.created_at",
        payload: { col: "h.payload", type: "Hypothesis" },
        equals: { "h.status": req.query.status, "h.question_id": req.query.question_id },
        limit: req.query.limit,
        before: decodeCursor(req.query.before),
      }),
  );

  app.get<{ Querystring: Q }>(
    "/research/experiments",
    { schema: querySchema({ hypothesis_id: idSchema, limit: limitSchema, before: cursorSchema }) },
    async (req) =>
      tableList(db, contracts, {
        from: `experiments x LEFT JOIN LATERAL (
                 SELECT r.run_id, r.status, r.started_at, r.finished_at, r.sample_size, r.result_id, r.error,
                        count(*) OVER () AS run_count
                 FROM experiment_runs r WHERE r.experiment_id = x.experiment_id
                 ORDER BY r.started_at DESC LIMIT 1) lr ON TRUE`,
        columns: `x.experiment_id, x.hypothesis_id, x.method, x.symbol, x.market_type, x.timeframe, x.time_start,
          x.time_end, x.feature_refs, x.definition_hash, x.created_at,
          lr.run_id AS latest_run_id, lr.status AS latest_run_status, lr.started_at AS latest_run_started_at,
          lr.finished_at AS latest_run_finished_at, lr.sample_size AS latest_run_sample_size,
          lr.result_id AS latest_result_id, lr.error AS latest_run_error, COALESCE(lr.run_count, 0) AS run_count`,
        keyCol: "x.experiment_id",
        tsCol: "x.created_at",
        payload: { col: "x.payload", type: "ExperimentDefinition" },
        equals: { "x.hypothesis_id": req.query.hypothesis_id },
        limit: req.query.limit,
        before: decodeCursor(req.query.before),
      }),
  );

  app.get<{ Querystring: Q }>(
    "/research/findings",
    {
      schema: querySchema({
        conclusion: enumSchema(["accepted", "rejected", "inconclusive"]),
        hypothesis_id: idSchema,
        limit: limitSchema,
        before: cursorSchema,
      }),
    },
    async (req) =>
      tableList(db, contracts, {
        from: "research_findings f JOIN hypotheses h ON h.hypothesis_id = f.hypothesis_id",
        columns: `f.finding_id, f.hypothesis_id, h.statement AS hypothesis_statement, f.conclusion, f.evidence_type,
          f.decided_by_type, f.decided_by_id, f.result_ids, f.critique_ids, f.review_status, f.created_at`,
        keyCol: "f.finding_id",
        tsCol: "f.created_at",
        payload: { col: "f.payload", type: "ResearchFinding" },
        equals: { "f.conclusion": req.query.conclusion, "f.hypothesis_id": req.query.hypothesis_id },
        limit: req.query.limit,
        before: decodeCursor(req.query.before),
      }),
  );
}
