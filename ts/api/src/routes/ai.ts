/** AI layer read endpoints: AI outputs with review status, and AI-drafted contracts. */
import type { FastifyInstance } from "fastify";
import type { Ctx } from "../context.js";
import { cursorSchema, decodeCursor, enumSchema, idSchema, limitSchema, querySchema } from "../http.js";
import { tableList } from "../tables.js";

type Q = { status?: string; task_type?: string; contract_type?: string; limit: number; before?: string };

export function aiRoutes(app: FastifyInstance, ctx: Ctx) {
  const { db, contracts } = ctx;

  app.get<{ Querystring: Q }>(
    "/ai/outputs",
    {
      schema: querySchema({
        status: enumSchema(["draft", "reviewed", "accepted", "rejected"]),
        task_type: idSchema,
        limit: limitSchema,
        before: cursorSchema,
      }),
    },
    async (req) =>
      tableList(db, contracts, {
        from: "ai_outputs",
        columns:
          "output_id, provider, model, task_type, prompt_id, prompt_version, status, created_at, reviewed_by, reviewed_at",
        keyCol: "output_id",
        tsCol: "created_at",
        payload: { col: "payload", type: "AIOutputRecord" },
        equals: { status: req.query.status, task_type: req.query.task_type },
        limit: req.query.limit,
        before: decodeCursor(req.query.before),
      }),
  );

  // Contract records drafted by the AI layer, with the current review state of their AI output.
  app.get<{ Querystring: Q }>(
    "/ai/drafts",
    {
      schema: querySchema({
        contract_type: { type: "string", pattern: "^[A-Za-z]{1,64}$" },
        status: enumSchema(["draft", "reviewed", "accepted", "rejected"]),
        limit: limitSchema,
        before: cursorSchema,
      }),
    },
    async (req) =>
      tableList(db, contracts, {
        from: "contract_records cr JOIN ai_outputs ao ON ao.output_id = cr.payload->>'ai_output_id'",
        columns: `cr.contract_type, cr.record_key, cr.producer, cr.created_at, ao.output_id AS ai_output_id,
          ao.task_type, ao.status AS ai_output_status, ao.reviewed_by, ao.reviewed_at, ao.provider, ao.model`,
        keyCol: "cr.record_key",
        tsCol: "cr.created_at",
        equals: { "cr.contract_type": req.query.contract_type, "ao.status": req.query.status },
        limit: req.query.limit,
        before: decodeCursor(req.query.before),
      }),
  );
}
