import { type Json, validPayloads } from "../../data/api";
import { formatDecimal, formatNumber, formatPercent, formatUtc, instrumentLabel } from "../../lib/format";
import { LineChart } from "../../ui/Chart";
import { Empty, Provenance } from "../../ui/Text";
import { Tile } from "../../ui/Tile";

const orUnavailable = (value: unknown, text: string) => (value === null ? "unavailable" : text);

function DerivativesTiles({ snapshot }: { snapshot: Json }) {
  const { funding_rate: funding, open_interest: interest, basis_bps: basis, liquidations, instrument } = snapshot;
  const interestText = `${formatNumber(interest.value_base, 0)} ${instrument.base_asset}`;
  const liquidationText = liquidations.status === "unavailable" ? "unavailable" : formatNumber(liquidations.long_quote);

  return (
    <div className="tiles">
      <Tile
        label="Funding rate"
        value={orUnavailable(funding.value, formatPercent(funding.value, 4))}
        note={`${funding.status} · funding time ${formatUtc(funding.funding_time)}`}
      />
      <Tile
        label="Open interest"
        value={orUnavailable(interest.value_base, interestText)}
        note={`${interest.status} · ${formatUtc(interest.observed_at)}`}
      />
      <Tile
        label="Basis"
        value={orUnavailable(basis.value, `${formatNumber(basis.value, 2)} bps`)}
        note={basis.status}
      />
      <Tile label="Liquidations" value={liquidationText} note={liquidations.status} />
    </div>
  );
}

function FundingHistory({ snapshots }: { snapshots: Json[] }) {
  if (new Set(snapshots.map((snapshot) => snapshot.as_of)).size < 2) {
    return (
      <p className="muted small">
        Funding history chart appears once DerivativesSnapshot records exist for two or more different times.
      </p>
    );
  }

  return (
    <LineChart
      label="Funding rate"
      height={160}
      fmt={(value: number) => formatPercent(value, 4)}
      points={snapshots.map((snapshot) => ({ t: Date.parse(snapshot.as_of), v: snapshot.funding_rate.value }))}
    />
  );
}

export function Derivatives({ response }: { response: Json }) {
  const snapshots = validPayloads(response);
  const latest = snapshots[0];

  if (!latest) {
    return <Empty>No DerivativesSnapshot recorded (run `quantlab market derivatives-snapshot`).</Empty>;
  }

  return (
    <>
      <DerivativesTiles snapshot={latest} />
      <Provenance
        parts={[
          `${instrumentLabel(latest.instrument)} as of ${formatUtc(latest.as_of)}`,
          `mark ${formatDecimal(latest.mark_price)}`,
          `index ${formatDecimal(latest.index_price)}`,
          latest.provenance.notes,
        ]}
      />
      <FundingHistory snapshots={snapshots} />
    </>
  );
}
