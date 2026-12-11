/**
 * Contract records (`contract_records`, append-only) and outbound validation.
 *
 * Every contract payload the API returns - from `contract_records` or from an engine table's
 * `payload` column - is validated against the canonical JSON Schema first. An invalid payload is
 * never served: it is replaced by `null` with the validation errors, and a warning is logged.
 */
import { CONTRACT_TITLES, ContractValidationError, type ContractValidator } from "@quantlab/contracts";
import type { ReadDb } from "./db.js";
import { type Cursor, page, tsText } from "./http.js";

export const CONTRACT_TYPES: ReadonlySet<string> = new Set(CONTRACT_TITLES);

export interface Validation {
  valid: boolean;
  errors?: string[];
}

export interface Checked {
  payload: unknown;
  validation: Validation;
}

export type InvalidHook = (type: string, key: string, errors: string[]) => void;

export class OutboundValidator {
  constructor(
    private readonly validator: ContractValidator,
    private readonly onInvalid: InvalidHook = () => undefined,
  ) {}

  check(type: string, key: string, payload: unknown): Checked {
    try {
      this.validator.validate(type, payload);
      return { payload, validation: { valid: true } };
    } catch (err) {
      const errors = err instanceof ContractValidationError ? err.errors.slice(0, 20) : [String(err)];
      this.onInvalid(type, key, errors);
      return { payload: null, validation: { valid: false, errors } };
    }
  }
}

/** Tiny positional-parameter builder: `q.p(value)` returns `$n`. */
export class Params {
  readonly values: unknown[] = [];
  p(value: unknown): string {
    this.values.push(value);
    return `$${this.values.length}`;
  }
}

export interface ContractRecordOut {
  contract_type: string;
  record_key: string;
  schema_version: string;
  producer: string;
  payload_hash: string;
  created_at: string;
  payload: unknown;
  validation: Validation;
}

interface RecordRow extends Record<string, unknown> {
  contract_type: string;
  record_key: string;
  schema_version: string;
  producer: string;
  payload_hash: string;
  payload: unknown;
  created_ts: string;
}

const RECORD_COLUMNS = `contract_type, record_key, schema_version, producer, payload_hash, payload,
  ${tsText("created_at")} AS created_ts`;

function toOut(v: OutboundValidator, r: RecordRow): ContractRecordOut {
  const c = v.check(r.contract_type, r.record_key, r.payload);
  return {
    contract_type: r.contract_type,
    record_key: r.record_key,
    schema_version: r.schema_version,
    producer: r.producer,
    payload_hash: r.payload_hash,
    created_at: r.created_ts,
    payload: c.payload,
    validation: c.validation,
  };
}

export interface ListOptions {
  limit: number;
  before?: Cursor | undefined;
  /** Extra SQL predicates over `payload`, built with the same Params instance. */
  where?: (q: Params) => string[];
}

/** Newest first (created_at DESC, record_key DESC), keyset-paginated. */
export async function listContracts(db: ReadDb, v: OutboundValidator, type: string, opts: ListOptions) {
  const q = new Params();
  const conds = [`contract_type = ${q.p(type)}`];
  if (opts.before)
    conds.push(`(created_at, record_key) < (${q.p(opts.before.ts)}::timestamptz, ${q.p(opts.before.key)})`);
  if (opts.where) conds.push(...opts.where(q));
  const rows = await db.query<RecordRow>(
    `SELECT ${RECORD_COLUMNS} FROM contract_records WHERE ${conds.join(" AND ")}
     ORDER BY created_at DESC, record_key DESC LIMIT ${q.p(opts.limit + 1)}`,
    q.values,
  );
  const p = page(rows, opts.limit, (r) => ({ ts: r.created_ts, key: r.record_key }));
  return { items: p.items.map((r) => toOut(v, r)), page: p.page };
}

export async function getContract(db: ReadDb, v: OutboundValidator, type: string, key: string) {
  const rows = await db.query<RecordRow>(
    `SELECT ${RECORD_COLUMNS} FROM contract_records WHERE contract_type = $1 AND record_key = $2`,
    [type, key],
  );
  const row = rows[0];
  return row ? toOut(v, row) : null;
}

/**
 * Latest record per group: `groupExpr` and `orderExpr` are SQL over `payload` (trusted constants,
 * never user input). Returns at most `limit` groups.
 */
export async function latestPerGroup(
  db: ReadDb,
  v: OutboundValidator,
  type: string,
  groupExpr: string,
  orderExpr: string,
  limit: number,
  where?: (q: Params) => string[],
) {
  const q = new Params();
  const conds = [`contract_type = ${q.p(type)}`, ...(where ? where(q) : [])];
  const rows = await db.query<RecordRow>(
    `SELECT * FROM (
       SELECT DISTINCT ON (${groupExpr}) ${RECORD_COLUMNS}, ${orderExpr} AS _order
       FROM contract_records WHERE ${conds.join(" AND ")}
       ORDER BY ${groupExpr}, ${orderExpr} DESC, created_at DESC
     ) t ORDER BY _order DESC LIMIT ${q.p(limit)}`,
    q.values,
  );
  return rows.map((r) => toOut(v, r));
}
