"""Official calendar adapters (recorded pages) and point-in-time versioning rules."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from quantlab.contracts import to_payload
from quantlab.news.calendar import (
    CalendarParseError,
    StoredVersion,
    build_version,
    parse_bea_schedule,
    parse_ecb_calendar,
    parse_fomc_calendar,
)
from tests.news._helpers import RETRIEVED_AT, fixture_bytes

FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"


def _page(name: str) -> str:
    return fixture_bytes(name).decode()


def test_fomc_calendar_parse() -> None:
    entries = parse_fomc_calendar(_page("fed_fomccalendars.htm"), FOMC_URL)
    by_key = {e.series_key: e for e in entries}
    assert len(entries) == 56  # 8 scheduled meetings x 2021-2027 (notation vote skipped)
    dec = by_key["fomc:2026-12-09"]
    # 2:00 p.m. America/New_York (EST) == 19:00Z
    assert dec.scheduled_time == datetime(2026, 12, 9, 19, tzinfo=UTC)
    assert dec.status == "released"
    assert (
        dec.release_url
        == "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm"
    )
    # summer meeting: EDT -> 18:00Z
    assert by_key["fomc:2026-07-29"].scheduled_time == datetime(2026, 7, 29, 18, tzinfo=UTC)
    future = by_key["fomc:2027-01-27"]
    assert future.status == "scheduled" and future.release_url is None
    # "Apr/May 30-1" style row: decision on the 1st of the second month
    assert "fomc:2024-05-01" in by_key
    assert "fomc:2025-08-22" not in by_key  # notation vote is not a scheduled meeting


def test_ecb_calendar_parse_decision_days_only() -> None:
    entries = parse_ecb_calendar(_page("ecb_mgcgc_calendar.htm"), "https://www.ecb.europa.eu/x")
    keys = [e.series_key for e in entries]
    assert keys[0] == "ecb_mp:2026-12-17"
    assert entries[0].scheduled_time == datetime(2026, 12, 17, 13, 15, tzinfo=UTC)  # 14:15 CET
    assert "ecb_mp:2026-12-16" not in keys  # day 1
    assert "ecb_mp:2027-02-24" not in keys  # non-monetary policy meeting
    # unlabelled first day (11/10/2028) followed by "Day 2" on 12/10/2028
    assert "ecb_mp:2028-10-12" in keys and "ecb_mp:2028-10-11" not in keys
    assert len(entries) == 17


def test_bea_schedule_parse() -> None:
    entries = parse_bea_schedule(_page("bea_schedule.htm"), "https://www.bea.gov/news/schedule")
    assert len(entries) == 4
    pio = next(
        e for e in entries if e.series_key == "bea:personal-income-and-outlays-november-2026"
    )
    assert pio.scheduled_time == datetime(2026, 12, 23, 13, 30, tzinfo=UTC)  # 8:30 AM ET
    assert pio.importance == "high" and "pce" in pio.match_terms
    data_row = next(e for e in entries if "experimental" in e.series_key)
    assert (
        data_row.scheduled_time == datetime(2026, 12, 18, 15, tzinfo=UTC)
        and data_row.importance == "low"
    )


def test_parsers_reject_unrelated_pages() -> None:
    with pytest.raises(CalendarParseError):
        parse_fomc_calendar("<html>nothing</html>", FOMC_URL)
    with pytest.raises(CalendarParseError):
        parse_bea_schedule("<html>nothing</html>", "x")


def test_versioning_new_unchanged_and_revision() -> None:
    entry = next(
        e
        for e in parse_fomc_calendar(_page("fed_fomccalendars.htm"), FOMC_URL)
        if e.series_key == "fomc:2026-12-09"
    )
    first = build_version(
        entry, source_url=FOMC_URL, page_hash="0" * 64, known_at=RETRIEVED_AT, latest=None
    )
    assert first is not None
    model, chash = first
    payload = to_payload(model)
    assert payload["revision_of"] is None and payload["status"] == "released"
    assert payload["consensus"] is None and payload["consensus_status"] == "unavailable"
    assert payload["actual"] is None and payload["actual_status"] == "unavailable"
    assert payload["known_at"] == "2026-12-11T10:00:16Z"
    stored = StoredVersion(model.event_id, chash, "released", None)
    # same content -> no new version (idempotent)
    assert (
        build_version(
            entry,
            source_url=FOMC_URL,
            page_hash="1" * 64,
            known_at=RETRIEVED_AT + timedelta(hours=1),
            latest=stored,
        )
        is None
    )
    # we learn the official release time later -> new version linked to the previous one
    second = build_version(
        entry,
        source_url=FOMC_URL,
        page_hash="1" * 64,
        known_at=RETRIEVED_AT + timedelta(hours=1),
        latest=stored,
        release_time=datetime(2026, 12, 9, 19, tzinfo=UTC),
    )
    assert second is not None
    m2 = to_payload(second[0])
    assert m2["revision_of"] == model.event_id and m2["event_id"] != model.event_id
    assert m2["release_time"] == "2026-12-09T19:00:00Z" and m2["known_at"] == "2026-12-11T11:00:16Z"


def test_licensed_consensus_value_is_recorded_synthetic() -> None:
    entry = parse_bea_schedule(_page("bea_schedule.htm"), "https://www.bea.gov/news/schedule")[0]
    built = build_version(
        entry,
        source_url="https://www.bea.gov/news/schedule",
        page_hash="0" * 64,
        known_at=RETRIEVED_AT,
        latest=None,
        consensus=(1.5, "pct"),
        consensus_provider="synthetic_licensed_provider",
    )
    assert built is not None
    payload = to_payload(built[0])
    assert (
        payload["consensus"] == 1.5
        and payload["consensus_status"] == "observed"
        and payload["unit"] == "pct"
    )
    assert "synthetic_licensed_provider" in payload["provenance"]["notes"]
