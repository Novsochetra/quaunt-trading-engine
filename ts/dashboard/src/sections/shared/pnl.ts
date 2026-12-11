import { type Json, validPayloads } from "../../data/api";

export const OUTCOMES_PATH = "/execution/outcomes?limit=500";

export interface PnlStats {
  tradeCount: number;
  winCount: number;
  netPnl: number;
}

export function summarizePnl(response: Json): PnlStats {
  const trades = validPayloads(response);

  return {
    tradeCount: trades.length,
    winCount: trades.filter((trade) => Number(trade.net_pnl_quote) > 0).length,
    netPnl: trades.reduce((total, trade) => total + (Number(trade.net_pnl_quote) || 0), 0),
  };
}

export function cumulativePnl(trades: Json[]): { t: number; v: number }[] {
  let total = 0;

  return trades.map((trade) => {
    total += trade.net_pnl_quote;

    return { t: Date.parse(trade.exit_time), v: total };
  });
}
