/** Structured JSON logging (pino via Fastify) with secret redaction, mirroring quantlab.common.log. */

export const REDACTED = "***REDACTED***";
const SECRET_KEY_RE = /(api[_-]?key|secret|token|password|signature|authorization|cookie)/i;
const SECRET_VALUE_RE = /(sk-ant-[A-Za-z0-9_-]{8,}|postgres(ql)?:\/\/[^:@\s/]+:[^@\s]+@)/g;

/** Recursively redact secret-looking keys and values (DB URLs with passwords, API keys). */
export function redact(value: unknown, key?: string, depth = 0): unknown {
  if (key !== undefined && SECRET_KEY_RE.test(key)) return REDACTED;
  if (typeof value === "string") return value.replace(SECRET_VALUE_RE, REDACTED);
  if (depth > 8 || value === null || typeof value !== "object") return value;
  if (Array.isArray(value)) return value.map((v) => redact(v, undefined, depth + 1));
  if (value instanceof Error) {
    return { type: value.name, message: redact(value.message), stack: redact(value.stack ?? "") };
  }
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(value)) out[k] = redact(v, k, depth + 1);
  return out;
}

/** Logger options for Fastify (pino): JSON lines, UTC ISO time, redaction on every record. */
export function loggerOptions(level: string) {
  return {
    level,
    base: { service: "quantlab.api" },
    timestamp: () => `,"ts":"${new Date().toISOString()}"`,
    formatters: {
      level: (label: string) => ({ level: label }),
      // req/res are left to their serializers below (which redact the URL); everything else is redacted.
      log: (obj: Record<string, unknown>) =>
        Object.fromEntries(Object.entries(obj).map(([k, v]) => [k, k === "req" || k === "res" ? v : redact(v, k)])),
    },
    hooks: {
      logMethod(this: unknown, args: unknown[], method: (...a: unknown[]) => void) {
        method.apply(
          this,
          args.map((a) => (typeof a === "string" ? redact(a) : a)),
        );
      },
    },
    serializers: {
      req: (req: { method: string; url: string; id: string }) => ({
        method: req.method,
        url: String(redact(req.url)),
        id: req.id,
      }),
      res: (res: { statusCode: number }) => ({ statusCode: res.statusCode }),
    },
  };
}
