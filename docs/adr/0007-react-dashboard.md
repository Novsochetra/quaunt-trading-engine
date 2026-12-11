# ADR 0007 - React for the dashboard

* Status: accepted (2026-12-11)

## Context
The first dashboard was one hand-written JavaScript file of about 2000 lines. Live data needs state
that changes every few seconds, which is hard to keep correct with manual DOM updates.

## Decision
* The dashboard is a React + TypeScript app in `ts/dashboard`, built with Vite and served by
  `ts/api` at `/`. No state, router or chart library: React and the existing SVG charts are enough.
* The API stays the only backend. It may read one public price endpoint
  (`data-api.binance.vision`) for display. That price is never stored and never reaches an engine.
* The classic dashboard stays at `/classic` until the React one has proven itself.

## Consequences
* The dashboard now has a build step (`pnpm --filter @quantlab/dashboard build`, about one second).
* Until the classic page is removed, both share the styles and charts in `ts/api/public`.
