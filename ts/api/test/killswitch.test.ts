import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { FastifyInstance } from "fastify";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import type { ApiConfig } from "../src/config.js";
import { createReadDb, type ReadDb } from "../src/db.js";
import { KILL_SWITCH_FILENAME, readKillSwitch } from "../src/killswitch.js";
import { buildServer } from "../src/server.js";
import { createTestDb, type TestDb } from "./db.js";

let tdb: TestDb;
let app: FastifyInstance;
let dataDir: string;
let config: ApiConfig;

beforeAll(async () => {
  tdb = await createTestDb();
  dataDir = mkdtempSync(join(tmpdir(), "quantlab-api-ks-"));
  config = {
    databaseUrl: tdb.url,
    host: "127.0.0.1",
    port: 0,
    dataDir,
    logLevel: "silent",
    staleAfterHours: 48,
    statementTimeoutMs: 5000,
  };
  app = await buildServer(config, { logger: false, now: () => new Date("2026-01-05T12:00:00Z") });
});

afterAll(async () => {
  await app?.close();
  await tdb?.drop();
  rmSync(dataDir, { recursive: true, force: true });
});

beforeEach(() => rmSync(join(dataDir, KILL_SWITCH_FILENAME), { force: true }));

const engage = (payload: unknown, headers: Record<string, string> = {}) =>
  app.inject({
    method: "POST",
    url: "/risk/kill-switch/engage",
    headers: { "content-type": "application/json", ...headers },
    payload: typeof payload === "string" ? payload : JSON.stringify(payload),
  });

const auditRows = async () =>
  (
    await tdb.rw.query(
      "SELECT actor_type, actor_id, action, subject_type, subject_id, details FROM audit_logs ORDER BY audit_id",
    )
  ).rows;

describe("kill switch engage", () => {
  it("creates the KILL_SWITCH file (risk-engine format) and appends an audit row", async () => {
    const before = (await auditRows()).length;
    const res = await engage({ actor_id: "alice", reason: "exchange incident", confirm: "ENGAGE" });
    expect(res.statusCode).toBe(200);
    const body = res.json();
    expect(body).toMatchObject({ engaged: true, file_created: true, already_present: false, audit_logged: true });
    const file = join(dataDir, KILL_SWITCH_FILENAME);
    expect(existsSync(file)).toBe(true);
    expect(JSON.parse(readFileSync(file, "utf8"))).toEqual({
      engaged: true,
      reason: "exchange incident",
      actor: "human:alice",
      engaged_at: "2026-01-05T12:00:00.000Z",
    });
    const rows = await auditRows();
    expect(rows).toHaveLength(before + 1);
    expect(rows.at(-1)).toMatchObject({
      actor_type: "human",
      actor_id: "alice",
      action: "kill_switch.engage",
      subject_type: "risk_kill_switch",
      subject_id: "file:KILL_SWITCH",
      details: { reason: "exchange incident", via: "quantlab.api", file_created: true },
    });
    expect(body.kill_switch).toMatchObject({ engaged: true, source: "file", file_present: true });
    const status = (await app.inject({ method: "GET", url: "/risk/kill-switch" })).json();
    expect(status).toMatchObject({ engaged: true, source: "file", file_content: { reason: "exchange incident" } });
  });

  it("never overwrites an existing file but still audits the request", async () => {
    writeFileSync(join(dataDir, KILL_SWITCH_FILENAME), ""); // operator `touch`
    const before = (await auditRows()).length;
    const res = await engage({ actor_id: "bob", reason: "second request", confirm: "ENGAGE" });
    expect(res.json()).toMatchObject({ file_created: false, already_present: true, audit_logged: true });
    expect(readFileSync(join(dataDir, KILL_SWITCH_FILENAME), "utf8")).toBe("");
    expect(await auditRows()).toHaveLength(before + 1);
    const status = (await app.inject({ method: "GET", url: "/risk/kill-switch" })).json();
    expect(status).toMatchObject({ engaged: true, source: "file", file_content: null });
  });

  it.each([
    [{ actor_id: "alice", reason: "x incident" }, "missing confirm"],
    [{ actor_id: "alice", reason: "x incident", confirm: "yes" }, "wrong confirm"],
    [{ actor_id: "alice; drop", reason: "x incident", confirm: "ENGAGE" }, "bad actor id"],
    [{ actor_id: "alice", reason: "  ", confirm: "ENGAGE" }, "blank reason"],
    [{ actor_id: "alice", reason: "x incident", confirm: "ENGAGE", extra: 1 }, "unknown field"],
  ])("rejects invalid body (%j: %s) without creating the file", async (payload: object, _why: string) => {
    const res = await engage(payload);
    expect(res.statusCode).toBe(400);
    expect(res.json().error.code).toBe("invalid_params");
    expect(existsSync(join(dataDir, KILL_SWITCH_FILENAME))).toBe(false);
  });

  it("requires a JSON content type and same-origin requests", async () => {
    const body = JSON.stringify({ actor_id: "alice", reason: "x incident", confirm: "ENGAGE" });
    const plain = await app.inject({
      method: "POST",
      url: "/risk/kill-switch/engage",
      headers: { "content-type": "text/plain" },
      payload: body,
    });
    expect(plain.statusCode).toBe(415);
    const cross = await engage(body, { origin: "https://evil.example", host: "127.0.0.1:8710" });
    expect(cross.statusCode).toBe(403);
    expect(cross.json().error.code).toBe("forbidden_origin");
    expect(existsSync(join(dataDir, KILL_SWITCH_FILENAME))).toBe(false);
    const same = await engage(body, { origin: "http://127.0.0.1:8710", host: "127.0.0.1:8710" });
    expect(same.statusCode).toBe(200);
  });

  it("has no disengage endpoint", async () => {
    for (const url of ["/risk/kill-switch/disengage", "/risk/kill-switch/release", "/risk/kill-switch"]) {
      const res = await app.inject({ method: "POST", url, payload: {} });
      expect(res.statusCode).toBe(404);
    }
  });
});

describe("kill switch status semantics (match quantlab.risk.killswitch)", () => {
  it("latest DB transition decides when no file exists", async () => {
    await tdb.rw.query(`INSERT INTO risk_kill_switch (engaged, reason, actor_type, actor_id, changed_at)
      VALUES (true, 'circuit breaker', 'system', 'engine06.risk.circuit_breaker', '2026-01-01T00:00:00Z')`);
    let s = (await app.inject({ method: "GET", url: "/risk/kill-switch" })).json();
    expect(s).toMatchObject({
      engaged: true,
      source: "db",
      db_engaged: true,
      actor: "system:engine06.risk.circuit_breaker",
    });
    await tdb.rw.query(`INSERT INTO risk_kill_switch (engaged, reason, actor_type, actor_id, changed_at)
      VALUES (false, 'resolved', 'human', 'alice', '2026-01-02T00:00:00Z')`);
    s = (await app.inject({ method: "GET", url: "/risk/kill-switch" })).json();
    expect(s).toMatchObject({ engaged: false, source: "db", db_engaged: false });
    expect(s.history).toHaveLength(2);
  });

  it("fails closed when the database cannot be read", async () => {
    const broken: ReadDb = {
      query: async () => {
        throw new Error("connection refused");
      },
      close: async () => undefined,
    };
    const s = await readKillSwitch(broken, dataDir);
    expect(s).toMatchObject({ engaged: true, source: "db_error", db_engaged: null });
  });
});

describe("read-only database access", () => {
  it("rejects writes on the read pool", async () => {
    const db = createReadDb(tdb.url, 5000);
    try {
      expect(
        (await db.query<{ default_transaction_read_only: string }>("SHOW default_transaction_read_only"))[0]
          ?.default_transaction_read_only,
      ).toBe("on");
      await expect(
        db.query(
          "INSERT INTO audit_logs (actor_type, actor_id, action, subject_type, subject_id) VALUES ('human','x','y','z','w')",
        ),
      ).rejects.toMatchObject({ code: "25006" });
      await expect(db.query("CREATE TABLE api_should_not_exist (x int)")).rejects.toMatchObject({ code: "25006" });
      await expect(db.query("DELETE FROM risk_policies")).rejects.toMatchObject({ code: "25006" });
    } finally {
      await db.close();
    }
  });
});
