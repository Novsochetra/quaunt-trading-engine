#!/usr/bin/env node
/** CLI entry point: `pnpm --filter @quantlab/market-collector start -- --duration 180`. */
import { Collector } from "./collector.js";
import { parseConfig, USAGE } from "./config.js";

async function main(): Promise<number> {
  let config: ReturnType<typeof parseConfig>;
  try {
    config = parseConfig(process.argv.slice(2).filter((a) => a !== "--"));
  } catch (err) {
    console.error(String(err instanceof Error ? err.message : err));
    console.error(USAGE);
    return 2;
  }
  if (config.help) {
    console.log(USAGE);
    return 0;
  }
  const collector = new Collector(config);
  let stopping: Promise<void> | null = null;
  const stop = (reason: string) => {
    stopping ??= collector.stop(reason);
    return stopping;
  };
  const done = new Promise<void>((resolve) => {
    for (const sig of ["SIGINT", "SIGTERM"] as const) {
      process.once(sig, () => void stop(`signal ${sig}`).then(resolve));
    }
    if (config.durationSec !== null) {
      setTimeout(() => void stop(`duration ${config.durationSec}s elapsed`).then(resolve), config.durationSec * 1000);
    }
  });
  // Operator hook: force a reconnect (exercises disconnect -> backoff -> reconnect -> book resync).
  process.on("SIGUSR2", () => collector.dropConnection("SIGUSR2: operator-forced reconnect"));
  await collector.start();
  if (collector.port !== null) console.error(JSON.stringify({ msg: "health endpoint", port: collector.port }));
  await done;
  console.log(JSON.stringify(collector.summary(), null, 2));
  return 0;
}

main().then(
  (code) => process.exit(code),
  (err) => {
    console.error(err);
    process.exit(1);
  },
);
