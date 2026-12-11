-- Engine 04 - Market Regime: model registry, per-candle observations, transitions, runs.
-- Observations/transitions are immutable (append-only, identical re-inserts are no-ops); the
-- MarketRegime contract payloads live in contract_records.

CREATE TABLE regime_models (
    model_id       TEXT NOT NULL,
    model_version  TEXT NOT NULL CHECK (model_version ~ '^\d+\.\d+\.\d+$'),
    model_type     TEXT NOT NULL CHECK (model_type IN ('rule_based', 'kmeans', 'gmm', 'hmm')),
    params         JSONB NOT NULL,              -- full config (thresholds / walk-forward / seeds / feature windows)
    params_hash    TEXT NOT NULL CHECK (params_hash ~ '^[0-9a-f]{64}$'),
    feature_refs   JSONB NOT NULL,              -- ['regime_trend_score_base@1', ...]
    description    TEXT NOT NULL DEFAULT '',
    code_commit    TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (model_id, model_version)
);

CREATE TABLE regime_runs (
    run_id             TEXT PRIMARY KEY,
    model_id           TEXT NOT NULL,
    model_version      TEXT NOT NULL,
    instrument_id      TEXT NOT NULL REFERENCES instruments(instrument_id),
    timeframe          TEXT NOT NULL,
    context_timeframe  TEXT NOT NULL,
    time_start         TIMESTAMPTZ NOT NULL,     -- requested [start, end) on open_time
    time_end           TIMESTAMPTZ NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('succeeded', 'failed')),
    observations       INTEGER NOT NULL DEFAULT 0,
    observations_new   INTEGER NOT NULL DEFAULT 0,
    transitions_new    INTEGER NOT NULL DEFAULT 0,
    contracts_new      INTEGER NOT NULL DEFAULT 0,
    dataset_refs       JSONB NOT NULL DEFAULT '[]'::jsonb,
    summary            JSONB NOT NULL DEFAULT '{}'::jsonb,
    error              TEXT,
    code_commit        TEXT,
    started_at         TIMESTAMPTZ NOT NULL,
    finished_at        TIMESTAMPTZ NOT NULL,
    FOREIGN KEY (model_id, model_version) REFERENCES regime_models(model_id, model_version)
);
CREATE INDEX regime_runs_lookup ON regime_runs (instrument_id, timeframe, model_id, started_at DESC);

CREATE TABLE regime_observations (
    instrument_id          TEXT NOT NULL REFERENCES instruments(instrument_id),
    timeframe              TEXT NOT NULL,
    model_id               TEXT NOT NULL,
    model_version          TEXT NOT NULL,
    feature_timestamp      TIMESTAMPTZ NOT NULL,  -- close_time of the last bar used
    open_time              TIMESTAMPTZ NOT NULL,
    regime_id              TEXT NOT NULL UNIQUE,  -- MarketRegime.regime_id
    regime_label           TEXT NOT NULL CHECK (regime_label IN ('bullish_low_vol', 'bullish_high_vol',
                               'bearish_low_vol', 'bearish_high_vol', 'sideways_low_vol', 'sideways_high_vol', 'unknown')),
    raw_label              TEXT NOT NULL,         -- before minimum-dwell filtering
    trend_state            TEXT NOT NULL CHECK (trend_state IN ('bullish', 'bearish', 'neutral', 'unknown')),
    volatility_state       TEXT NOT NULL CHECK (volatility_state IN ('low', 'normal', 'high', 'unknown')),
    momentum_state         TEXT NOT NULL CHECK (momentum_state IN ('positive', 'negative', 'neutral', 'unknown')),
    liquidity_state        TEXT NOT NULL CHECK (liquidity_state IN ('healthy', 'thin', 'stressed', 'unavailable')),
    funding_rate_zscore    DOUBLE PRECISION,
    open_interest_change_pct DOUBLE PRECISION,
    derivatives_status     TEXT NOT NULL,
    confidence             DOUBLE PRECISION,
    confidence_calibrated  BOOLEAN NOT NULL,
    in_warmup              BOOLEAN NOT NULL,
    features               JSONB NOT NULL,        -- {feature column: value or null}
    content_hash           TEXT NOT NULL,         -- hash of label fields + features (idempotency check)
    run_id                 TEXT NOT NULL,         -- run that first wrote the row
    classified_at          TIMESTAMPTZ NOT NULL,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (instrument_id, timeframe, model_id, model_version, feature_timestamp),
    FOREIGN KEY (model_id, model_version) REFERENCES regime_models(model_id, model_version),
    CHECK (regime_label <> 'unknown' OR confidence IS NULL)
);
CREATE INDEX regime_observations_latest
    ON regime_observations (instrument_id, timeframe, model_id, feature_timestamp DESC);

CREATE TABLE regime_transitions (
    instrument_id        TEXT NOT NULL REFERENCES instruments(instrument_id),
    timeframe            TEXT NOT NULL,
    model_id             TEXT NOT NULL,
    model_version        TEXT NOT NULL,
    transition_time      TIMESTAMPTZ NOT NULL,   -- feature_timestamp of the first bar of the new regime
    from_label           TEXT NOT NULL,
    to_label             TEXT NOT NULL,
    previous_started_at  TIMESTAMPTZ NOT NULL,
    previous_dwell_bars  INTEGER NOT NULL CHECK (previous_dwell_bars >= 1),
    gap_bars             INTEGER NOT NULL CHECK (gap_bars >= 0),  -- unknown/missing bars in between
    confidence           DOUBLE PRECISION,
    run_id               TEXT NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (instrument_id, timeframe, model_id, model_version, transition_time),
    FOREIGN KEY (model_id, model_version) REFERENCES regime_models(model_id, model_version),
    CHECK (from_label <> to_label)
);

CREATE TRIGGER regime_models_append_only BEFORE UPDATE OR DELETE ON regime_models
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER regime_observations_append_only BEFORE UPDATE OR DELETE ON regime_observations
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER regime_transitions_append_only BEFORE UPDATE OR DELETE ON regime_transitions
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER regime_runs_append_only BEFORE UPDATE OR DELETE ON regime_runs
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
