/**
 * PostgreSQL access.
 *
 * * `ReadDb`: a pool whose every session starts with `default_transaction_read_only = on`
 *   (set as a startup option, so it applies before any query), UTC time zone and a statement
 *   timeout. All GET routes use only this pool; any INSERT/UPDATE/DELETE/DDL on it fails.
 * * `appendKillSwitchAudit`: the single write path of the API (one INSERT into the append-only
 *   `audit_logs` table), on a short-lived dedicated connection.
 */
import pg from "pg";

/** BIGINT counts are returned as JS numbers (exact below 2^53); NUMERIC stays a string. */
const INT8_OID = 20;
const types = {
  getTypeParser(oid: number, format?: "text" | "binary") {
    if (oid === INT8_OID && format !== "binary") {
      return (v: string) => {
        const n = Number(v);
        return Number.isSafeInteger(n) ? n : v;
      };
    }
    return pg.types.getTypeParser(oid, format);
  },
};

export interface ReadDb {
  query<R extends Record<string, unknown> = Record<string, unknown>>(sql: string, params?: unknown[]): Promise<R[]>;
  close(): Promise<void>;
}

export function createReadDb(databaseUrl: string, statementTimeoutMs: number): ReadDb {
  const pool = new pg.Pool({
    connectionString: databaseUrl,
    max: 8,
    idleTimeoutMillis: 30_000,
    connectionTimeoutMillis: 5_000,
    application_name: "quantlab.api.read",
    options: `-c default_transaction_read_only=on -c statement_timeout=${statementTimeoutMs} -c TimeZone=UTC`,
    types,
  } as pg.PoolConfig);
  // An idle client error must not crash the process; the next query reports it.
  pool.on("error", () => undefined);
  return {
    async query<R extends Record<string, unknown>>(sql: string, params: unknown[] = []) {
      const res = await pool.query<R>(sql, params);
      return res.rows;
    },
    close: () => pool.end(),
  };
}

export interface AuditEntry {
  actorType: "human" | "system";
  actorId: string;
  action: string;
  subjectType: string;
  subjectId: string;
  details: Record<string, unknown>;
}

/** Append one audit_logs row in its own connection/transaction. Returns the audit id. */
export async function appendAudit(databaseUrl: string, entry: AuditEntry): Promise<number> {
  const client = new pg.Client({
    connectionString: databaseUrl,
    connectionTimeoutMillis: 5_000,
    application_name: "quantlab.api.audit",
    options: "-c statement_timeout=5000 -c TimeZone=UTC",
    types,
  } as pg.ClientConfig);
  await client.connect();
  try {
    const res = await client.query<{ audit_id: number }>(
      `INSERT INTO audit_logs (actor_type, actor_id, action, subject_type, subject_id, details)
       VALUES ($1, $2, $3, $4, $5, $6::jsonb) RETURNING audit_id`,
      [entry.actorType, entry.actorId, entry.action, entry.subjectType, entry.subjectId, JSON.stringify(entry.details)],
    );
    const row = res.rows[0];
    if (!row) throw new Error("audit insert returned no row");
    return Number(row.audit_id);
  } finally {
    await client.end();
  }
}
