"""Engine 01 live market data: compaction of the TypeScript live collector's raw JSONL output.

The collector itself lives in ``ts/market-collector`` (ADR 0002); this package turns its completed
hourly partitions into immutable raw-layer Parquet datasets plus ``DataQualityReport`` records.
"""

from quantlab.market.live.compaction import CompactionOptions, DatasetResult, compact_day

__all__ = ["CompactionOptions", "DatasetResult", "compact_day"]
