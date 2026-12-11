"""Economic calendar: official schedule adapters and point-in-time versioning.

Adapters (official sources only):

* FOMC meetings - ``federalreserve.gov/monetarypolicy/fomccalendars.htm``. The page gives the
  meeting dates; the statement time-of-day is the Fed's standing practice of 2:00 p.m. ET on
  the last meeting day (convention, recorded in provenance notes). A meeting whose statement
  link is on the page is ``released``; its ``release_time`` is the publication time of that
  exact official press release when we have ingested it, else ``NULL``.
  Notation votes / unscheduled meetings are not scheduled events and are skipped.
* ECB Governing Council monetary policy meetings - ECB meeting calendar page. Decision day =
  "Day 2" (or a single-day monetary policy meeting); decision time 14:15 CET/CEST (standing
  ECB practice; convention). Non-monetary-policy meetings are skipped.
* BEA release schedule - ``bea.gov/news/schedule`` (date and ET time are stated per row).

Values: consensus/forecast values are not freely licensed. ``consensus`` stays ``NULL`` with
``consensus_status='unavailable'`` unless a licensed :class:`ConsensusProvider` supplies it
(none is provided). ``actual`` values are not parsed from these schedule pages, so ``actual`` is
``NULL`` / ``unavailable``.

Versioning: each distinct content of a series (``series_key``) is a new immutable record whose
``known_at`` is when we learned it and whose ``revision_of`` points to the previous version.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from quantlab.common.hashing import deterministic_id, sha256_json
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import to_iso_z
from quantlab.contracts.generated.economic_calendar_event_schema import EconomicCalendarEvent
from quantlab.news.models import Category

CALENDAR_PRODUCER = "engine02.news.calendar"
CALENDAR_VERSION = "1.0.0"
NEW_YORK = ZoneInfo("America/New_York")
FRANKFURT = ZoneInfo("Europe/Berlin")
FOMC_STATEMENT_TIME = time(14, 0)
ECB_DECISION_TIME = time(14, 15)

_MONTHS = {
    m: i
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1
    )
}

CalendarStatus = Literal["scheduled", "released", "revised", "cancelled"]


class CalendarParseError(ValueError):
    pass


@dataclass(frozen=True)
class CalendarEntry:
    """One parsed schedule entry (before point-in-time versioning)."""

    series_key: str
    name: str
    country: str
    category: Category
    importance: Literal["low", "medium", "high"]
    scheduled_time: datetime
    status: Literal["scheduled", "released"]
    match_terms: tuple[str, ...]
    release_url: str | None = None
    time_convention: str | None = None


class ConsensusProvider(Protocol):
    """Licensed consensus/forecast provider. No implementation ships (no licensed source)."""

    provider_id: str
    license: str

    def consensus(self, series_key: str) -> tuple[float, str | None] | None:
        """Return ``(value, unit)`` for the series or ``None`` if not covered."""
        ...


def _month(token: str) -> int:
    try:
        return _MONTHS[token.strip().lower()[:3]]
    except KeyError:
        raise CalendarParseError(f"unknown month {token!r}") from None


def _local(d: date, t: time, tz: ZoneInfo) -> datetime:
    return datetime.combine(d, t, tzinfo=tz).astimezone(UTC)


# --------------------------------------------------------------------------- FOMC
_FOMC_PANEL_RE = re.compile(r'<h4><a id="\d+">(\d{4}) FOMC Meetings</a></h4>')
_FOMC_ROW_RE = re.compile(
    r'fomc-meeting__month[^"]*"><strong>([^<]+)</strong></div>\s*'
    r'<div class="fomc-meeting__date[^"]*">([^<]+)</div>(.*?)(?=fomc-meeting__month|panel-footer|$)',
    re.S,
)
_FOMC_STATEMENT_RE = re.compile(r'href="(/newsevents/pressreleases/monetary\d{8}a\.htm)"')
FOMC_TERMS = (
    "fomc",
    "federal open market committee",
    "federal funds",
    "fed raises",
    "fed hikes",
    "fed cuts",
    "fed holds",
    "fed leaves",
    "fed meeting",
    "fed decision",
    "rate decision",
    "basis points",
    "economic projections",
    "monetary policy statement",
)


def parse_fomc_calendar(page: str, page_url: str) -> list[CalendarEntry]:
    """Parse the Fed's FOMC meeting calendar page (all years shown on the page)."""
    panels = list(_FOMC_PANEL_RE.finditer(page))
    if not panels:
        raise CalendarParseError("no FOMC meeting panels found")
    out: list[CalendarEntry] = []
    for i, panel in enumerate(panels):
        year = int(panel.group(1))
        end = panels[i + 1].start() if i + 1 < len(panels) else len(page)
        for row in _FOMC_ROW_RE.finditer(page[panel.end() : end]):
            month_txt, dates_txt, rest = (
                row.group(1),
                html.unescape(row.group(2)).strip(),
                row.group(3),
            )
            if (
                "(" in dates_txt
            ):  # notation vote / unscheduled / cancelled - not a scheduled meeting
                continue
            dates_txt = dates_txt.replace("*", "").strip()
            last_day = int(re.split(r"[-–]", dates_txt)[-1])
            months = month_txt.split("/")
            last_month = _month(months[-1])
            # "Dec/Jan" style rows would roll the year; not present on the page but handled.
            meeting_year = year + 1 if len(months) == 2 and _month(months[0]) > last_month else year
            decision_day = date(meeting_year, last_month, last_day)
            statement = _FOMC_STATEMENT_RE.search(rest)
            out.append(
                CalendarEntry(
                    series_key=f"fomc:{decision_day.isoformat()}",
                    name="FOMC meeting - policy statement",
                    country="US",
                    category="monetary_policy",
                    importance="high",
                    scheduled_time=_local(decision_day, FOMC_STATEMENT_TIME, NEW_YORK),
                    status="released" if statement else "scheduled",
                    match_terms=FOMC_TERMS,
                    release_url=(
                        f"https://www.federalreserve.gov{statement.group(1)}" if statement else None
                    ),
                    time_convention="statement time 14:00 America/New_York (Fed practice)",
                )
            )
    if not out:
        raise CalendarParseError("no FOMC meetings parsed")
    return out


# --------------------------------------------------------------------------- ECB
_ECB_ROW_RE = re.compile(r"<dt>\s*(\d{2})/(\d{2})/(\d{4})\s*</dt>\s*<dd>(.*?)</dd>", re.S)
ECB_TERMS = (
    "ecb",
    "european central bank",
    "governing council",
    "monetary policy decisions",
    "deposit facility rate",
    "lagarde",
)


def parse_ecb_calendar(page: str, page_url: str) -> list[CalendarEntry]:
    rows = list(_ECB_ROW_RE.finditer(page))
    if not rows:
        raise CalendarParseError("no ECB calendar rows found")
    meetings: dict[date, str] = {}
    for m in rows:
        text = re.sub(r"<[^>]+>", " ", html.unescape(m.group(4)))
        text = re.sub(r"\s+", " ", text).strip()
        low = text.lower()
        if "monetary policy meeting" not in low or "non-monetary" in low or "(day 1)" in low:
            continue
        meetings.setdefault(date(int(m.group(3)), int(m.group(2)), int(m.group(1))), text)
    out: list[CalendarEntry] = []
    for day, text in sorted(meetings.items()):
        if day + timedelta(days=1) in meetings:
            continue  # unlabelled first day of a two-day meeting; the decision is on the next day
        key = f"ecb_mp:{day.isoformat()}"
        out.append(
            CalendarEntry(
                series_key=key,
                name="ECB Governing Council - monetary policy decision",
                country="EU",
                category="monetary_policy",
                importance="high",
                scheduled_time=_local(day, ECB_DECISION_TIME, FRANKFURT),
                status="scheduled",
                match_terms=ECB_TERMS,
                time_convention="decision time 14:15 Europe/Berlin (ECB practice); "
                f"calendar text: {text}",
            )
        )
    return out


# --------------------------------------------------------------------------- BEA
_BEA_YEAR_RE = re.compile(r">Year (\d{4})<")
_BEA_ROW_RE = re.compile(
    r'<tr class="scheduled-releases-type-(\w+)">\s*<td[^>]*><div class="release-date">([^<]+)</div>'
    r"\s*<small[^>]*>([^<]+)</small>.*?release-title[^>]*>([^<]+)<",
    re.S,
)
_BEA_TERMS: tuple[tuple[str, tuple[str, ...], Literal["low", "medium", "high"]], ...] = (
    ("gdp", ("gdp", "gross domestic product"), "high"),
    ("personal income and outlays", ("personal income", "pce", "personal consumption"), "high"),
    (
        "international trade in goods and services",
        ("trade deficit", "trade balance", "trade in goods"),
        "medium",
    ),
    ("international transactions", ("international transactions", "current account"), "medium"),
)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _clock_time(text: str) -> time:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})\s*([AaPp])\.?[Mm]\.?", text.strip())
    if m is None:
        raise CalendarParseError(f"unparseable release time {text!r}")
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "p" else 0)
    return time(hour, int(m.group(2)))


def parse_bea_schedule(page: str, page_url: str) -> list[CalendarEntry]:
    year_m = _BEA_YEAR_RE.search(page)
    if year_m is None:
        raise CalendarParseError("BEA schedule year header not found")
    year = int(year_m.group(1))
    out: list[CalendarEntry] = []
    for m in _BEA_ROW_RE.finditer(page):
        kind, day_txt, time_txt, title = (html.unescape(g).strip() for g in m.groups())
        month_name, day_num = day_txt.split()
        clock = _clock_time(time_txt)
        release_day = date(year, _month(month_name), int(day_num))
        low = title.lower()
        terms: tuple[str, ...] = (low,)
        importance: Literal["low", "medium", "high"] = "low" if kind == "data" else "medium"
        for needle, kw, imp in _BEA_TERMS:
            if needle in low:
                terms, importance = kw, imp
                break
        out.append(
            CalendarEntry(
                series_key=f"bea:{_slug(title)}",
                name=title,
                country="US",
                category="macro_release",
                importance=importance,
                scheduled_time=_local(release_day, clock, NEW_YORK),
                status="scheduled",
                match_terms=terms,
                time_convention="time as stated on the BEA schedule (America/New_York)",
            )
        )
    return out


PARSERS = {
    "fomc_calendar": parse_fomc_calendar,
    "ecb_calendar": parse_ecb_calendar,
    "bea_schedule": parse_bea_schedule,
}


# --------------------------------------------------------------------------- versioning
@dataclass(frozen=True)
class StoredVersion:
    event_id: str
    content_hash: str
    status: str
    actual: float | None


def content_of(
    entry: CalendarEntry,
    release_time: datetime | None,
    consensus: float | None,
    actual: float | None,
    unit: str | None,
) -> dict[str, Any]:
    """Substantive content of a calendar version (changes create a new version)."""
    return {
        "name": entry.name,
        "country": entry.country,
        "category": entry.category,
        "importance": entry.importance,
        "scheduled_time": to_iso_z(entry.scheduled_time),
        "release_time": to_iso_z(release_time) if release_time else None,
        "status": entry.status,
        "consensus": consensus,
        "actual": actual,
        "unit": unit,
    }


def build_version(
    entry: CalendarEntry,
    *,
    source_url: str,
    page_hash: str,
    known_at: datetime,
    latest: StoredVersion | None,
    release_time: datetime | None = None,
    consensus: tuple[float, str | None] | None = None,
    consensus_provider: str | None = None,
) -> tuple[EconomicCalendarEvent, str] | None:
    """Return the new version (and its content hash), or ``None`` if nothing changed."""
    actual: float | None = None  # not parsed from schedule pages
    cons_value, unit = consensus if consensus is not None else (None, None)
    content = content_of(entry, release_time, cons_value, actual, unit)
    content_hash = sha256_json(content)
    if latest is not None and latest.content_hash == content_hash:
        return None
    status: CalendarStatus = entry.status
    if latest is not None and latest.status in {"released", "revised"} and latest.actual != actual:
        status = "revised"
    revision_of = latest.event_id if latest is not None else None
    event_id = deterministic_id(
        "ece", entry.series_key, content_hash, revision_of, to_iso_z(known_at)
    )
    notes = [f"series_key={entry.series_key}"]
    if entry.time_convention:
        notes.append(entry.time_convention)
    if consensus_provider:
        notes.append(f"consensus from licensed provider {consensus_provider}")
    sources: list[dict[str, Any]] = [
        {
            "kind": "url",
            "ref": source_url,
            "content_hash": page_hash,
            "retrieved_at": to_iso_z(known_at),
        }
    ]
    if entry.release_url:
        sources.append(
            {"kind": "url", "ref": entry.release_url, "content_hash": None, "retrieved_at": None}
        )
    model = EconomicCalendarEvent.model_validate(
        {
            "event_id": event_id,
            "name": entry.name,
            "country": entry.country,
            "category": entry.category,
            "importance": entry.importance,
            "scheduled_time": to_iso_z(entry.scheduled_time),
            "release_time": content["release_time"],
            "actual": actual,
            "consensus": cons_value,
            "previous": None,
            "unit": unit,
            "consensus_status": "observed" if cons_value is not None else "unavailable",
            "actual_status": "unavailable",
            "revision_of": revision_of,
            "status": status,
            "source_url": source_url,
            "known_at": to_iso_z(known_at),
            "provenance": provenance(
                CALENDAR_PRODUCER,
                CALENDAR_VERSION,
                sources=sources,
                created_at=known_at,
                notes="; ".join(notes),
            ),
        }
    )
    return model, content_hash
