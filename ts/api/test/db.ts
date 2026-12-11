/**
 * Isolated temporary PostgreSQL database per test file: created from the `quantlab_test` admin URL
 * (QUANTLAB_TEST_DATABASE_URL), migrated by applying db/migrations/*.sql in order, dropped after.
 */
import { randomBytes } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import pg from "pg";
import { repoRoot } from "../src/config.js";

export const ADMIN_URL =
  process.env.QUANTLAB_TEST_DATABASE_URL ?? "postgresql://quantlab:quantlab@localhost:5432/quantlab_test";

const withDb = (url: string, name: string) => `${url.slice(0, url.lastIndexOf("/"))}/${name}`;

export interface TestDb {
  url: string;
  /** Read-write client for seeding and assertions (never used by the API under test). */
  rw: pg.Client;
  drop(): Promise<void>;
}

export async function createTestDb(): Promise<TestDb> {
  const name = `quantlab_api_t_${randomBytes(6).toString("hex")}`;
  const admin = new pg.Client({ connectionString: ADMIN_URL });
  await admin.connect();
  await admin.query(`CREATE DATABASE "${name}"`);
  await admin.end();
  const url = withDb(ADMIN_URL, name);
  const rw = new pg.Client({ connectionString: url, options: "-c TimeZone=UTC" } as pg.ClientConfig);
  await rw.connect();
  const dir = join(repoRoot(), "db", "migrations");
  for (const file of readdirSync(dir)
    .filter((f) => /^\d{4}_[a-z0-9_]+\.sql$/.test(f))
    .sort()) {
    await rw.query(readFileSync(join(dir, file), "utf8"));
  }
  return {
    url,
    rw,
    async drop() {
      await rw.end();
      const a = new pg.Client({ connectionString: ADMIN_URL });
      await a.connect();
      await a.query(`DROP DATABASE IF EXISTS "${name}" WITH (FORCE)`);
      await a.end();
    },
  };
}
