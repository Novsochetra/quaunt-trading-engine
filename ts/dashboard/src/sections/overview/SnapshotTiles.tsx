import type { Json } from "../../data/api";
import { formatDecimal, formatMetric, formatUtc, humanize, instrumentLabel } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { SignedPercent } from "../../ui/Signed";
import { Empty, Provenance } from "../../ui/Text";
import { Tile } from "../../ui/Tile";

const SHOWN_METRICS = ["return_1", "realized_vol_24", "relative_volume_24", "spread_bps"];

function MetricTile({ metric }: { metric: Json }) {
  const value =
    metric.name === "return_1" ? (
      <SignedPercent ratio={metric.value} digits={3} />
    ) : (
      formatMetric(metric.value, metric.unit)
    );

  return <Tile label={humanize(metric.name)} value={value} note={`${metric.status} · ${metric.feature_ref}`} />;
}

function Snapshot({ snapshot, isHero }: { snapshot: Json; isHero: boolean }) {
  const { instrument, metrics, provenance } = snapshot;
  const shownMetrics = SHOWN_METRICS.map((name) => metrics.find((metric: Json) => metric.name === name)).filter(
    Boolean,
  );

  return (
    <div className="snapshot">
      <div className="tiles">
        <Tile
          isHero={isHero}
          label={`${instrumentLabel(instrument)} ${snapshot.timeframe} close (${instrument.quote_asset})`}
          value={formatDecimal(snapshot.close_price)}
          note={`candle closed ${formatUtc(snapshot.as_of)}`}
        />
        {shownMetrics.map((metric) => (
          <MetricTile key={metric.name} metric={metric} />
        ))}
      </div>
      <p>
        Data quality: <Badge status={snapshot.data_quality_status} />
      </p>
      <Provenance
        parts={[
          `producer ${provenance.producer}@${provenance.producer_version}`,
          `published ${formatUtc(provenance.created_at)}`,
          `quality report ${snapshot.quality_report_id ?? "none"}`,
        ]}
      />
    </div>
  );
}

const spotFirst = (snapshot: Json) => (snapshot.instrument.market_type === "spot" ? 0 : 1);

export function SnapshotTiles({ snapshots }: { snapshots: Json[] }) {
  if (snapshots.length === 0) {
    return <Empty>No MarketSnapshot has been published (run `quantlab market snapshot`).</Empty>;
  }

  const ordered = snapshots.toSorted((first, second) => spotFirst(first) - spotFirst(second));

  return ordered.map((snapshot, index) => (
    <Snapshot key={snapshot.snapshot_id} snapshot={snapshot} isHero={index === 0} />
  ));
}
