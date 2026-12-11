import type { Json } from "../../data/api";
import { formatNumber, formatUtc, humanize, instrumentLabel } from "../../lib/format";
import { Empty, Provenance } from "../../ui/Text";
import { Facts } from "../../ui/Tile";

const MAX_MODELS = 4;

function confidenceText(regime: Json): string {
  if (regime.confidence === null || regime.confidence === undefined) {
    return "n/a";
  }

  const kind = regime.confidence_calibrated ? "calibrated" : "uncalibrated score";

  return `${formatNumber(regime.confidence, 2)} (${kind})`;
}

function modelText(regime: Json): string {
  const { model_id, model_version } = regime.model_id ? regime : (regime.model ?? {});

  return model_id ? `${model_id}@${model_version}` : "—";
}

function RegimeBlock({ item, source }: { item: Json; source: string }) {
  // Engine rows carry the fields directly; contract records carry them in "payload".
  const regime = { ...item.payload, ...item };
  const isDefault = item.model_role === "default";
  const series = `${regime.instrument_id ?? instrumentLabel(regime.instrument)} ${regime.timeframe}`;

  return (
    <div className={isDefault ? "regime" : "regime regime-alt"}>
      <div className="regime-role muted">
        {isDefault ? "Default model (rule baseline)" : "Alternative model (research comparison, not the default)"}
      </div>
      <div className="regime-label">{humanize(regime.regime_label)}</div>
      <Facts
        facts={[
          ["Series", series],
          ["Trend / volatility", `${regime.trend_state} / ${regime.volatility_state}`],
          ["Momentum / liquidity", `${regime.momentum_state} / ${regime.liquidity_state}`],
          ["Confidence", confidenceText(regime)],
          ["Model", modelText(regime)],
        ]}
      />
      <Provenance
        parts={[
          `bar closed ${formatUtc(regime.feature_timestamp)}`,
          `classified ${formatUtc(regime.classified_at)}`,
          `source ${source}`,
        ]}
      />
    </div>
  );
}

export function RegimeList({ response }: { response: Json }) {
  if (response.items.length === 0) {
    return <Empty>No regime classification exists yet (run `quantlab regime classify`).</Empty>;
  }

  return (
    <div className="regime-list">
      {response.items.slice(0, MAX_MODELS).map((item: Json) => (
        <RegimeBlock key={item.regime_id ?? item.record_key} item={item} source={response.source} />
      ))}
    </div>
  );
}
