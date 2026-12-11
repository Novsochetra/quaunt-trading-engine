"""Deterministic rules: classification, dedup, verification, point-in-time alignment."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from quantlab.news.classify import CalendarRef, classify, match_calendar
from quantlab.news.dedup import GroupingFeatures, best_event, match_articles, tokens
from quantlab.news.pit import article_available_at, build_event_view
from quantlab.news.verify import verify_articles
from tests.news._helpers import synthetic_article

T0 = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)

# ----------------------------------------------------------------------------- classification


@pytest.mark.parametrize(
    ("headline", "hint", "category", "event_type"),
    [
        (
            "Federal Reserve issues FOMC statement",
            "monetary_policy",
            "monetary_policy",
            "rate_decision",
        ),
        (
            "Fed raises rates by 25 basis points, projects further hikes in 2027",
            None,
            "monetary_policy",
            "rate_decision",
        ),
        (
            "Minutes of the Federal Open Market Committee, October 27-28, 2026",
            None,
            "monetary_policy",
            "fomc_minutes",
        ),
        (
            "US inflation holds at 3.7%, offers little relief for battered crypto markets",
            None,
            "macro_release",
            "economic_release",
        ),
        (
            "Washington state judge rules Coinbase staking is not a security",
            None,
            "regulation_legal",
            "court_ruling",
        ),
        (
            "SEC Proposes Amendments to Broker-Dealer Financial Responsibility Requirements for Crypto Assets",
            "regulation_legal",
            "regulation_legal",
            "rulemaking",
        ),
        ("Bitcoin Core 30.5 released", "bitcoin_network", "bitcoin_network", "software_release"),
        (
            "Ledger users urged to update devices over Bitcoin Taproot flaw",
            None,
            "hack_exploit",
            "security_advisory",
        ),
        (
            "Triple-leveraged Bitcoin ETF sheds 16.5% on first day of trading",
            None,
            "institutional_etf",
            "etf",
        ),
        (
            "Synthetic exchange halts withdrawals at Binance after outage",
            None,
            "exchange_incident",
            "exchange_outage",
        ),
        ("First meeting of the Systemic Resilience Council", None, "other", "general_news"),
    ],
)
def test_classification_of_real_headlines(
    headline: str, hint: str | None, category: str, event_type: str
) -> None:
    cls = classify([headline], None, hint)  # type: ignore[arg-type]
    assert (cls.category, cls.event_type) == (category, event_type)
    assert cls.version == "news.classify@1"


def test_exchange_rule_requires_an_exchange_entity_synthetic() -> None:
    assert (
        classify(["Synthetic factory halts production after outage"]).category
        != "exchange_incident"
    )


def test_assets_entities_geography() -> None:
    cls = classify(
        ["Washington judge rules Coinbase staking is not a security, ends 3.5-year legal battle"],
        "Bitcoin and ETH holders ...",
    )
    assert cls.assets == ("BTC", "ETH")
    assert ("Coinbase", "exchange") in {(e.name, e.type) for e in cls.entities}
    assert "US" in cls.geography
    fed = classify(["Federal Reserve issues FOMC statement"], None, "monetary_policy", ["US"])
    assert {e.name for e in fed.entities} >= {"Federal Reserve", "Federal Open Market Committee"}
    assert fed.geography == ("US",)
    ecb = classify(["Christine Lagarde: Why financial literacy matters for Europe's future"])
    assert "EU" in ecb.geography and "Christine Lagarde" in {e.name for e in ecb.entities}


def _cal(series: str, anchor: datetime, known: datetime, terms: tuple[str, ...]) -> CalendarRef:
    return CalendarRef(f"ece_{series}_{known.isoformat()}", series, series, anchor, known, terms)


def test_calendar_match_window_terms_and_point_in_time() -> None:
    fomc = _cal("fomc:2030-01-01", T0, T0 - timedelta(days=30), ("fomc", "fed raises"))
    text = "Fed raises rates by 25 basis points"
    assert match_calendar(text, T0 + timedelta(hours=2), T0 + timedelta(hours=3), [fomc]) == fomc
    # outside [-1h, +36h]
    assert match_calendar(text, T0 - timedelta(hours=2), T0, [fomc]) is None
    assert match_calendar(text, T0 + timedelta(hours=37), T0 + timedelta(hours=38), [fomc]) is None
    # terms must match
    assert match_calendar("Unrelated headline", T0, T0, [fomc]) is None
    # schedule not yet known when the article was discovered -> unexpected
    late = _cal("fomc:2030-01-01", T0, T0 + timedelta(days=1), ("fomc", "fed raises"))
    assert match_calendar(text, T0, T0 + timedelta(hours=1), [late]) is None


# ----------------------------------------------------------------------------- dedup


def _f(
    n: int,
    headline: str,
    publisher: str,
    t: datetime = T0,
    *,
    entities: frozenset[str] = frozenset(),
    category: str = "other",
    series: str | None = None,
    cited: frozenset[str] = frozenset(),
    primary: bool = False,
) -> GroupingFeatures:
    return GroupingFeatures(
        article_id=f"a{n}",
        publisher=publisher,
        canonical_url=f"https://{publisher.lower().replace(' ', '')}.example/{n}",
        time=t,
        tokens=tokens(headline),
        entities=entities,
        category=category,
        calendar_series=series,
        cited=cited,
        is_primary=primary,
    )


def test_syndicated_headlines_are_near_duplicates() -> None:
    a = _f(1, "Washington state judge rules Coinbase staking is not a security", "Cointelegraph")
    b = _f(
        2,
        "Washington judge rules Coinbase staking is not a security, ends 3.5-year legal battle",
        "The Block",
        T0 + timedelta(hours=3),
    )
    m = match_articles(a, b)
    assert m is not None and m.method == "headline_near_duplicate"


def test_similar_headlines_from_different_publishers() -> None:
    a = _f(
        1,
        "Maxine Waters retakes House Financial Services lead as Democrats eye crypto scrutiny: reports",
        "The Block",
    )
    b = _f(
        2,
        "Maxine Waters Wins House Financial Services Gavel 153-107 as Democrats Target Trump Crypto Deals",
        "Bitcoin Magazine",
        T0 + timedelta(hours=1),
    )
    m = match_articles(a, b)
    assert m is not None and m.method == "headline_similar" and m.score >= 0.25


def test_similar_headlines_from_same_publisher_stay_separate() -> None:
    a = _f(1, "Piero Cipollone: Interview with The Banker", "European Central Bank")
    b = _f(2, "Piero Cipollone: Interview with The Asian Banker", "European Central Bank")
    assert match_articles(a, b) is None
    c = _f(3, "Piero Cipollone: Interview with The Banker", "European Central Bank")
    assert match_articles(a, c) is not None  # identical re-post


def test_time_window_limits_grouping() -> None:
    a = _f(1, "Washington state judge rules Coinbase staking is not a security", "Cointelegraph")
    b = _f(
        2,
        "Washington state judge rules Coinbase staking is not a security",
        "The Block",
        T0 + timedelta(hours=73),
    )
    assert match_articles(a, b) is None


def test_entity_time_rule() -> None:
    ents = frozenset({"Ledger", "Taproot"})
    a = _f(
        1,
        "Ledger users urged to update devices over Bitcoin Taproot flaw",
        "Cointelegraph",
        entities=ents,
        category="hack_exploit",
    )
    b = _f(
        2,
        "Synthetic: Ledger devices with Taproot keys need firmware patch",
        "Synthetic Wire",
        T0 + timedelta(hours=2),
        entities=ents,
        category="hack_exploit",
    )
    m = match_articles(a, b)
    assert m is not None and m.method == "entity_time"
    # same entities but a different category -> not the same event
    other = _f(
        4,
        "Synthetic: Ledger devices with Taproot keys need firmware patch",
        "Synthetic Wire",
        T0,
        entities=ents,
        category="bitcoin_network",
    )
    assert match_articles(a, other) is None
    # unrelated headlines do not merge on entities alone (needs Jaccard >= 0.15)
    c = _f(
        3,
        "Completely different synthetic topic",
        "Synthetic Wire",
        entities=ents,
        category="hack_exploit",
    )
    assert match_articles(a, c) is None


def test_calendar_anchor_and_citation_rules() -> None:
    a = _f(
        1,
        "Federal Reserve issues FOMC statement",
        "Federal Reserve Board",
        series="fomc:2026-12-09",
    )
    b = _f(
        2,
        "Fed raises rates by 25 basis points, projects further hikes in 2027",
        "Cointelegraph",
        series="fomc:2026-12-09",
    )
    assert match_articles(a, b) == match_articles(b, a)
    assert match_articles(a, b).method == "calendar_anchor"  # type: ignore[union-attr]
    c = _f(3, "Synthetic regulator fines exchange", "Synthetic Regulator", primary=True)
    d = _f(
        4,
        "Synthetic outlet: exchange hit with record fine",
        "Synthetic Wire",
        T0 + timedelta(days=3),
        cited=frozenset({c.canonical_url}),
    )
    assert match_articles(c, d).method == "cites_original"  # type: ignore[union-attr]
    # citing a secondary article, citing oneself, or citing an unrelated topic does not group
    secondary = _f(5, "Synthetic regulator fines exchange", "Other Wire")
    cites_secondary = _f(
        8,
        "Synthetic outlet: exchange hit with record fine",
        "Synthetic Wire",
        T0 + timedelta(days=3),
        cited=frozenset({secondary.canonical_url}),
    )
    assert match_articles(secondary, cites_secondary) is None
    same_pub = _f(
        6,
        "Synthetic regulator fines exchange again",
        "Synthetic Regulator",
        cited=frozenset({c.canonical_url}),
    )
    assert match_articles(c, same_pub) is None
    unrelated = _f(
        7, "Weekly newsletter roundup", "Synthetic Wire", cited=frozenset({c.canonical_url})
    )
    assert match_articles(c, unrelated) is None


def test_best_event_prefers_strongest_rule_then_earliest_event() -> None:
    new = _f(9, "Fed raises rates by 25 basis points", "Cointelegraph", series="fomc:x")
    ev_a = [_f(1, "Fed raises rates by 25 basis points says synthetic", "Synthetic Wire")]
    ev_b = [
        _f(2, "Federal Reserve issues FOMC statement", "Federal Reserve Board", series="fomc:x")
    ]
    order = {"ev_a": (T0, "ev_a"), "ev_b": (T0 + timedelta(seconds=1), "ev_b")}
    chosen = best_event(new, {"ev_a": ev_a, "ev_b": ev_b}, order)
    assert chosen is not None and chosen[0] == "ev_b" and chosen[1].method == "calendar_anchor"
    tie = best_event(new, {"ev_b": ev_a, "ev_a": ev_a}, order)
    assert tie is not None and tie[0] == "ev_a"
    assert best_event(_f(5, "Nothing alike", "X"), {"ev_a": ev_a}, order) is None


# ----------------------------------------------------------------------------- verification

FED = ("federalreserve.gov",)


def test_primary_official_source_is_verified_primary() -> None:
    fed = synthetic_article(
        1,
        "Federal Reserve issues FOMC statement",
        publisher="Federal Reserve Board",
        source_type="primary_official",
        url="https://www.federalreserve.gov/x.htm",
        official_domains=FED,
    )
    news = synthetic_article(2, "Fed raises rates", publisher="Cointelegraph")
    res = verify_articles([news, fed])
    assert res.status == "verified_primary"
    assert res.primary_source_url == "https://www.federalreserve.gov/x.htm"
    assert res.corroborating_urls == (news.url,)
    assert res.independent_source_count == 2
    assert "official_domain_match" in res.method


def test_primary_type_on_foreign_domain_is_not_primary_synthetic() -> None:
    fake = synthetic_article(
        1,
        "Federal Reserve issues FOMC statement",
        publisher="Federal Reserve Board",
        source_type="primary_official",
        url="https://federalreserve.gov.mirror.example/x",
        official_domains=FED,
    )
    assert verify_articles([fake]).status == "unverified"


def test_single_secondary_source_stays_unverified_even_if_it_cites_official_url() -> None:
    a = synthetic_article(
        1, "Synthetic: regulator acts against exchange", links=("https://dfi.wa.gov/news/press/x",)
    )
    res = verify_articles([a])
    assert res.status == "unverified"
    assert res.primary_source_url is None
    assert "official_link_cited" in res.method and "dfi.wa.gov" in (res.notes or "")


def test_two_independent_publishers_corroborate_but_one_publisher_twice_does_not() -> None:
    a = synthetic_article(1, "Synthetic claim", publisher="Wire A")
    b = synthetic_article(2, "Synthetic claim again", publisher="Wire B")
    c = synthetic_article(3, "Synthetic claim repeated", publisher="Wire A")
    assert verify_articles([a, b]).status == "corroborated"
    assert verify_articles([a, c]).status == "unverified"


def test_denial_makes_event_disputed_synthetic() -> None:
    a = synthetic_article(1, "Synthetic exchange hacked, $10M drained", publisher="Wire A")
    b = synthetic_article(2, "Synthetic exchange denies hack reports", publisher="Wire B")
    res = verify_articles([a, b])
    assert res.status == "disputed"
    assert res.conflicting_claims == ("Wire B: Synthetic exchange denies hack reports",)


def test_retraction_wins_synthetic() -> None:
    a = synthetic_article(1, "Retracted: Synthetic ETF approved", publisher="Wire A")
    b = synthetic_article(2, "Synthetic ETF approved", publisher="Wire B")
    assert verify_articles([a, b]).status == "retracted"
    edited = synthetic_article(3, "Synthetic ETF approved", publisher="Wire C")
    edited = edited.__class__(
        **{**edited.__dict__, "headline_history": ("Retraction: Synthetic ETF approved",)}
    )
    assert verify_articles([edited]).status == "retracted"


def test_evidence_hash_is_deterministic() -> None:
    a = synthetic_article(1, "Synthetic claim", publisher="Wire A")
    assert verify_articles([a]).evidence_hash() == verify_articles([a]).evidence_hash()


# ----------------------------------------------------------------------------- point in time


def test_article_availability_rules() -> None:
    pub = T0
    a = synthetic_article(1, "x", published_at=pub, discovered_at=pub + timedelta(hours=2))
    assert article_available_at(a) == (pub, "published_at")
    unknown = synthetic_article(2, "x", published_at=None, discovered_at=pub)
    unknown = unknown.__class__(
        **{**unknown.__dict__, "published_at": None, "published_precision": None}
    )
    assert article_available_at(unknown) == (pub, "discovered_at")
    future = synthetic_article(3, "x", published_at=pub + timedelta(hours=5), discovered_at=pub)
    assert article_available_at(future) == (pub, "discovered_at")
    midnight = datetime(2030, 1, 1, tzinfo=UTC)
    day = synthetic_article(
        4, "x", published_at=midnight, discovered_at=midnight + timedelta(days=3), precision="day"
    )
    assert article_available_at(day) == (midnight + timedelta(days=1), "published_at")
    day_soon = synthetic_article(
        5, "x", published_at=midnight, discovered_at=midnight + timedelta(hours=6), precision="day"
    )
    assert article_available_at(day_soon) == (midnight + timedelta(hours=6), "discovered_at")


def test_event_view_only_uses_information_visible_at_as_of() -> None:
    early = synthetic_article(1, "Synthetic exchange hacked", publisher="Wire A", discovered_at=T0)
    late = synthetic_article(
        2,
        "Synthetic exchange hacked confirms",
        publisher="Wire B",
        discovered_at=T0 + timedelta(hours=5),
    )
    assert build_event_view("nev_s", [early, late], [], T0 - timedelta(seconds=1)) is None
    view = build_event_view("nev_s", [early, late], [], T0 + timedelta(hours=1))
    assert view is not None and [a.article_id for a in view.articles] == [early.article_id]
    full = build_event_view("nev_s", [early, late], [], T0 + timedelta(hours=6))
    assert full is not None and len(full.articles) == 2


def test_scheduled_event_aligns_on_calendar_release_time() -> None:
    anchor = T0
    v1 = CalendarRef("ece_v1", "fomc:s", "FOMC", anchor, anchor - timedelta(days=60), ("fomc",))
    v2 = CalendarRef(
        "ece_v2",
        "fomc:s",
        "FOMC",
        anchor + timedelta(minutes=1),
        anchor + timedelta(days=2),
        ("fomc",),
        anchor_is_release=True,
    )
    art = synthetic_article(
        1,
        "Synthetic FOMC statement",
        published_at=anchor,
        discovered_at=anchor + timedelta(hours=1),
    )
    at_t1 = build_event_view("nev_s", [art], [v1, v2], anchor + timedelta(hours=2))
    assert at_t1 is not None and at_t1.calendar == v1 and at_t1.alignment == "scheduled_time"
    later = build_event_view("nev_s", [art], [v1, v2], anchor + timedelta(days=3))
    assert later is not None and later.calendar == v2 and later.alignment == "release_time"
    assert later.available_at == anchor + timedelta(minutes=1)
    unscheduled = build_event_view("nev_s", [art], [], anchor + timedelta(days=3))
    assert (
        unscheduled is not None
        and unscheduled.calendar is None
        and unscheduled.alignment == "published_at"
    )
