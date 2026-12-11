"""Deterministic deduplication / grouping of articles into events (rules ``news.dedup@1``).

Level 0 - identical canonical URL: the same article (one ``news_articles`` row; handled at
ingestion, see :mod:`quantlab.news.urls`).

Pairwise rules between a new article *a* and an article *b* already in an event (first match in
this order wins; the new article joins the event with the best match, ties -> earliest event):

1. ``calendar_anchor`` - both matched the same official calendar entry (same scheduled event).
2. ``cites_original`` - an article links to the canonical URL of a *primary-source* article of
   another publisher (e.g. a report citing the official press release), within 7 days, and
   the two headlines share at least one specific token.
3. ``headline_near_duplicate`` - within 72h and token-set Jaccard >= 0.5, or overlap
   coefficient >= 0.8 with >= 4 shared tokens (syndication). For two articles of the SAME
   publisher only Jaccard >= 0.9 counts (re-posts); rules 4-5 never apply to one publisher.
4. ``headline_similar`` - different publishers, within 24h, Jaccard >= 0.25 and >= 3 shared
   *specific* tokens (not generic market/institutional vocabulary, month names or years).
5. ``entity_time`` - different publishers, within 24h, same category, >= 2 shared specific
   entities and Jaccard >= 0.15.

Tokens: NFKC, lower-case, split on non-alphanumerics, English stop words removed, a light
plural/possessive stemmer. Times are article availability times (:mod:`quantlab.news.pit`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from quantlab.news.classify import normalize_text

DEDUP_VERSION = "news.dedup@1"

NEAR_DUP_JACCARD = 0.5
SAME_PUBLISHER_JACCARD = 0.9
NEAR_DUP_OVERLAP = 0.8
NEAR_DUP_MIN_SHARED = 4
SIMILAR_JACCARD = 0.25
SIMILAR_MIN_SPECIFIC_SHARED = 3
ENTITY_MIN_SHARED = 2
ENTITY_JACCARD = 0.15
WINDOW_NEAR_DUP = timedelta(hours=72)
WINDOW_SIMILAR = timedelta(hours=24)
WINDOW_CITATION = timedelta(days=7)

METHOD_PRIORITY = (
    "calendar_anchor",
    "cites_original",
    "headline_near_duplicate",
    "headline_similar",
    "entity_time",
)

STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "but",
        "by",
        "for",
        "from",
        "has",
        "have",
        "he",
        "her",
        "his",
        "how",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "our",
        "over",
        "says",
        "say",
        "said",
        "she",
        "so",
        "than",
        "that",
        "the",
        "their",
        "them",
        "they",
        "this",
        "to",
        "under",
        "up",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "why",
        "will",
        "with",
        "would",
        "after",
        "before",
        "about",
        "amid",
        "as",
        "new",
        "more",
        "most",
        "could",
        "can",
        "may",
        "might",
        "not",
        "no",
        "yes",
        "just",
        "than",
        "then",
        "out",
        "off",
        "per",
        "via",
        "vs",
        "here",
        "there",
        "report",
        "reports",
        "reportedly",
    ]
)
GENERIC_TOKENS = frozenset(
    [
        "bitcoin",
        "btc",
        "crypto",
        "cryptocurrency",
        "market",
        "markets",
        "price",
        "prices",
        "trader",
        "traders",
        "trading",
        "investor",
        "investors",
        "analyst",
        "analysts",
        "week",
        "day",
        "today",
        "year",
        "news",
        "data",
        "us",
        "u",
        "s",
        "fed",
        # institutional boilerplate (recurring document types, not topics)
        "minute",
        "meeting",
        "committee",
        "statement",
        "release",
        "board",
        "update",
        "speech",
        "interview",
        "press",
        "announce",
        "announcement",
        "issue",
        "quarter",
        "q1",
        "q2",
        "q3",
        "q4",
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
    ]
)
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")


def specific(toks: frozenset[str]) -> frozenset[str]:
    """Tokens that identify a topic: not generic vocabulary, months or years."""
    return frozenset(t for t in toks if t not in GENERIC_TOKENS and not _YEAR_RE.match(t))


_TOKEN_SPLIT = re.compile(r"[^a-z0-9]+")


def _stem(tok: str) -> str:
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def tokens(text: str) -> frozenset[str]:
    norm = normalize_text(text).lower().replace("'s", "")
    return frozenset(_stem(t) for t in _TOKEN_SPLIT.split(norm) if t and t not in STOPWORDS)


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def overlap(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


@dataclass(frozen=True)
class GroupingFeatures:
    article_id: str
    publisher: str
    canonical_url: str
    time: datetime  # availability time
    tokens: frozenset[str]
    entities: frozenset[str]
    category: str
    calendar_series: str | None
    cited: frozenset[str]  # canonical URLs this article links to
    is_primary: bool = False  # from a primary (official/company) source


@dataclass(frozen=True)
class Match:
    method: str
    score: float

    def rank(self) -> tuple[int, float]:
        return (-METHOD_PRIORITY.index(self.method), self.score)


def match_articles(a: GroupingFeatures, b: GroupingFeatures) -> Match | None:
    dt = abs(a.time - b.time)
    if a.calendar_series is not None and a.calendar_series == b.calendar_series:
        return Match("calendar_anchor", 1.0)
    if (
        dt <= WINDOW_CITATION
        and a.publisher != b.publisher
        and (
            (b.is_primary and b.canonical_url in a.cited)
            or (a.is_primary and a.canonical_url in b.cited)
        )
        and specific(a.tokens & b.tokens)
    ):
        return Match("cites_original", 1.0)
    if dt > WINDOW_NEAR_DUP:
        return None
    j = jaccard(a.tokens, b.tokens)
    shared = a.tokens & b.tokens
    if a.publisher == b.publisher:
        # Same publisher: only (near-)identical headlines are re-posts; similar headlines from
        # one publisher are usually distinct items (e.g. two interviews of the same person).
        if j >= SAME_PUBLISHER_JACCARD:
            return Match("headline_near_duplicate", round(j, 4))
        return None
    if j >= NEAR_DUP_JACCARD or (
        overlap(a.tokens, b.tokens) >= NEAR_DUP_OVERLAP and len(shared) >= NEAR_DUP_MIN_SHARED
    ):
        return Match("headline_near_duplicate", round(j, 4))
    if dt > WINDOW_SIMILAR:
        return None
    if j >= SIMILAR_JACCARD and len(specific(shared)) >= SIMILAR_MIN_SPECIFIC_SHARED:
        return Match("headline_similar", round(j, 4))
    if (
        a.category == b.category
        and len(a.entities & b.entities) >= ENTITY_MIN_SHARED
        and j >= ENTITY_JACCARD
    ):
        return Match("entity_time", round(j, 4))
    return None


def best_event(
    new: GroupingFeatures,
    candidates: Mapping[str, Sequence[GroupingFeatures]],
    event_order: Mapping[str, tuple[datetime, str]],
) -> tuple[str, Match] | None:
    """Pick the event the new article belongs to (or ``None`` -> it starts a new event).

    ``event_order`` maps event_id -> (first availability time, event_id) for tie-breaking.
    """
    best: tuple[tuple[int, float], tuple[datetime, str], str, Match] | None = None
    for event_id, members in candidates.items():
        for member in members:
            if member.article_id == new.article_id:
                continue
            m = match_articles(new, member)
            if m is None:
                continue
            key = m.rank()
            order = event_order[event_id]
            if best is None or key > best[0] or (key == best[0] and order < best[1]):
                best = (key, order, event_id, m)
    return None if best is None else (best[2], best[3])
