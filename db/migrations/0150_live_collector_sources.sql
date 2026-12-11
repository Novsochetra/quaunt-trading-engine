-- Engine 01 live collector (ts/market-collector): data sources for live WebSocket datasets.
-- Seed rows only; no tables. Referenced by dataset_versions.source_id of the live compaction.
INSERT INTO data_sources (source_id, name, kind, base_url, collection_method, license_notes) VALUES
    ('binance_spot_ws', 'Binance Spot public WebSocket streams (data-stream.binance.vision)', 'exchange_ws',
     'wss://data-stream.binance.vision', 'live collector: raw JSONL with receive timestamps, compacted hourly to Parquet',
     'Binance public market data'),
    ('binance_usdm_ws', 'Binance USD-M futures public WebSocket streams (fstream)', 'exchange_ws',
     'wss://fstream.binance.com', 'live collector; geo-blocked (HTTP 451) from the dev environment',
     'Binance public market data')
ON CONFLICT (source_id) DO NOTHING;
