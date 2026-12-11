import { readFile } from "node:fs/promises";
import { join } from "node:path";

export const UPDATE_STATUS_FILENAME = "live_updates.json";

const RUNNING_STATES = ["updating", "waiting", "failed"] as const;

export interface UpdateStatus {
  state: (typeof RUNNING_STATES)[number] | "off";
  finished_at: string | null;
  next_run_at: string | null;
}

const UPDATES_OFF: UpdateStatus = { state: "off", finished_at: null, next_run_at: null };

function isProcessRunning(pid: number): boolean {
  try {
    process.kill(pid, 0);

    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM";
  }
}

function secondsToIso(value: unknown): string | null {
  return Number.isSafeInteger(value) && (value as number) > 0 ? new Date((value as number) * 1000).toISOString() : null;
}

export function parseUpdateStatus(text: string, isRunning: (pid: number) => boolean = isProcessRunning): UpdateStatus {
  const status = JSON.parse(text) as Record<string, unknown> | null;
  const state = RUNNING_STATES.find((known) => known === status?.state);
  const pid = status?.pid;

  // A killed updater cannot write "off", so the file alone does not prove that it still runs.
  if (!state || !Number.isSafeInteger(pid) || (pid as number) <= 0 || !isRunning(pid as number)) {
    return UPDATES_OFF;
  }

  return { state, finished_at: secondsToIso(status?.finished_at), next_run_at: secondsToIso(status?.next_run_at) };
}

export async function readUpdateStatus(dataDir: string): Promise<UpdateStatus> {
  try {
    return parseUpdateStatus(await readFile(join(dataDir, UPDATE_STATUS_FILENAME), "utf8"));
  } catch {
    return UPDATES_OFF;
  }
}
