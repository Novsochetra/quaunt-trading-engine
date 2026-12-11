import type { Json } from "../../data/api";
import { formatDecimal, formatNumber, formatUtc, instrumentLabel } from "../../lib/format";
import { type Column, DataTable } from "../../ui/DataTable";
import { Empty, Provenance } from "../../ui/Text";
import { Tile } from "../../ui/Tile";
import { spreadInBps } from "./spread";

const SHOWN_LEVELS = 10;

const decimalText = (value: unknown) => formatDecimal(String(value ?? "—"));

const COLUMNS: Column[] = [
  ["Bid qty", ({ bid }) => decimalText(bid?.[1])],
  ["Bid", ({ bid }) => decimalText(bid?.[0])],
  ["Ask", ({ ask }) => decimalText(ask?.[0])],
  ["Ask qty", ({ ask }) => decimalText(ask?.[1])],
];

function OrderBook({ book }: { book: Json }) {
  const bestBid = book.bids[0]?.[0];
  const bestAsk = book.asks[0]?.[0];
  const spread = spreadInBps(bestBid, bestAsk);
  const levels = book.bids.slice(0, SHOWN_LEVELS).map((bid: Json, index: number) => ({ bid, ask: book.asks[index] }));

  return (
    <div>
      <div className="tiles">
        <Tile label="Best bid" value={decimalText(bestBid)} />
        <Tile label="Best ask" value={decimalText(bestAsk)} />
        <Tile
          label="Spread"
          value={spread === null ? "—" : `${formatNumber(spread, 3)} bps`}
          note="derived for display"
        />
      </div>
      <DataTable columns={COLUMNS} rows={levels} />
      <Provenance
        parts={[
          instrumentLabel(book.instrument),
          `received ${formatUtc(book.receive_time)}`,
          `sequence ${book.sequence_status}`,
          `depth ${book.depth_limit}`,
        ]}
      />
    </div>
  );
}

export function OrderBooks({ books }: { books: Json[] }) {
  if (books.length === 0) {
    return <Empty>No OrderBookSnapshot recorded (run `quantlab market book-snapshot`).</Empty>;
  }

  return books.map((book) => <OrderBook key={instrumentLabel(book.instrument)} book={book} />);
}
