/**
 * Append-only JSONL writer partitioned by `<root>/<partition>/<YYYY-MM-DD>/<HH>/` (UTC, by
 * receive time).
 *
 * Each open file is `part-<session>-<seq>.jsonl.inprogress`; when its hour ends (or on shutdown)
 * it is fsync'ed and atomically renamed to `.jsonl`. Completed files are never reopened or
 * rewritten; readers (Python compaction) only consume `.jsonl` files. A lock file prevents two
 * collectors from writing into the same root. In-progress files left by a crashed session are
 * finalised (renamed) on the next start; a torn last line is reported as malformed downstream.
 */
import {
  closeSync,
  existsSync,
  fsyncSync,
  mkdirSync,
  openSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  writeFileSync,
  writeSync,
} from "node:fs";
import { join } from "node:path";

export const IN_PROGRESS_SUFFIX = ".jsonl.inprogress";

interface OpenFile {
  fd: number;
  path: string;
  hourKey: string;
  lines: number;
}

export interface WriterStats {
  lines_written: number;
  bytes_written: number;
  files_finalized: number;
  open_files: number;
  recovered_files: number;
}

export function hourPartition(timeMs: number): { date: string; hour: string; key: string } {
  const iso = new Date(timeMs).toISOString();
  const date = iso.slice(0, 10);
  const hour = iso.slice(11, 13);
  return { date, hour, key: `${date}/${hour}` };
}

const SAFE_PARTITION = /^[A-Za-z0-9_@.\-=]+$/;

function isProcessAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return (err as NodeJS.ErrnoException).code === "EPERM";
  }
}

export class PartitionedJsonlWriter {
  private readonly files = new Map<string, OpenFile>();
  private seq = 0;
  private readonly lockPath: string;
  private closed = false;
  private readonly s: WriterStats = {
    lines_written: 0,
    bytes_written: 0,
    files_finalized: 0,
    open_files: 0,
    recovered_files: 0,
  };

  constructor(
    readonly rootDir: string,
    private readonly sessionId: string,
  ) {
    mkdirSync(rootDir, { recursive: true });
    this.lockPath = join(rootDir, ".collector.lock");
    if (existsSync(this.lockPath)) {
      const pid = Number.parseInt(readFileSync(this.lockPath, "utf8").trim(), 10);
      if (Number.isInteger(pid) && pid !== process.pid && isProcessAlive(pid)) {
        throw new Error(`another collector (pid ${pid}) is writing to ${rootDir}`);
      }
    }
    writeFileSync(this.lockPath, `${process.pid}\n`);
    this.s.recovered_files = this.recoverOrphans();
  }

  stats(): WriterStats {
    return { ...this.s, open_files: this.files.size };
  }

  /** Append one line (without trailing newline) to `partition` for the hour of `timeMs`. */
  write(partition: string, line: string, timeMs: number): void {
    if (this.closed) throw new Error("writer closed");
    if (!SAFE_PARTITION.test(partition)) throw new Error(`unsafe partition name ${partition}`);
    const { date, hour, key } = hourPartition(timeMs);
    let f = this.files.get(partition);
    if (f && f.hourKey !== key) {
      this.finalize(f);
      this.files.delete(partition);
      f = undefined;
    }
    if (!f) {
      const dir = join(this.rootDir, partition, date, hour);
      mkdirSync(dir, { recursive: true });
      this.seq += 1;
      const path = join(dir, `part-${this.sessionId}-${String(this.seq).padStart(6, "0")}${IN_PROGRESS_SUFFIX}`);
      f = { fd: openSync(path, "wx"), path, hourKey: key, lines: 0 };
      this.files.set(partition, f);
    }
    const buf = Buffer.from(`${line}\n`, "utf8");
    writeSync(f.fd, buf);
    f.lines += 1;
    this.s.lines_written += 1;
    this.s.bytes_written += buf.length;
  }

  /** Finalise files whose hour has passed even if no new line arrived for their partition. */
  rotateIdle(nowMs: number): void {
    const { key } = hourPartition(nowMs);
    for (const [partition, f] of this.files) {
      if (f.hourKey !== key) {
        this.finalize(f);
        this.files.delete(partition);
      }
    }
  }

  close(): void {
    if (this.closed) return;
    for (const f of this.files.values()) this.finalize(f);
    this.files.clear();
    this.closed = true;
    try {
      if (readFileSync(this.lockPath, "utf8").trim() === String(process.pid)) rmSync(this.lockPath);
    } catch {
      // lock already gone
    }
  }

  private finalize(f: OpenFile): void {
    fsyncSync(f.fd);
    closeSync(f.fd);
    let target = f.path.slice(0, -".inprogress".length);
    // Never overwrite a completed file.
    for (let n = 1; existsSync(target); n++) target = f.path.replace(IN_PROGRESS_SUFFIX, `.dup${n}.jsonl`);
    renameSync(f.path, target);
    this.s.files_finalized += 1;
  }

  private recoverOrphans(): number {
    let n = 0;
    const walk = (dir: string): void => {
      for (const ent of readdirSync(dir, { withFileTypes: true })) {
        const p = join(dir, ent.name);
        if (ent.isDirectory()) walk(p);
        else if (ent.name.endsWith(IN_PROGRESS_SUFFIX) && !ent.name.includes(`-${this.sessionId}-`)) {
          let target = p.slice(0, -".inprogress".length);
          for (let k = 1; existsSync(target); k++) target = p.replace(IN_PROGRESS_SUFFIX, `.dup${k}.jsonl`);
          renameSync(p, target);
          n += 1;
        }
      }
    };
    walk(this.rootDir);
    return n;
  }
}
