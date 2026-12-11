"""Deterministic source verification (rules ``news.verify@1``). No LLM input is ever used.

Status precedence (first rule that applies):

1. ``retracted`` - an article of the event (any observed headline revision) carries a
   retraction marker (``Retracted:``/``Retraction:`` prefix, "retracts report/story", ...).
2. ``disputed`` - >= 2 independent publishers, and at least one article carries a denial marker
   ("denies", "refutes", "false report", ...) while another does not. The denial headlines are
   listed in ``conflicting_claims``.
3. ``verified_primary`` - the event contains an article from a primary source
   (``primary_official`` / ``primary_company``) whose URL host is on that source's own official
   domain list. ``primary_source_url`` = that article's original URL (the event's lead article
   if it is primary - e.g. the release linked from the official calendar - else the earliest).
4. ``corroborated`` - >= 2 independent publishers report it (independence = distinct
   registered publisher).
5. ``unverified`` - otherwise. A secondary article *citing* an official URL that we have not
   ingested does NOT verify it; the citation is recorded in ``notes`` only.

Human overrides are separate records with ``verified_by.type == 'human'`` (see
:func:`quantlab.news.service.record_human_verification`), always audit-logged.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from quantlab.common.hashing import sha256_json
from quantlab.news.models import PRIMARY_SOURCE_TYPES, ArticleRecord, VerificationStatus
from quantlab.news.sources import is_primary_url
from quantlab.news.urls import host_matches, host_of

VERIFIER_VERSION = "news.verify@1"

RETRACTION_RE = re.compile(
    r"^\s*(retracted|retraction|withdrawn)\s*[:\-]|\bretracts? (its |the )?(report|story|article)\b"
    r"|\b(story|article|report) (has been|was) (retracted|withdrawn)\b",
    re.I,
)
DENIAL_RE = re.compile(
    r"\b(denies|denied|refutes?|refuted|debunk(s|ed)?|false (report|claim|rumou?r)s?"
    r"|fake (news|report|announcement)|not true|rejects? (report|claim|rumou?r)s?)\b",
    re.I,
)


@dataclass(frozen=True)
class VerificationResult:
    status: VerificationStatus
    primary_source_url: str | None
    corroborating_urls: tuple[str, ...]
    independent_source_count: int
    conflicting_claims: tuple[str, ...]
    method: tuple[str, ...]
    notes: str | None

    def evidence_hash(self) -> str:
        return sha256_json(
            {
                "status": self.status,
                "primary": self.primary_source_url,
                "corroborating": sorted(self.corroborating_urls),
                "count": self.independent_source_count,
                "conflicts": sorted(self.conflicting_claims),
                "method": list(self.method),
                "version": VERIFIER_VERSION,
            }
        )


def _is_primary(a: ArticleRecord) -> bool:
    return (
        a.source_type in PRIMARY_SOURCE_TYPES
        and bool(a.official_domains)
        and host_matches(host_of(a.url), a.official_domains)
    )


def verify_articles(
    articles: Sequence[ArticleRecord], lead: ArticleRecord | None = None
) -> VerificationResult:
    """Apply the rules. ``lead`` (the event's lead article, e.g. the official release matched to
    a calendar entry) is preferred as ``primary_source_url`` when it is itself primary."""
    if not articles:
        raise ValueError("cannot verify an event without articles")
    ordered = sorted(articles, key=lambda a: (a.discovered_at, a.article_id))
    publishers = sorted({a.publisher for a in ordered})
    method: list[str] = [f"rules:{VERIFIER_VERSION}", "independent_publisher_count"]
    notes: list[str] = []

    primaries = [a for a in ordered if _is_primary(a)]
    if lead is not None and lead in primaries:
        primaries.remove(lead)
        primaries.insert(0, lead)
    primary_url = primaries[0].url if primaries else None
    primary_publishers = {a.publisher for a in primaries}
    corroborating = tuple(
        a.url for a in ordered if a.url != primary_url and a.publisher not in primary_publishers
    )

    cited_official = sorted(
        {
            link
            for a in ordered
            if not _is_primary(a)
            for link in a.links
            if is_primary_url(host_of(link))
        }
    )
    if cited_official:
        method.append("official_link_cited")
        notes.append(
            "secondary articles cite official URL(s) not independently verified: "
            + ", ".join(cited_official[:5])
        )

    retraction = [
        h for a in ordered for h in (a.headline, *a.headline_history) if RETRACTION_RE.search(h)
    ]
    denials = [a for a in ordered if DENIAL_RE.search(a.headline)]
    non_denials = [a for a in ordered if not DENIAL_RE.search(a.headline)]
    conflicting: tuple[str, ...] = ()
    if len(publishers) >= 2 and denials and non_denials:
        conflicting = tuple(f"{a.publisher}: {a.headline}" for a in denials)

    status: VerificationStatus
    if retraction:
        status = "retracted"
        method.append("retraction_marker")
        notes.append("retraction marker: " + retraction[0])
    elif conflicting:
        status = "disputed"
        method.append("denial_marker_conflict")
    elif primaries:
        status = "verified_primary"
        method.append("official_domain_match")
    elif len(publishers) >= 2:
        status = "corroborated"
    else:
        status = "unverified"
    return VerificationResult(
        status=status,
        primary_source_url=primary_url,
        corroborating_urls=corroborating,
        independent_source_count=len(publishers),
        conflicting_claims=conflicting,
        method=tuple(method),
        notes="; ".join(notes) or None,
    )
