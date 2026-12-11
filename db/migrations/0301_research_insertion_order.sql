-- Engine 03: deterministic "latest" ordering.
-- Timestamps can tie (same clock tick, injected clocks in replays), so "latest run / critique /
-- finding" must not fall back to a random id. A monotonic insertion sequence breaks ties.
-- Adding an identity column rewrites rows without firing the immutability row triggers.
ALTER TABLE experiments ADD COLUMN seq BIGINT GENERATED ALWAYS AS IDENTITY;
ALTER TABLE experiment_runs ADD COLUMN seq BIGINT GENERATED ALWAYS AS IDENTITY;
ALTER TABLE research_critiques ADD COLUMN seq BIGINT GENERATED ALWAYS AS IDENTITY;
ALTER TABLE research_findings ADD COLUMN seq BIGINT GENERATED ALWAYS AS IDENTITY;
