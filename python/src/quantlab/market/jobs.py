"""``ingestion_jobs`` records and persisted exchange/API errors."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common.hashing import new_id
from quantlab.common.timeutils import Clock, system_clock
from quantlab.market.adapters.http import ApiError

JobStatus = str  # 'running' | 'succeeded' | 'failed' | 'partial'


class JobRecorder:
    """Create an ``ingestion_jobs`` row (status ``running``) and finish it later.

    The caller owns the transaction. On failure the CLI rolls back and records a ``failed`` job
    in a fresh transaction (see :func:`record_failed_job`).
    """

    def __init__(
        self,
        conn: psycopg.Connection[Any],
        *,
        job_type: str,
        source_id: str | None,
        instrument_id: str,
        params: dict[str, Any],
        clock: Clock = system_clock,
    ) -> None:
        self.conn = conn
        self.clock = clock
        self.job_id = new_id("job")
        self.started_at: datetime = clock()
        conn.execute(
            """INSERT INTO ingestion_jobs (job_id, job_type, source_id, instrument_id, params,
                   status, started_at) VALUES (%s,%s,%s,%s,%s,'running',%s)""",
            (self.job_id, job_type, source_id, instrument_id, Jsonb(params), self.started_at),
        )

    def record_api_errors(self, errors: list[ApiError]) -> None:
        for e in errors:
            self.conn.execute(
                """INSERT INTO market_api_errors (occurred_at, source_id, job_id, method, url,
                       status_code, error, retried) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    e.occurred_at,
                    e.source_id,
                    self.job_id,
                    e.method,
                    e.url,
                    e.status_code,
                    e.error,
                    e.retried,
                ),
            )

    def finish(
        self,
        status: JobStatus,
        *,
        rows_ingested: int,
        result: dict[str, Any],
        error: str | None = None,
    ) -> None:
        self.conn.execute(
            """UPDATE ingestion_jobs SET status=%s, finished_at=%s, rows_ingested=%s, result=%s,
                   error=%s WHERE job_id=%s""",
            (status, self.clock(), rows_ingested, Jsonb(result), error, self.job_id),
        )


def record_failed_job(
    conn: psycopg.Connection[Any],
    *,
    job_type: str,
    source_id: str | None,
    instrument_id: str,
    params: dict[str, Any],
    error: str,
    clock: Clock = system_clock,
) -> str:
    job = JobRecorder(
        conn,
        job_type=job_type,
        source_id=source_id,
        instrument_id=instrument_id,
        params=params,
        clock=clock,
    )
    job.finish("failed", rows_ingested=0, result={}, error=error[:2000])
    return job.job_id
