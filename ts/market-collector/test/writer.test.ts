import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { hourPartition, PartitionedJsonlWriter } from "../src/writer.js";

function files(root: string): string[] {
  const out: string[] = [];
  const walk = (d: string) => {
    for (const e of readdirSync(d, { withFileTypes: true })) {
      if (e.isDirectory()) walk(join(d, e.name));
      else out.push(join(d, e.name).slice(root.length + 1));
    }
  };
  walk(root);
  return out.sort();
}

const T = Date.parse("2026-12-11T10:59:59.900Z");

describe("PartitionedJsonlWriter", () => {
  it("partitions by stream/date/hour and rotates atomically at the hour", () => {
    const root = mkdtempSync(join(tmpdir(), "mc-writer-"));
    const w = new PartitionedJsonlWriter(root, "s1");
    w.write("btcusdt@aggTrade", '{"a":1}', T);
    w.write("btcusdt@aggTrade", '{"a":2}', T + 50);
    expect(files(root)).toEqual([".collector.lock", "btcusdt@aggTrade/2026-12-11/10/part-s1-000001.jsonl.inprogress"]);
    w.write("btcusdt@aggTrade", '{"a":3}', T + 200); // 11:00:00.100 -> new hour
    expect(files(root)).toEqual([
      ".collector.lock",
      "btcusdt@aggTrade/2026-12-11/10/part-s1-000001.jsonl",
      "btcusdt@aggTrade/2026-12-11/11/part-s1-000002.jsonl.inprogress",
    ]);
    expect(readFileSync(join(root, "btcusdt@aggTrade/2026-12-11/10/part-s1-000001.jsonl"), "utf8")).toBe(
      '{"a":1}\n{"a":2}\n',
    );
    w.write("_collector", "{}", T + 300);
    w.rotateIdle(T + 3_600_000); // 12:00 -> close idle files of hour 11
    w.close();
    expect(files(root)).toEqual([
      "_collector/2026-12-11/11/part-s1-000003.jsonl",
      "btcusdt@aggTrade/2026-12-11/10/part-s1-000001.jsonl",
      "btcusdt@aggTrade/2026-12-11/11/part-s1-000002.jsonl",
    ]);
    expect(w.stats()).toMatchObject({ lines_written: 4, files_finalized: 3, open_files: 0 });
    expect(() => w.write("x", "{}", T)).toThrow();
  });

  it("recovers orphaned in-progress files from a crashed session without overwriting", () => {
    const root = mkdtempSync(join(tmpdir(), "mc-writer-"));
    const dir = join(root, "btcusdt@aggTrade/2026-12-11/10");
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, "part-old-000001.jsonl.inprogress"), '{"a":1}\n{"a":2'); // torn last line
    writeFileSync(join(dir, "part-old-000001.jsonl"), '{"a":0}\n'); // name clash must not be overwritten
    const w = new PartitionedJsonlWriter(root, "new");
    expect(w.stats().recovered_files).toBe(1);
    w.close();
    expect(readFileSync(join(dir, "part-old-000001.jsonl"), "utf8")).toBe('{"a":0}\n');
    expect(readFileSync(join(dir, "part-old-000001.dup1.jsonl"), "utf8")).toBe('{"a":1}\n{"a":2');
  });

  it("refuses a second live collector on the same directory and unsafe partitions", () => {
    const root = mkdtempSync(join(tmpdir(), "mc-writer-"));
    writeFileSync(join(root, ".collector.lock"), "1\n"); // pid 1 is always alive
    expect(() => new PartitionedJsonlWriter(root, "x")).toThrow(/another collector/);
    const root2 = mkdtempSync(join(tmpdir(), "mc-writer-"));
    const w = new PartitionedJsonlWriter(root2, "x");
    expect(() => w.write("../escape", "{}", T)).toThrow(/unsafe/);
    w.close();
    expect(existsSync(join(root2, ".collector.lock"))).toBe(false);
  });

  it("computes UTC hour partitions", () => {
    expect(hourPartition(Date.parse("2026-12-31T23:59:59.999Z")).key).toBe("2026-12-31/23");
    expect(hourPartition(Date.parse("2027-01-01T00:00:00.000Z")).key).toBe("2027-01-01/00");
  });
});
