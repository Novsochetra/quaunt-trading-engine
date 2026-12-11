/** Keyset-paginated listing of engine tables whose `payload` column holds a contract. */
import { type OutboundValidator, Params } from "./contracts.js";
import type { ReadDb } from "./db.js";
import { type Cursor, page, tsText } from "./http.js";

export interface TableListSpec {
  /** FROM clause (trusted constant), e.g. `research_findings f JOIN hypotheses h USING (hypothesis_id)`. */
  from: string;
  /** Selected columns (trusted constant). Must not include the payload column. */
  columns: string;
  keyCol: string;
  tsCol: string;
  /** Payload column and contract type, validated on the way out (omit when none). */
  payload?: { col: string; type: string };
  /** Equality filters: column -> value (undefined values are ignored). Columns are trusted constants. */
  equals?: Record<string, unknown>;
  limit: number;
  before?: Cursor | undefined;
}

export async function tableList(db: ReadDb, v: OutboundValidator, spec: TableListSpec) {
  const q = new Params();
  const conds = ["TRUE"];
  for (const [col, value] of Object.entries(spec.equals ?? {})) {
    if (value !== undefined) conds.push(`${col} = ${q.p(value)}`);
  }
  if (spec.before) {
    conds.push(`(${spec.tsCol}, ${spec.keyCol}) < (${q.p(spec.before.ts)}::timestamptz, ${q.p(spec.before.key)})`);
  }
  const payloadSel = spec.payload ? `, ${spec.payload.col} AS _payload` : "";
  const rows = await db.query<Record<string, unknown> & { _key: string; _cursor: string; _payload?: unknown }>(
    `SELECT ${spec.columns}${payloadSel}, ${spec.keyCol} AS _key, ${tsText(spec.tsCol)} AS _cursor
     FROM ${spec.from} WHERE ${conds.join(" AND ")}
     ORDER BY ${spec.tsCol} DESC, ${spec.keyCol} DESC LIMIT ${q.p(spec.limit + 1)}`,
    q.values,
  );
  const p = page(rows, spec.limit, (r) => ({ ts: r._cursor, key: r._key }));
  return {
    items: p.items.map(({ _key, _cursor: _c, _payload, ...r }) => {
      if (!spec.payload) return r;
      const chk = v.check(spec.payload.type, _key, _payload);
      return { ...r, contract: chk.payload, validation: chk.validation };
    }),
    page: p.page,
  };
}
