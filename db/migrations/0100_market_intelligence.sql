-- Engine 01 - Market Intelligence: data sources, data-quality reports and exchange/API error log.
-- Time series live in Parquet (DatasetStore); only metadata and reports are relational.

INSERT INTO data_sources (source_id, name, kind, base_url, collection_method, license_notes) VALUES
    ('binance_vision_archive', 'Binance public data archive (data.binance.vision)', 'bulk_archive',
     'https://data.binance.vision/data', 'daily/monthly zip download verified against published .CHECKSUM (SHA-256)',
     'Binance public market data'),
    ('binance_spot_rest', 'Binance Spot public market-data REST (data-api.binance.vision)', 'exchange_rest',
     'https://data-api.binance.vision', 'REST polling (klines, depth, exchangeInfo)', 'Binance public market data'),
    ('binance_usdm_rest', 'Binance USD-M futures REST (fapi)', 'exchange_rest',
     'https://fapi.binance.com', 'REST polling; geo-blocked (HTTP 451) from the dev environment', 'Binance public market data')
ON CONFLICT (source_id) DO NOTHING;

-- One row per DataQualityReport (full payload also in contract_records).
CREATE TABLE data_quality_reports (
    report_id         TEXT PRIMARY KEY,
    instrument_id     TEXT NOT NULL REFERENCES instruments(instrument_id),
    dataset_kind      TEXT NOT NULL,
    timeframe         TEXT,
    dataset_id        TEXT,
    dataset_version   INTEGER,
    job_id            TEXT REFERENCES ingestion_jobs(job_id),
    status            TEXT NOT NULL CHECK (status IN ('pass', 'warn', 'fail')),
    checked_at        TIMESTAMPTZ NOT NULL,
    time_start        TIMESTAMPTZ NOT NULL,
    time_end          TIMESTAMPTZ NOT NULL,
    expected_rows     BIGINT,
    observed_rows     BIGINT NOT NULL,
    missing_count     BIGINT NOT NULL,
    duplicate_count   BIGINT NOT NULL,
    outlier_count     BIGINT NOT NULL,
    malformed_count   BIGINT NOT NULL,
    stale             BOOLEAN NOT NULL,
    max_timestamp_drift_ms BIGINT,
    payload           JSONB NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX data_quality_reports_lookup
    ON data_quality_reports (instrument_id, dataset_kind, timeframe, checked_at DESC);

-- Exchange/API errors observed by adapters (retried or final), for the quality monitor.
CREATE TABLE market_api_errors (
    error_id      BIGSERIAL PRIMARY KEY,
    occurred_at   TIMESTAMPTZ NOT NULL,
    source_id     TEXT REFERENCES data_sources(source_id),
    job_id        TEXT REFERENCES ingestion_jobs(job_id),
    method        TEXT NOT NULL,
    url           TEXT NOT NULL,
    status_code   INTEGER,
    error         TEXT NOT NULL,
    retried       BOOLEAN NOT NULL
);
CREATE INDEX market_api_errors_source_time ON market_api_errors (source_id, occurred_at DESC);
