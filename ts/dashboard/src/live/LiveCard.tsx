import { useApi } from "../data/useApi";
import { formatAge, formatNumber, formatPrice, formatUtc } from "../lib/format";
import { LiveBadge } from "../ui/Badge";
import { Card } from "../ui/Card";
import { Tile } from "../ui/Tile";
import { useLive } from "./LiveProvider";
import {
  type Direction,
  describeConnection,
  describePrice,
  describeRegime,
  describeSavedData,
  directionOf,
  type LivePrice,
  type Message,
} from "./liveText";

const DIRECTION_STYLE: Record<Direction, { className: string; arrow: string }> = {
  UP: { className: "sig-pos", arrow: "▲" },
  DOWN: { className: "sig-neg", arrow: "▼" },
  FLAT: { className: "sig-flat", arrow: "■" },
};

function Change({ changePct }: { changePct: number }) {
  const direction = directionOf(changePct);
  const { className, arrow } = DIRECTION_STYLE[direction];

  return (
    <span className={className}>
      {arrow} {direction} {changePct > 0 ? "+" : ""}
      {changePct.toFixed(2)}%
    </span>
  );
}

function PriceTiles({ price, isOld }: { price: LivePrice; isOld: boolean }) {
  const priceNote = `${isOld ? "old price, from" : "live, at"} ${formatUtc(price.fetched_at)}`;

  return (
    <div className={isOld ? "tiles live-old" : "tiles"}>
      <Tile isHero label="Bitcoin price now (USDT)" value={formatPrice(price.price)} note={priceNote} />
      <Tile label="Last 24 hours" value={<Change changePct={price.day_change_pct} />} />
      <Tile label="Last hour" value={<Change changePct={price.hour_change_pct} />} />
      <Tile label="24-hour high" value={formatPrice(price.day_high)} />
      <Tile label="24-hour low" value={formatPrice(price.day_low)} />
    </div>
  );
}

function Status({ title, message }: { title: string; message: Message }) {
  return (
    <p className="live-line">
      <strong>{title}</strong> <LiveBadge tone={message.tone}>{message.label}</LiveBadge> {message.text}
    </p>
  );
}

function MarketMood() {
  const { data } = useApi("/regimes/latest");
  const regime = data?.items[0];

  if (!regime) {
    return null;
  }

  const barTime = regime.feature_timestamp ?? regime.payload?.feature_timestamp;
  const confidence = regime.confidence ?? regime.payload?.confidence;

  return (
    <p className="live-line">
      <strong>Market mood</strong> {describeRegime(regime.regime_label ?? regime.payload?.regime_label ?? "")}.{" "}
      <span className="muted">
        From data of {formatAge(barTime)}; it changes once each day. Confidence score {formatNumber(confidence, 2)} of
        1.
      </span>
    </p>
  );
}

export function LiveCard() {
  const live = useLive();
  const price = live.data?.price.price;
  const isPriceOld = !live.isServerUp || live.data?.price.status !== "live";

  return (
    <Card title="Right now" source="Binance public price feed">
      {price ? (
        <>
          <PriceTiles price={price} isOld={isPriceOld} />
          <p className="live-line">
            <strong>In short</strong> {describePrice(price)}
          </p>
        </>
      ) : null}
      <MarketMood />
      <Status title="Price feed" message={describeConnection(live)} />
      {live.data ? <Status title="Saved data" message={describeSavedData(live.data, Date.now())} /> : null}
      <p className="provenance">This shows what happened. It does not tell you what the price will do next.</p>
    </Card>
  );
}
