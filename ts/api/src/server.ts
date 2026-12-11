/** Fastify application: routes, consistent error JSON, security headers, static dashboard. */
import { readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, extname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { ContractValidator } from "@quantlab/contracts";
import Fastify, { type FastifyError, type FastifyInstance } from "fastify";
import type { ApiConfig } from "./config.js";
import type { Ctx } from "./context.js";
import { OutboundValidator } from "./contracts.js";
import { type AuditEntry, appendAudit, createReadDb, type ReadDb } from "./db.js";
import { ApiError, type ErrorBody, isDbUnavailable } from "./http.js";
import { loggerOptions, redact } from "./log.js";
import { aiRoutes } from "./routes/ai.js";
import { contractRoutes } from "./routes/contracts.js";
import { executionRoutes } from "./routes/execution.js";
import { healthRoutes } from "./routes/health.js";
import { marketRoutes } from "./routes/market.js";
import { newsRoutes } from "./routes/news.js";
import { regimeRoutes } from "./routes/regimes.js";
import { researchRoutes } from "./routes/research.js";
import { riskRoutes } from "./routes/risk.js";
import { strategyRoutes } from "./routes/strategies.js";

export const PUBLIC_DIR = resolve(dirname(fileURLToPath(import.meta.url)), "..", "public");

const CONTENT_TYPES: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".ico": "image/x-icon",
};

export const CSP = [
  "default-src 'none'",
  "script-src 'self'",
  "style-src 'self'",
  "img-src 'self' data:",
  "connect-src 'self'",
  "font-src 'self'",
  "base-uri 'none'",
  "form-action 'none'",
  "frame-ancestors 'none'",
].join("; ");

/** Static files are loaded once into memory from an allow-list built at startup (no path traversal). */
function loadStatic(dir: string): Map<string, { body: Buffer; type: string }> {
  const files = new Map<string, { body: Buffer; type: string }>();
  const walk = (rel: string) => {
    for (const name of readdirSync(join(dir, rel))) {
      if (name.startsWith(".")) continue;
      const relPath = rel ? `${rel}/${name}` : name;
      const full = join(dir, relPath);
      if (statSync(full).isDirectory()) walk(relPath);
      else {
        const type = CONTENT_TYPES[extname(name)];
        if (type) files.set(relPath, { body: readFileSync(full), type });
      }
    }
  };
  walk("");
  return files;
}

export interface ServerDeps {
  db?: ReadDb;
  appendAudit?: (entry: AuditEntry) => Promise<number>;
  now?: () => Date;
  logger?: boolean;
}

export async function buildServer(config: ApiConfig, deps: ServerDeps = {}): Promise<FastifyInstance> {
  const app = Fastify({
    logger: deps.logger === false ? false : loggerOptions(config.logLevel),
    // Unknown query parameters are rejected (not silently dropped); types are coerced from strings.
    ajv: { customOptions: { removeAdditional: false, coerceTypes: "array", useDefaults: true, allErrors: true } },
    bodyLimit: 16 * 1024,
    requestIdHeader: false,
  });
  const db = deps.db ?? createReadDb(config.databaseUrl, config.statementTimeoutMs);
  const ctx: Ctx = {
    config,
    db,
    contracts: new OutboundValidator(new ContractValidator(), (type, key, errors) =>
      app.log.warn({ contract_type: type, record_key: key, errors }, "contract payload failed outbound validation"),
    ),
    appendAudit: deps.appendAudit ?? ((e) => appendAudit(config.databaseUrl, e)),
    now: deps.now ?? (() => new Date()),
    log: app.log,
  };
  if (!deps.db) app.addHook("onClose", async () => db.close());

  app.addHook("onSend", async (req, reply, payload) => {
    reply.header("X-Content-Type-Options", "nosniff");
    reply.header("Referrer-Policy", "no-referrer");
    reply.header("X-Frame-Options", "DENY");
    reply.header("Content-Security-Policy", CSP);
    reply.header("Cross-Origin-Resource-Policy", "same-origin");
    if (!reply.hasHeader("Cache-Control")) reply.header("Cache-Control", "no-store");
    void req;
    return payload;
  });

  app.setErrorHandler((err: FastifyError, req, reply) => {
    let status = 500;
    let body: ErrorBody["error"];
    if (err instanceof ApiError) {
      status = err.statusCode;
      body = { code: err.code, message: err.message, ...(err.details === undefined ? {} : { details: err.details }) };
    } else if (err.validation) {
      status = 400;
      body = {
        code: "invalid_params",
        message: `invalid ${err.validationContext ?? "request"}: ${err.message}`,
        details: err.validation.map((v) => ({
          path: v.instancePath || "",
          message: v.message,
          ...(v.params && "additionalProperty" in v.params ? { parameter: v.params.additionalProperty } : {}),
        })),
      };
    } else if ((err as { code?: unknown }).code === "42P01") {
      // undefined_table: an engine migration this route reads has not been applied yet
      status = 503;
      body = { code: "not_migrated", message: "a table this endpoint reads does not exist (migration not applied)" };
    } else if (isDbUnavailable(err)) {
      status = 503;
      body = { code: "db_unavailable", message: "database unavailable" };
    } else if (typeof err.statusCode === "number" && err.statusCode >= 400 && err.statusCode < 500) {
      status = err.statusCode;
      body = { code: (err.code ?? "bad_request").toLowerCase(), message: err.message };
    } else {
      body = { code: "internal_error", message: "internal error" };
    }
    if (status >= 500) req.log.error({ err: redact(err) }, "request failed");
    reply.code(status).send({ error: body, request_id: req.id } satisfies ErrorBody);
  });

  app.setNotFoundHandler((req, reply) => {
    reply.code(404).send({
      error: { code: "not_found", message: `no route ${req.method} ${req.url.split("?")[0]}` },
      request_id: req.id,
    } satisfies ErrorBody);
  });

  healthRoutes(app, ctx);
  contractRoutes(app, ctx);
  marketRoutes(app, ctx);
  newsRoutes(app, ctx);
  researchRoutes(app, ctx);
  regimeRoutes(app, ctx);
  strategyRoutes(app, ctx);
  riskRoutes(app, ctx);
  executionRoutes(app, ctx);
  aiRoutes(app, ctx);

  const files = loadStatic(PUBLIC_DIR);
  const sendFile = (name: string) => {
    const f = files.get(name);
    if (!f) throw new ApiError(404, "not_found", "no such file");
    return f;
  };
  app.get("/", async (_req, reply) => {
    const f = sendFile("index.html");
    reply.header("Cache-Control", "no-cache").type(f.type).send(f.body);
  });
  app.get<{ Params: { "*": string } }>("/static/*", async (req, reply) => {
    const f = sendFile(req.params["*"]);
    reply.header("Cache-Control", "no-cache").type(f.type).send(f.body);
  });
  return app;
}
