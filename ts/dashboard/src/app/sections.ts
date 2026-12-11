import type { ComponentType } from "react";
import { Execution } from "../sections/execution/Execution";
import { Market } from "../sections/market/Market";
import { News } from "../sections/news/News";
import { Overview } from "../sections/overview/Overview";
import { Regimes } from "../sections/Regimes";
import { Research } from "../sections/Research";
import { Risk } from "../sections/risk/Risk";
import { Strategies } from "../sections/strategies/Strategies";

export interface Section {
  key: string;
  title: string;
  Page: ComponentType;
}

const OVERVIEW: Section = { key: "overview", title: "Overview", Page: Overview };

export const SECTIONS: Section[] = [
  OVERVIEW,
  { key: "market", title: "Market Intelligence", Page: Market },
  { key: "news", title: "News Intelligence", Page: News },
  { key: "research", title: "Research Lab", Page: Research },
  { key: "regimes", title: "Market Regimes", Page: Regimes },
  { key: "strategies", title: "Strategy Lab", Page: Strategies },
  { key: "risk", title: "Validation & Risk", Page: Risk },
  { key: "execution", title: "Execution", Page: Execution },
];

export function sectionFromHash(hash: string): Section {
  const key = hash.replace(/^#\/?/, "");

  return SECTIONS.find((section) => section.key === key) ?? OVERVIEW;
}
