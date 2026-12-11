-- Engine 05 - Strategy Research: specification registry (immutable versions), parameters,
-- signals, backtest runs, parameter searches/trials, candidates and research rejections.
-- Stage changes (approval) are NOT recorded here: Engine 06 owns them (strategy_approvals).

CREATE TABLE strategies (
    strategy_id   TEXT PRIMARY KEY CHECK (strategy_id ~ '^[A-Z]{2,5}-[0-9]{3}$'),
    name          TEXT NOT NULL,
    family        TEXT NOT NULL,
    instrument_id TEXT NOT NULL REFERENCES instruments(instrument_id),
    timeframe     TEXT NOT NULL,
    created_by    TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per immutable version. Any rule/parameter change = new version with parent + reason.
CREATE TABLE strategy_versions (
    strategy_id     TEXT NOT NULL REFERENCES strategies(strategy_id),
    version         TEXT NOT NULL CHECK (version ~ '^[0-9]+\.[0-9]+\.[0-9]+$'),
    parent_version  TEXT,
    change_reason   TEXT,
    registered_stage TEXT NOT NULL CHECK (registered_stage = 'research_candidate'),
    spec            JSONB NOT NULL,            -- StrategySpecification contract payload
    semantic_hash   TEXT NOT NULL,             -- hash of behaviour-defining fields
    code_module     TEXT NOT NULL,
    code_entrypoint TEXT NOT NULL,
    code_commit     TEXT,
    created_by      TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (strategy_id, version),
    FOREIGN KEY (strategy_id, parent_version) REFERENCES strategy_versions(strategy_id, version),
    CHECK (parent_version IS NULL OR (change_reason IS NOT NULL AND length(btrim(change_reason)) > 0))
);

CREATE TABLE strategy_parameters (
    strategy_id  TEXT NOT NULL,
    version      TEXT NOT NULL,
    name         TEXT NOT NULL,
    value        JSONB NOT NULL,
    rationale    TEXT NOT NULL CHECK (length(btrim(rationale)) > 0),
    research_ref TEXT,
    PRIMARY KEY (strategy_id, version, name),
    FOREIGN KEY (strategy_id, version) REFERENCES strategy_versions(strategy_id, version)
);

-- Research-level rejection of a version (kept forever, with reason). Not a stage change.
CREATE TABLE strategy_version_rejections (
    rejection_id BIGSERIAL PRIMARY KEY,
    strategy_id  TEXT NOT NULL,
    version      TEXT NOT NULL,
    reason       TEXT NOT NULL CHECK (length(btrim(reason)) > 0),
    evidence     JSONB NOT NULL DEFAULT '{}'::jsonb,   -- e.g. backtest run ids
    actor        TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (strategy_id, version) REFERENCES strategy_versions(strategy_id, version)
);

CREATE TABLE backtest_runs (
    run_id          TEXT PRIMARY KEY,
    request_id      TEXT NOT NULL,
    strategy_id     TEXT NOT NULL,
    version         TEXT NOT NULL,
    engine          TEXT NOT NULL CHECK (engine IN ('vectorized', 'event_driven')),
    purpose         TEXT NOT NULL CHECK (purpose IN ('exploration', 'param_search', 'validation', 'report')),
    status          TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
    time_start      TIMESTAMPTZ NOT NULL,
    time_end        TIMESTAMPTZ NOT NULL,
    request         JSONB NOT NULL,            -- BacktestRequest contract payload
    datasets        JSONB NOT NULL,            -- DatasetRef payloads actually read
    code_commit     TEXT,
    params          JSONB NOT NULL,            -- effective parameters
    params_hash     TEXT NOT NULL,
    cost_assumptions JSONB NOT NULL,           -- CostAssumptions + slippage model params
    initial_capital NUMERIC NOT NULL,
    random_seed     BIGINT,
    metrics         JSONB,                     -- PerformanceMetrics payload
    regime_breakdown JSONB,
    diagnostics     JSONB NOT NULL DEFAULT '{}'::jsonb,
    equity_ref      JSONB,                     -- DatasetRef of the equity curve (derived Parquet)
    trades_ref      JSONB,                     -- DatasetRef of TradeOutcome records (derived Parquet)
    trade_count     INTEGER,
    param_search_id TEXT,
    error           TEXT,
    created_by      TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (strategy_id, version) REFERENCES strategy_versions(strategy_id, version)
);
CREATE INDEX backtest_runs_strategy ON backtest_runs (strategy_id, version, created_at DESC);

CREATE TABLE strategy_signals (
    signal_id        TEXT PRIMARY KEY,
    idempotency_key  TEXT NOT NULL UNIQUE,
    strategy_id      TEXT NOT NULL,
    strategy_version TEXT NOT NULL,
    mode             TEXT NOT NULL CHECK (mode IN ('backtest', 'paper', 'live')),
    bar_close_time   TIMESTAMPTZ NOT NULL,
    action           TEXT NOT NULL,
    target_exposure  DOUBLE PRECISION NOT NULL,
    backtest_run_id  TEXT REFERENCES backtest_runs(run_id),
    payload          JSONB NOT NULL,           -- StrategySignal contract payload
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (strategy_id, strategy_version) REFERENCES strategy_versions(strategy_id, version)
);
CREATE INDEX strategy_signals_lookup ON strategy_signals (strategy_id, strategy_version, mode, bar_close_time);

CREATE TABLE parameter_searches (
    search_id    TEXT PRIMARY KEY,
    strategy_id  TEXT NOT NULL,
    version      TEXT NOT NULL,
    method       TEXT NOT NULL CHECK (method IN ('grid', 'random')),
    space        JSONB NOT NULL,
    random_seed  BIGINT,
    engine       TEXT NOT NULL,
    time_start   TIMESTAMPTZ NOT NULL,
    time_end     TIMESTAMPTZ NOT NULL,
    objective    TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    n_trials     INTEGER NOT NULL DEFAULT 0,
    created_by   TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at  TIMESTAMPTZ,
    FOREIGN KEY (strategy_id, version) REFERENCES strategy_versions(strategy_id, version)
);

-- Every trial is recorded (failed ones too): the count feeds multiple-testing awareness.
CREATE TABLE parameter_trials (
    search_id    TEXT NOT NULL REFERENCES parameter_searches(search_id),
    trial_index  INTEGER NOT NULL CHECK (trial_index >= 0),
    params       JSONB NOT NULL,
    params_hash  TEXT NOT NULL,
    run_id       TEXT REFERENCES backtest_runs(run_id),
    status       TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
    objective_value DOUBLE PRECISION,
    metrics      JSONB,
    error        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (search_id, trial_index)
);

CREATE TABLE strategy_candidates (
    candidate_id     TEXT PRIMARY KEY,
    strategy_id      TEXT NOT NULL,
    version          TEXT NOT NULL,
    requested_stage  TEXT NOT NULL CHECK (requested_stage IN ('exploratory_backtest', 'methodology_review')),
    rank_score       DOUBLE PRECISION,
    parameter_trials INTEGER NOT NULL CHECK (parameter_trials >= 1),
    payload          JSONB NOT NULL,           -- StrategyCandidate contract payload
    created_by       TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (strategy_id, version) REFERENCES strategy_versions(strategy_id, version)
);

-- Immutability: specifications, parameters, signals, rejections and candidates are append-only.
CREATE TRIGGER strategy_versions_append_only BEFORE UPDATE OR DELETE ON strategy_versions
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER strategy_parameters_append_only BEFORE UPDATE OR DELETE ON strategy_parameters
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER strategy_signals_append_only BEFORE UPDATE OR DELETE ON strategy_signals
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER strategy_version_rejections_append_only BEFORE UPDATE OR DELETE ON strategy_version_rejections
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER strategy_candidates_append_only BEFORE UPDATE OR DELETE ON strategy_candidates
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER backtest_runs_append_only BEFORE UPDATE OR DELETE ON backtest_runs
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER parameter_trials_append_only BEFORE UPDATE OR DELETE ON parameter_trials
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
