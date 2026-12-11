/**
 * Kill switch status and the API's single write action (engage), matching
 * `python/src/quantlab/risk/killswitch.py`:
 *
 * * engaged = file `<data_dir>/KILL_SWITCH` present OR latest `risk_kill_switch` row engaged OR the
 *   DB state is unknown (fail closed). A file whose presence cannot be determined counts as present.
 * * Engaging creates the file with the same JSON body as `engage_file`
 *   (`engaged`, `reason`, `actor` = "type:id", `engaged_at`). Only the file's presence matters to
 *   the risk engine. An existing file is never overwritten (its original reason is preserved).
 * * There is deliberately no disengage: a human removes the file by hand and uses
 *   `quantlab risk kill-switch disengage` for the DB state.
 */
import { randomBytes } from "node:crypto";
import { link, mkdir, open, stat, unlink, writeFile } from "node:fs/promises";
import { join } from "node:path";
import type { ReadDb } from "./db.js";
import { redact } from "./log.js";

export const KILL_SWITCH_FILENAME = "KILL_SWITCH";
const MAX_FILE_BYTES = 4096;

export const killSwitchFile = (dataDir: string) => join(dataDir, KILL_SWITCH_FILENAME);

export type Source = "file" | "db" | "db_error" | "default";

export interface KillSwitchStatus {
  engaged: boolean;
  source: Source;
  file_present: boolean;
  /** Parsed file body when it is JSON written by quantlab (null for an empty `touch` file). */
  file_content: Record<string, unknown> | null;
  db_engaged: boolean | null;
  reason: string | null;
  actor: string | null;
  changed_at: string | null;
  error: string | null;
  history: Array<{
    transition_id: number;
    engaged: boolean;
    reason: string;
    actor: string;
    changed_at: string;
  }>;
}

async function filePresent(dataDir: string): Promise<boolean> {
  try {
    await stat(killSwitchFile(dataDir));
    return true;
  } catch (err) {
    return (err as NodeJS.ErrnoException).code !== "ENOENT"; // unknown => engaged (fail closed)
  }
}

async function readFileContent(dataDir: string): Promise<Record<string, unknown> | null> {
  try {
    const fh = await open(killSwitchFile(dataDir), "r");
    try {
      const buf = Buffer.alloc(MAX_FILE_BYTES);
      const { bytesRead } = await fh.read(buf, 0, MAX_FILE_BYTES, 0);
      const parsed = JSON.parse(buf.subarray(0, bytesRead).toString("utf8")) as unknown;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const p = parsed as Record<string, unknown>;
        const pick = (k: string) => (typeof p[k] === "string" || typeof p[k] === "boolean" ? p[k] : null);
        return {
          engaged: pick("engaged"),
          reason: pick("reason"),
          actor: pick("actor"),
          engaged_at: pick("engaged_at"),
        };
      }
    } finally {
      await fh.close();
    }
  } catch {
    // empty / non-JSON file (e.g. `touch KILL_SWITCH`): presence is what counts
  }
  return null;
}

interface Row extends Record<string, unknown> {
  transition_id: number;
  engaged: boolean;
  reason: string;
  actor_type: string;
  actor_id: string;
  changed_at: Date;
}

/** Current state. Never throws: any DB failure yields `engaged: true`. */
export async function readKillSwitch(db: ReadDb, dataDir: string, historyLimit = 20): Promise<KillSwitchStatus> {
  const present = await filePresent(dataDir);
  const content = present ? await readFileContent(dataDir) : null;
  let rows: Row[];
  try {
    rows = await db.query<Row>(
      `SELECT transition_id, engaged, reason, actor_type, actor_id, changed_at
       FROM risk_kill_switch ORDER BY transition_id DESC LIMIT $1`,
      [historyLimit],
    );
  } catch (err) {
    const e = err as Error;
    return {
      engaged: true,
      source: "db_error",
      file_present: present,
      file_content: content,
      db_engaged: null,
      reason: null,
      actor: null,
      changed_at: null,
      error: String(redact(`${e.name}: ${e.message}`)),
      history: [],
    };
  }
  const latest = rows[0];
  const dbEngaged = latest ? latest.engaged : false;
  return {
    engaged: present || dbEngaged,
    source: present ? "file" : latest ? "db" : "default",
    file_present: present,
    file_content: content,
    db_engaged: dbEngaged,
    reason: latest ? latest.reason : null,
    actor: latest ? `${latest.actor_type}:${latest.actor_id}` : null,
    changed_at: latest ? latest.changed_at.toISOString() : null,
    error: null,
    history: rows.map((r) => ({
      transition_id: r.transition_id,
      engaged: r.engaged,
      reason: r.reason,
      actor: `${r.actor_type}:${r.actor_id}`,
      changed_at: r.changed_at.toISOString(),
    })),
  };
}

export interface EngageResult {
  file_created: boolean;
  already_present: boolean;
  engaged_at: string;
}

/**
 * Create `<dataDir>/KILL_SWITCH` atomically without ever overwriting: the body is written to a
 * temp file and hard-linked into place (link fails if the target exists).
 */
export async function engageFile(dataDir: string, actor: string, reason: string, now: Date): Promise<EngageResult> {
  const engagedAt = now.toISOString();
  await mkdir(dataDir, { recursive: true });
  const target = killSwitchFile(dataDir);
  const tmp = join(dataDir, `.kill_switch.${randomBytes(6).toString("hex")}`);
  const body = `${JSON.stringify({ engaged: true, reason, actor, engaged_at: engagedAt })}\n`;
  await writeFile(tmp, body, { flag: "wx", mode: 0o644 });
  try {
    await link(tmp, target);
    return { file_created: true, already_present: false, engaged_at: engagedAt };
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === "EEXIST") {
      return { file_created: false, already_present: true, engaged_at: engagedAt };
    }
    throw err;
  } finally {
    await unlink(tmp).catch(() => undefined);
  }
}
