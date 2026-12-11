/**
 * Engine 06 risk endpoints. Read: policies, assessments, kill switch status.
 * The ONLY write endpoint of the API is POST /risk/kill-switch/engage (emergency stop). There is
 * intentionally no disengage, policy, approval, strategy or order endpoint.
 */
import type { FastifyInstance, FastifyRequest } from "fastify";
import type { Ctx } from "../context.js";
import { ApiError, cursorSchema, decodeCursor, enumSchema, idSchema, limitSchema, querySchema } from "../http.js";
import { engageFile, KILL_SWITCH_FILENAME, readKillSwitch } from "../killswitch.js";
import { redact } from "../log.js";
import { tableList } from "../tables.js";

export const ENGAGE_CONFIRMATION = "ENGAGE";

interface EngageBody {
  actor_id: string;
  reason: string;
  confirm: string;
}

/** Reject cross-site browser requests: an Origin header, when sent, must match the Host. */
function assertSameOrigin(req: FastifyRequest) {
  const origin = req.headers.origin;
  if (origin === undefined) return;
  let host: string;
  try {
    host = new URL(origin).host;
  } catch {
    throw new ApiError(403, "forbidden_origin", "invalid Origin header");
  }
  if (host !== req.headers.host) throw new ApiError(403, "forbidden_origin", "cross-origin requests are not allowed");
}

export function riskRoutes(app: FastifyInstance, ctx: Ctx) {
  const { db, contracts } = ctx;

  app.get<{ Querystring: { policy_id?: string } }>(
    "/risk/policy",
    { schema: querySchema({ policy_id: idSchema }) },
    async (req) => {
      const rows = await db.query(
        `SELECT DISTINCT ON (policy_id) policy_id, version, limits, limits_hash, created_by_type, created_by_id,
                created_at, count(*) OVER (PARTITION BY policy_id) AS version_count
         FROM risk_policies WHERE ($1::text IS NULL OR policy_id = $1)
         ORDER BY policy_id, version DESC`,
        [req.query.policy_id ?? null],
      );
      return { items: rows };
    },
  );

  app.get<{ Querystring: { decision?: string; limit: number; before?: string } }>(
    "/risk/assessments",
    {
      schema: querySchema({ decision: enumSchema(["approve", "reject"]), limit: limitSchema, before: cursorSchema }),
    },
    async (req) =>
      tableList(db, contracts, {
        from: "risk_assessments",
        columns: `assessment_id, subject_type, subject_id, policy_id, policy_version, decision, failed_checks,
          evaluated_at, recorded_at`,
        keyCol: "assessment_id",
        tsCol: "evaluated_at",
        payload: { col: "payload", type: "RiskAssessment" },
        equals: { decision: req.query.decision },
        limit: req.query.limit,
        before: decodeCursor(req.query.before),
      }),
  );

  app.get("/risk/kill-switch", { schema: querySchema({}) }, async () => readKillSwitch(db, ctx.config.dataDir));

  app.post<{ Body: EngageBody }>(
    "/risk/kill-switch/engage",
    {
      bodyLimit: 4096,
      schema: {
        ...querySchema({}),
        body: {
          type: "object",
          additionalProperties: false,
          required: ["actor_id", "reason", "confirm"],
          properties: {
            actor_id: { type: "string", minLength: 1, maxLength: 100, pattern: "^[A-Za-z0-9_.@-]+$" },
            reason: { type: "string", minLength: 3, maxLength: 500, pattern: "\\S" },
            confirm: { type: "string", const: ENGAGE_CONFIRMATION },
          },
        },
      },
      preValidation: async (req) => {
        assertSameOrigin(req);
        const ct = String(req.headers["content-type"] ?? "");
        if (!/^application\/json\b/i.test(ct)) {
          throw new ApiError(415, "unsupported_media_type", "Content-Type must be application/json");
        }
      },
    },
    async (req) => {
      const actorId = req.body.actor_id;
      const reason = req.body.reason.trim();
      const actor = `human:${actorId}`;
      let result: Awaited<ReturnType<typeof engageFile>>;
      try {
        result = await engageFile(ctx.config.dataDir, actor, reason, ctx.now());
      } catch (err) {
        req.log.error({ err: redact(err) }, "kill switch file could not be created");
        throw new ApiError(500, "engage_failed", "could not create the kill switch file; engage via CLI or `touch`");
      }
      // The file is the safety action; the audit row records who asked and why.
      let auditId: number | null = null;
      let auditError: string | null = null;
      try {
        auditId = await ctx.appendAudit({
          actorType: "human",
          actorId,
          action: "kill_switch.engage",
          subjectType: "risk_kill_switch",
          subjectId: `file:${KILL_SWITCH_FILENAME}`,
          details: {
            reason,
            via: "quantlab.api",
            file_created: result.file_created,
            already_present: result.already_present,
            engaged_at: result.engaged_at,
            remote_address: req.ip,
          },
        });
      } catch (err) {
        auditError = String(redact((err as Error).message));
        req.log.error({ err: redact(err) }, "kill switch engaged but audit log write failed");
      }
      req.log.warn({ actor, file_created: result.file_created, audit_id: auditId }, "KILL SWITCH ENGAGED via API");
      return {
        engaged: true,
        ...result,
        audit_logged: auditId !== null,
        audit_id: auditId,
        audit_error: auditError,
        kill_switch: await readKillSwitch(db, ctx.config.dataDir, 5),
      };
    },
  );
}
