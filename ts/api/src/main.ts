#!/usr/bin/env node
/** Entry point: `pnpm --filter @quantlab/api start` (env: QUANTLAB_DATABASE_URL, QUANTLAB_API_PORT, QUANTLAB_DATA_DIR). */
import { ConfigError, loadConfig } from "./config.js";
import { buildServer } from "./server.js";

async function main(): Promise<number> {
  let config: ReturnType<typeof loadConfig>;
  try {
    config = loadConfig();
  } catch (err) {
    if (err instanceof ConfigError) {
      console.error(JSON.stringify({ level: "error", msg: err.message }));
      return 2;
    }
    throw err;
  }
  const app = await buildServer(config);
  const stop = async (signal: string) => {
    app.log.info({ signal }, "shutting down");
    await app.close();
    process.exit(0);
  };
  process.once("SIGINT", () => void stop("SIGINT"));
  process.once("SIGTERM", () => void stop("SIGTERM"));
  await app.listen({ host: config.host, port: config.port });
  app.log.info(
    { host: config.host, port: config.port, data_dir: config.dataDir },
    "quantlab api listening (read-only)",
  );
  return -1;
}

main().then(
  (code) => {
    if (code >= 0) process.exit(code);
  },
  (err) => {
    console.error(err);
    process.exit(1);
  },
);
