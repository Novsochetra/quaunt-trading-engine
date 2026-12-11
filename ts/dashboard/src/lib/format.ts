import type { Json } from "../data/api";

export {
  fmtAge as formatAge,
  fmtDate as formatDate,
  fmtDecimal as formatDecimal,
  fmtMetric as formatMetric,
  fmtNum as formatNumber,
  fmtPct as formatPercent,
  fmtUtc as formatUtc,
  humanize,
} from "../../../api/public/js/dom.js";

import { fmtNum, fmtPct } from "../../../api/public/js/dom.js";

export function formatPrice(price: string): string {
  return Number(price).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

export function hostOf(url: string): string {
  return URL.canParse(url) ? new URL(url).hostname : url;
}

export function strategyLabel(strategy: Json): string {
  return strategy ? `${strategy.strategy_id}@${strategy.strategy_version}` : "—";
}

export function instrumentLabel(instrument: Json): string {
  return instrument ? `${instrument.symbol} ${instrument.market_type}` : "—";
}

export function metricsSummary(metrics: Json): string {
  if (!metrics) {
    return "—";
  }

  return [
    `net ${fmtPct(metrics.net_return)}`,
    `maxDD ${fmtPct(metrics.max_drawdown)}`,
    `Sharpe ${fmtNum(metrics.sharpe)}`,
    `PF ${fmtNum(metrics.profit_factor)}`,
    `trades ${metrics.trade_count}`,
  ].join(" · ");
}
