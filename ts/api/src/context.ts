import type { FastifyBaseLogger } from "fastify";
import type { ApiConfig } from "./config.js";
import type { OutboundValidator } from "./contracts.js";
import type { AuditEntry, ReadDb } from "./db.js";

/** Dependencies shared by all route modules. */
export interface Ctx {
  config: ApiConfig;
  db: ReadDb;
  contracts: OutboundValidator;
  /** The only write: append an audit_logs row (injectable for tests). */
  appendAudit: (entry: AuditEntry) => Promise<number>;
  now: () => Date;
  log: FastifyBaseLogger;
}
