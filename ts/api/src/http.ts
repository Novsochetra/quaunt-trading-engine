/** Error type, consistent error JSON, query-parameter schemas, timestamps and keyset cursors. */

export class ApiError extends Error {
  constructor(
    public readonly statusCode: number,
    public readonly code: string,
    message: string,
    public readonly details?: unknown,
  ) {
    super(message);
  }
}

export interface ErrorBody {
  error: { code: string; message: string; details?: unknown };
  request_id: string;
}

export const notFound = (what: string) => new ApiError(404, "not_found", `${what} not found`);
export const badRequest = (message: string, details?: unknown) => new ApiError(400, "invalid_params", message, details);

/** SQLSTATE classes / node errors meaning "database unreachable" (-> 503, not 500). */
export function isDbUnavailable(err: unknown): boolean {
  const e = err as { code?: unknown; message?: unknown };
  const code = typeof e?.code === "string" ? e.code : "";
  if (["ECONNREFUSED", "ENOTFOUND", "ETIMEDOUT", "ECONNRESET", "EHOSTUNREACH", "57P01", "57P03"].includes(code))
    return true;
  if (code.startsWith("08")) return true;
  return (
    typeof e?.message === "string" && /timeout exceeded when trying to connect|Connection terminated/i.test(e.message)
  );
}

// ---------------------------------------------------------------- query parameter schemas
export const MAX_LIMIT = 500;
export const limitSchema = { type: "integer", minimum: 1, maximum: MAX_LIMIT, default: 50 } as const;
export const cursorSchema = { type: "string", minLength: 1, maxLength: 512, pattern: "^[A-Za-z0-9_-]+$" } as const;
/** ISO-8601 date or date-time; a time must carry 'Z' or an explicit offset (no naive times). */
export const timestampSchema = {
  type: "string",
  maxLength: 40,
  pattern: "^\\d{4}-\\d{2}-\\d{2}(T\\d{2}:\\d{2}(:\\d{2}(\\.\\d{1,9})?)?(Z|[+-]\\d{2}:\\d{2}))?$",
} as const;
export const idSchema = { type: "string", minLength: 1, maxLength: 200, pattern: "^[A-Za-z0-9_.:@+-]+$" } as const;
export const enumSchema = (values: readonly string[]) => ({ type: "string", enum: [...values] }) as const;

export function querySchema(properties: Record<string, unknown>) {
  return { querystring: { type: "object", additionalProperties: false, properties } };
}

/** Parse a validated timestamp parameter to a UTC ISO string (date-only = 00:00Z). */
export function parseTs(name: string, raw: string | undefined): string | undefined {
  if (raw === undefined) return undefined;
  const iso = raw.length === 10 ? `${raw}T00:00:00Z` : raw;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) throw badRequest(`${name} is not a valid timestamp`);
  return d.toISOString();
}

// ---------------------------------------------------------------- keyset cursors
/** SQL expression rendering a timestamptz with microseconds in UTC, used as cursor value. */
export const tsText = (col: string) => `to_char(${col} AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')`;

export interface Cursor {
  ts: string;
  key: string;
}

export function encodeCursor(c: Cursor): string {
  return Buffer.from(JSON.stringify([c.ts, c.key]), "utf8").toString("base64url");
}

export function decodeCursor(raw: string | undefined): Cursor | undefined {
  if (raw === undefined) return undefined;
  try {
    const v = JSON.parse(Buffer.from(raw, "base64url").toString("utf8")) as unknown;
    if (
      Array.isArray(v) &&
      v.length === 2 &&
      typeof v[0] === "string" &&
      typeof v[1] === "string" &&
      /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$/.test(v[0]) &&
      v[1].length <= 300
    ) {
      return { ts: v[0], key: v[1] };
    }
  } catch {
    // fall through
  }
  throw badRequest("before is not a valid cursor (use page.next_before from a previous response)");
}

/** Page envelope: `rows` were fetched with limit+1 to know whether another page exists. */
export function page<T>(
  rows: T[],
  limit: number,
  cursorOf: (row: T) => Cursor,
): { items: T[]; page: { limit: number; next_before: string | null } } {
  const items = rows.slice(0, limit);
  const last = items[items.length - 1];
  const next = rows.length > limit && last !== undefined ? encodeCursor(cursorOf(last)) : null;
  return { items, page: { limit, next_before: next } };
}
