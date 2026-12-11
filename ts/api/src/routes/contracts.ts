/** Generic contract record access: GET /contracts/:type and /contracts/:type/:key. */
import type { FastifyInstance } from "fastify";
import type { Ctx } from "../context.js";
import { CONTRACT_TYPES, getContract, listContracts } from "../contracts.js";
import { cursorSchema, decodeCursor, limitSchema, notFound, querySchema } from "../http.js";

const typeParam = { type: "string", minLength: 1, maxLength: 64, pattern: "^[A-Za-z]+$" } as const;
const keyParam = { type: "string", minLength: 1, maxLength: 300 } as const;

export function contractRoutes(app: FastifyInstance, ctx: Ctx) {
  app.get("/contracts", async () => ({ types: [...CONTRACT_TYPES].sort() }));

  app.get<{ Params: { type: string }; Querystring: { limit: number; before?: string } }>(
    "/contracts/:type",
    {
      schema: {
        params: { type: "object", properties: { type: typeParam }, required: ["type"] },
        ...querySchema({ limit: limitSchema, before: cursorSchema }),
      },
    },
    async (req) => {
      const { type } = req.params;
      if (!CONTRACT_TYPES.has(type)) throw notFound(`contract type ${type}`);
      return listContracts(ctx.db, ctx.contracts, type, {
        limit: req.query.limit,
        before: decodeCursor(req.query.before),
      });
    },
  );

  app.get<{ Params: { type: string; key: string } }>(
    "/contracts/:type/:key",
    {
      schema: {
        params: { type: "object", properties: { type: typeParam, key: keyParam }, required: ["type", "key"] },
        ...querySchema({}),
      },
    },
    async (req) => {
      const { type, key } = req.params;
      if (!CONTRACT_TYPES.has(type)) throw notFound(`contract type ${type}`);
      const rec = await getContract(ctx.db, ctx.contracts, type, key);
      if (!rec) throw notFound(`${type} ${key}`);
      return rec;
    },
  );
}
