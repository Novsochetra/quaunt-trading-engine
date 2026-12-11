import { type Json, validPayloads } from "../../data/api";
import { formatDecimal, formatNumber, formatUtc } from "../../lib/format";
import { LineChart } from "../../ui/Chart";
import { type Column, HiddenTable } from "../../ui/DataTable";
import { Empty } from "../../ui/Text";

const COLUMNS: Column[] = [
  ["Candle close (UTC)", (snapshot) => formatUtc(snapshot.as_of)],
  ["Close", (snapshot) => formatDecimal(snapshot.close_price)],
  ["Quality", (snapshot) => snapshot.data_quality_status],
];

const volatilityOf = (snapshot: Json) =>
  snapshot.metrics.find((metric: Json) => metric.name === "realized_vol_24")?.value ?? null;

export function PriceHistory({ response }: { response: Json }) {
  const snapshots = validPayloads(response);
  const timeCount = new Set(snapshots.map((snapshot) => snapshot.as_of)).size;

  if (timeCount < 2) {
    return (
      <Empty>
        Only {snapshots.length} MarketSnapshot record(s) at {timeCount} distinct time(s) exist; a price chart needs at
        least two. Each hourly update adds one.
      </Empty>
    );
  }

  return (
    <>
      <LineChart
        label="Close price (USDT)"
        points={snapshots.map((snapshot) => ({ t: Date.parse(snapshot.as_of), v: Number(snapshot.close_price) }))}
      />
      <h3>Realized volatility, 24 bars</h3>
      <LineChart
        label="realized_vol_24"
        height={160}
        fmt={(value: number) => formatNumber(value, 4)}
        points={snapshots.map((snapshot) => ({ t: Date.parse(snapshot.as_of), v: volatilityOf(snapshot) }))}
      />
      <HiddenTable columns={COLUMNS} rows={snapshots} />
    </>
  );
}
