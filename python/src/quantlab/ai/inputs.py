"""Turn contract payloads into model input documents and load inputs from the contract store.

The AI layer consumes only validated contract payloads (``quantlab.contracts``), never engine
internals, so it works against whatever the engines publish.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, TypeVar

import psycopg
from pydantic import BaseModel

from quantlab.ai.guardrails import InputDocument
from quantlab.common.contract_store import record_key
from quantlab.contracts import contract_name_of, from_payload, schema_for, to_payload
from quantlab.contracts.generated.data_quality_report_schema import DataQualityReport
from quantlab.contracts.generated.market_regime_schema import MarketRegime
from quantlab.contracts.generated.market_snapshot_schema import MarketSnapshot
from quantlab.contracts.generated.news_event_schema import NewsEvent

M = TypeVar("M", bound=BaseModel)


def contract_document(model: BaseModel) -> InputDocument:
    """A validated contract as an input document; its id is the contract's record key."""
    title = contract_name_of(model)
    payload = to_payload(model)
    return InputDocument(doc_id=record_key(title, payload), kind=title, content=payload)


def text_document(doc_id: str, text: str) -> InputDocument:
    return InputDocument(doc_id=doc_id, kind="text", content=text, source_kind="other")


def schema_definitions(docs: Sequence[InputDocument]) -> dict[str, dict[str, Any]]:
    return {d.kind: schema_for(d.kind) for d in docs if d.kind != "text"}


@dataclass(frozen=True)
class BriefInputs:
    day: date
    snapshots: list[MarketSnapshot]
    regimes: list[MarketRegime]
    news: list[NewsEvent]
    quality_reports: list[DataQualityReport]


def _load_by_day(
    conn: psycopg.Connection[Any], model_cls: type[M], fields: Sequence[str], day: date
) -> list[M]:
    conditions = " OR ".join("left(payload->>%s, 10) = %s" for _ in fields)
    params: list[Any] = [model_cls.__name__]
    for f in fields:
        params.extend([f, day.isoformat()])
    rows = conn.execute(
        f"""SELECT payload FROM contract_records WHERE contract_type = %s AND ({conditions})
            ORDER BY record_key""",
        params,
    ).fetchall()
    return [from_payload(model_cls, r["payload"]) for r in rows]


def load_brief_inputs(conn: psycopg.Connection[Any], day: date) -> BriefInputs:
    """Inputs for the daily briefing on ``day`` (UTC) from the contract store."""
    return BriefInputs(
        day=day,
        snapshots=_load_by_day(conn, MarketSnapshot, ["as_of"], day),
        regimes=_load_by_day(conn, MarketRegime, ["feature_timestamp"], day),
        news=_load_by_day(conn, NewsEvent, ["first_published_at", "first_discovered_at"], day),
        quality_reports=_load_by_day(conn, DataQualityReport, ["checked_at"], day),
    )
