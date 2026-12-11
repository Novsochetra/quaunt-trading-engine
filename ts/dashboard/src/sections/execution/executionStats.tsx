import { type Json, validPayloads } from "../../data/api";
import { formatPercent } from "../../lib/format";
import { SignedNumber } from "../../ui/Signed";
import type { Stat } from "../../ui/StatTile";
import { summarizePnl } from "../shared/pnl";

export function describeNetPnl(response: Json): Stat {
  const { tradeCount, netPnl } = summarizePnl(response);

  return tradeCount === 0
    ? { value: "—", note: "no closed trades" }
    : { value: <SignedNumber value={netPnl} />, note: "sum of closed trades, after costs" };
}

export function describeClosedTrades(response: Json): Stat {
  const { tradeCount, winCount } = summarizePnl(response);

  if (tradeCount === 0) {
    return { value: "0", note: "no closed trades" };
  }

  return { value: tradeCount, note: `${winCount} winners · win rate ${formatPercent(winCount / tradeCount, 0)}` };
}

export function describeOpenPositions(response: Json): Stat {
  const open = validPayloads(response).filter((position) => Number(position.quantity) !== 0);

  if (open.length === 0) {
    return { value: "0", note: "flat" };
  }

  const unrealized = open.reduce((total, position) => total + (Number(position.unrealized_pnl_quote) || 0), 0);

  return {
    value: open.length,
    note: (
      <>
        unrealized <SignedNumber value={unrealized} />
      </>
    ),
  };
}
