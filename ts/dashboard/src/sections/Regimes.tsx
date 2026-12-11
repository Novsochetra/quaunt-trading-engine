import type { Json } from "../data/api";
import { formatNumber, formatUtc, humanize } from "../lib/format";
import { ApiCard } from "../ui/Card";
import { BarChart, Legend, RegimeStrips } from "../ui/Chart";
import { type Column, DataTable, HiddenTable } from "../ui/DataTable";
import { Empty, Provenance } from "../ui/Text";
import { RegimeList } from "./shared/RegimeList";

const UNKNOWN_CLASS = "fill-na";
const TREND_CLASS: Record<string, string> = { bullish: "fill-s1", bearish: "fill-s2", neutral: "fill-s3" };
const VOLATILITY_CLASS: Record<string, string> = { low: "fill-o1", normal: "fill-o2", high: "fill-o3" };
const MAX_TRANSITIONS = 50;

const confidenceText = (value: number | null, digits: number) => (value === null ? "n/a" : formatNumber(value, digits));

const STATS_COLUMNS: Column[] = [
  ["Label", (stats) => stats.regime_label],
  ["Bars", (stats) => formatNumber(stats.bars, 0)],
  ["Avg confidence", (stats) => confidenceText(stats.avg_confidence, 3)],
];

const TRANSITION_COLUMNS: Column[] = [
  ["Time", (transition) => formatUtc(transition.transition_time)],
  ["From", (transition) => humanize(transition.from_label)],
  ["To", (transition) => humanize(transition.to_label)],
  ["Previous dwell (bars)", (transition) => formatNumber(transition.previous_dwell_bars, 0)],
  ["Gap bars", (transition) => formatNumber(transition.gap_bars, 0)],
];

const legendItems = (classes: Record<string, string>) =>
  Object.entries({ ...classes, unknown: UNKNOWN_CLASS }).map(([label, className]) => ({ label, className }));

const statsBar = (stats: Json) => ({
  label: humanize(stats.regime_label),
  value: stats.bars,
  detail: [`avg confidence ${confidenceText(stats.avg_confidence, 2)}`, `${stats.warmup_bars} warm-up bars`],
});

function RegimeHistory({ history }: { history: Json }) {
  const { series, observations, range } = history;

  if (!series) {
    return <Empty>No regime observations exist yet (run `quantlab regime classify`).</Empty>;
  }

  return (
    <>
      <div className="legend-row">
        <span className="muted">Trend:</span>
        <Legend items={legendItems(TREND_CLASS)} />
        <span className="muted">Volatility:</span>
        <Legend items={legendItems(VOLATILITY_CLASS)} />
      </div>
      <RegimeStrips
        observations={observations}
        trendClass={(state: string) => TREND_CLASS[state] ?? UNKNOWN_CLASS}
        volClass={(state: string) => VOLATILITY_CLASS[state] ?? UNKNOWN_CLASS}
        label="Regime history: trend and volatility state per bar"
      />
      <Provenance
        parts={[
          `${series.instrument_id} ${series.timeframe}`,
          `model ${series.model_id}@${series.model_version}`,
          `${observations.length} bars${history.truncated ? " (most recent only)" : ""}`,
          range ? `${formatUtc(range.start)} → ${formatUtc(range.end)}` : null,
        ]}
      />
      <h3>Regime statistics (bars per label)</h3>
      <BarChart rows={history.label_stats.map(statsBar)} label="Bars per regime label" />
      <HiddenTable columns={STATS_COLUMNS} rows={history.label_stats} />
      <h3>Transitions</h3>
      <DataTable
        columns={TRANSITION_COLUMNS}
        rows={history.transitions.toReversed().slice(0, MAX_TRANSITIONS)}
        emptyText="No transitions in this range."
      />
    </>
  );
}

export function Regimes() {
  return (
    <>
      <ApiCard title="Current regime" path="/regimes/latest">
        {(response) => <RegimeList response={response} />}
      </ApiCard>
      <ApiCard title="Regime history" path="/regimes/history?limit=2000">
        {(history) => <RegimeHistory history={history} />}
      </ApiCard>
    </>
  );
}
