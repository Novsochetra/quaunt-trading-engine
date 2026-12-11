-- Foundation schema: reference data, dataset registry, feature registry, contract store,
-- AI output records and append-only audit log. Shared by all engines.

CREATE TABLE exchanges (
    exchange_id   TEXT PRIMARY KEY,               -- e.g. 'binance'
    name          TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE instruments (
    instrument_id TEXT PRIMARY KEY,               -- e.g. 'binance:usdm_perp:BTCUSDT'
    exchange_id   TEXT NOT NULL REFERENCES exchanges(exchange_id),
    market_type   TEXT NOT NULL CHECK (market_type IN ('spot', 'usdm_perp')),
    symbol        TEXT NOT NULL,
    base_asset    TEXT NOT NULL,
    quote_asset   TEXT NOT NULL,
    price_precision    INTEGER,
    quantity_precision INTEGER,
    tick_size     NUMERIC,
    lot_size      NUMERIC,
    active        BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (exchange_id, market_type, symbol)
);

CREATE TABLE data_sources (
    source_id         TEXT PRIMARY KEY,           -- e.g. 'binance_vision_bulk'
    name              TEXT NOT NULL,
    kind              TEXT NOT NULL CHECK (kind IN ('exchange_rest', 'exchange_ws', 'bulk_archive', 'rss', 'official_api', 'calendar', 'manual', 'other')),
    base_url          TEXT,
    collection_method TEXT NOT NULL,
    license_notes     TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Immutable dataset versions. Files are written once to Parquet; rows here are never updated
-- except to mark superseded/quality status.
CREATE TABLE dataset_versions (
    dataset_id      TEXT NOT NULL,                -- logical dataset e.g. 'candles.binance.spot.BTCUSDT.1h'
    dataset_version INTEGER NOT NULL CHECK (dataset_version >= 1),
    dataset_kind    TEXT NOT NULL,
    layer           TEXT NOT NULL CHECK (layer IN ('raw', 'normalized', 'derived')),
    instrument_id   TEXT REFERENCES instruments(instrument_id),
    timeframe       TEXT,
    time_start      TIMESTAMPTZ,
    time_end        TIMESTAMPTZ,
    row_count       BIGINT NOT NULL CHECK (row_count >= 0),
    uri             TEXT NOT NULL,
    content_hash    TEXT NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    schema_version  TEXT NOT NULL,
    source_id       TEXT REFERENCES data_sources(source_id),
    parent_refs     JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (dataset_id, dataset_version),
    UNIQUE (dataset_id, content_hash)
);

CREATE TABLE ingestion_jobs (
    job_id        TEXT PRIMARY KEY,
    job_type      TEXT NOT NULL,
    source_id     TEXT REFERENCES data_sources(source_id),
    instrument_id TEXT REFERENCES instruments(instrument_id),
    params        JSONB NOT NULL DEFAULT '{}'::jsonb,
    status        TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'partial')),
    started_at    TIMESTAMPTZ NOT NULL,
    finished_at   TIMESTAMPTZ,
    rows_ingested BIGINT NOT NULL DEFAULT 0,
    error         TEXT,
    result        JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX ingestion_jobs_type_started ON ingestion_jobs (job_type, started_at DESC);

CREATE TABLE feature_definitions (
    name        TEXT NOT NULL,
    version     INTEGER NOT NULL CHECK (version >= 1),
    payload     JSONB NOT NULL,                  -- FeatureDefinition contract
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (name, version)
);

-- Persisted, validated inter-engine contract records (append-only).
CREATE TABLE contract_records (
    contract_type   TEXT NOT NULL,               -- JSON Schema title, e.g. 'MarketRegime'
    record_key      TEXT NOT NULL,               -- natural id of the record
    schema_version  TEXT NOT NULL,
    producer        TEXT NOT NULL,
    payload         JSONB NOT NULL,
    payload_hash    TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (contract_type, record_key)
);
CREATE INDEX contract_records_type_created ON contract_records (contract_type, created_at DESC);

CREATE TABLE ai_outputs (
    output_id       TEXT PRIMARY KEY,
    provider        TEXT NOT NULL,
    model           TEXT NOT NULL,
    task_type       TEXT NOT NULL,
    prompt_id       TEXT NOT NULL,
    prompt_version  INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('draft', 'reviewed', 'accepted', 'rejected')),
    payload         JSONB NOT NULL,              -- AIOutputRecord contract
    created_at      TIMESTAMPTZ NOT NULL,
    reviewed_by     TEXT,
    reviewed_at     TIMESTAMPTZ
);
CREATE INDEX ai_outputs_task_created ON ai_outputs (task_type, created_at DESC);

-- Append-only audit log. UPDATE/DELETE are blocked by trigger.
CREATE TABLE audit_logs (
    audit_id    BIGSERIAL PRIMARY KEY,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor_type  TEXT NOT NULL CHECK (actor_type IN ('human', 'system', 'ai')),
    actor_id    TEXT NOT NULL,
    action      TEXT NOT NULL,
    subject_type TEXT NOT NULL,
    subject_id  TEXT NOT NULL,
    details     JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX audit_logs_subject ON audit_logs (subject_type, subject_id, occurred_at);

CREATE FUNCTION forbid_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_logs_append_only BEFORE UPDATE OR DELETE ON audit_logs
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER contract_records_append_only BEFORE UPDATE OR DELETE ON contract_records
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

INSERT INTO exchanges (exchange_id, name) VALUES ('binance', 'Binance');
INSERT INTO instruments (instrument_id, exchange_id, market_type, symbol, base_asset, quote_asset) VALUES
    ('binance:spot:BTCUSDT', 'binance', 'spot', 'BTCUSDT', 'BTC', 'USDT'),
    ('binance:usdm_perp:BTCUSDT', 'binance', 'usdm_perp', 'BTCUSDT', 'BTC', 'USDT');
