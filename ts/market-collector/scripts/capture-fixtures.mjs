// Captures a small set of REAL Binance spot messages for unit-test fixtures.
// Usage (from repo root): NODE_USE_ENV_PROXY=1 node ts/market-collector/scripts/capture-fixtures.mjs
// Writes test/fixtures/spot_stream_messages.jsonl (raw WS text frames, one per line, in receive order)
// and test/fixtures/spot_depth_snapshot_limit100.json (raw REST body), plus capture_meta.json.
import { writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const out = join(dirname(fileURLToPath(import.meta.url)), "..", "test", "fixtures");
const streams = ["btcusdt@kline_1m", "btcusdt@kline_1h", "btcusdt@kline_4h", "btcusdt@aggTrade", "btcusdt@depth@100ms"];
const wsUrl = `wss://data-stream.binance.vision/stream?streams=${streams.join("/")}`;
const restUrl = "https://data-api.binance.vision/api/v3/depth?symbol=BTCUSDT&limit=100";

const kept = [];
const counts = {};
let depthAfterSnapshot = -1;
let snapshotText = null;
let closed1m = false;
let snapshotRequestedAt = null;
const started = Date.now();
const ws = new WebSocket(wsUrl);

function done() {
  ws.close(1000);
  writeFileSync(join(out, "spot_stream_messages.jsonl"), `${kept.join("\n")}\n`);
  writeFileSync(join(out, "spot_depth_snapshot_limit100.json"), snapshotText);
  writeFileSync(
    join(out, "capture_meta.json"),
    `${JSON.stringify({ ws_url: wsUrl, rest_url: restUrl, started_at: new Date(started).toISOString(), snapshot_requested_at: snapshotRequestedAt, finished_at: new Date().toISOString(), kept_messages: kept.length }, null, 2)}\n`,
  );
  console.log("saved", kept.length, "messages");
  process.exit(0);
}

ws.onmessage = (ev) => {
  const text = String(ev.data);
  const msg = JSON.parse(text);
  const s = msg.stream;
  counts[s] = (counts[s] ?? 0) + 1;
  if (s.endsWith("@depth@100ms")) {
    if (snapshotText === null && depthAfterSnapshot < 0 && counts[s] === 8) {
      depthAfterSnapshot = 0;
      snapshotRequestedAt = new Date().toISOString();
      fetch(restUrl)
        .then((r) => r.text())
        .then((t) => {
          snapshotText = t;
        });
    }
    if (snapshotText !== null) depthAfterSnapshot += 1;
    if (depthAfterSnapshot < 12) kept.push(text);
  } else if (s === "btcusdt@kline_1m") {
    if (msg.data.k.x) {
      closed1m = true;
      kept.push(text);
    } else if (!closed1m && counts[s] <= 2) kept.push(text);
  } else if (counts[s] <= (s.endsWith("aggTrade") ? 12 : 3)) kept.push(text);
  if (closed1m && depthAfterSnapshot >= 12) done();
};
ws.onerror = (e) => console.error("ws error", e.message);
setTimeout(() => {
  console.error("timeout; closed1m=", closed1m);
  done();
}, 75_000);
