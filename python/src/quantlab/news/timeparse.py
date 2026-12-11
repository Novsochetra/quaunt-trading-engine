"""Parsing of source-stated publication timestamps.

Rules (never guess):
* RFC-822 (RSS ``pubDate``) and ISO-8601 (Atom/``dc:date``) are supported.
* A timestamp without an explicit, recognised UTC offset (numeric, ``Z``/``UT``/``GMT``/``UTC``
  or a US RFC-822 zone name) is *unknown* (``None``), not assumed UTC.
* ``precision='day'`` when the stated time is exactly local midnight (feeds that only know the
  date, e.g. ``Fri, 20 Nov 2026 00:00:00 -0500``); the point-in-time rules then treat the item
  as available only at the end of that local day (see :mod:`quantlab.news.pit`).
"""

from __future__ import annotations

import email.utils
import re
from datetime import UTC, datetime, timedelta, timezone
from typing import Literal

Precision = Literal["second", "day"]

_ZULU_RE = re.compile(r"\s(Z|UT)$")
# Zone token must be explicit: a numeric offset or a well-known RFC-822 zone name. Python's
# parser silently maps missing/unknown zones to UTC, which we refuse (unknown != UTC).
_ZONE_RE = re.compile(r"\s([+-]\d{4}|GMT|UTC|EST|EDT|CST|CDT|MST|MDT|PST|PDT)$", re.I)


def _from_rfc822(raw: str) -> datetime | None:
    value = _ZULU_RE.sub(" +0000", raw.strip())
    if not _ZONE_RE.search(value):
        return None
    parsed = email.utils.parsedate_tz(value)
    if parsed is None or parsed[9] is None:
        return None
    try:
        local = datetime(*parsed[:6], tzinfo=timezone(timedelta(seconds=parsed[9])))
    except ValueError:
        return None
    return local


def _from_iso(raw: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt


def parse_feed_datetime(raw: str | None) -> tuple[datetime | None, Precision | None]:
    """Return ``(utc_datetime, precision)`` or ``(None, None)`` if unknown/unparseable."""
    if raw is None or not raw.strip():
        return None, None
    text = raw.strip()
    local = _from_iso(text) if re.match(r"^\d{4}-\d{2}-\d{2}T", text) else _from_rfc822(text)
    if local is None:
        return None, None
    precision: Precision = (
        "day"
        if (local.hour, local.minute, local.second, local.microsecond) == (0, 0, 0, 0)
        else "second"
    )
    return local.astimezone(UTC), precision
