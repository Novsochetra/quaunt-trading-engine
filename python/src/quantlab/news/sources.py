"""Source registry: which feeds/calendars Engine 02 collects, and which domains are primary.

Reachability was probed from the development environment on 2026-12-11 (see
``docs/engines/engine02_news_events.md``). Unreachable sources stay registered but disabled,
with the probe result in ``status_note``, so they can be enabled when the network allows.
"""

from __future__ import annotations

from quantlab.news.models import SourceSpec
from quantlab.news.urls import host_matches

# Domains whose own announcements count as primary (official institutions / the company or
# project itself). Used by verification (primary vs secondary) and to recognise citations of
# original announcements in secondary articles.
OFFICIAL_DOMAINS: frozenset[str] = frozenset(
    {
        # US government / regulators / statistics
        "federalreserve.gov",
        "newyorkfed.org",
        "sec.gov",
        "cftc.gov",
        "treasury.gov",
        "bls.gov",
        "bea.gov",
        "census.gov",
        "fdic.gov",
        "occ.gov",
        "occ.treas.gov",
        "justice.gov",
        "whitehouse.gov",
        "congress.gov",
        "federalregister.gov",
        # International / other central banks and regulators
        "ecb.europa.eu",
        "europa.eu",
        "esma.europa.eu",
        "eba.europa.eu",
        "bankofengland.co.uk",
        "fca.org.uk",
        "boj.or.jp",
        "fsa.go.jp",
        "bis.org",
        "fsb.org",
        "imf.org",
        "sfc.hk",
        "hkma.gov.hk",
        "mas.gov.sg",
        "pboc.gov.cn",
    }
)
COMPANY_PRIMARY_DOMAINS: frozenset[str] = frozenset(
    {
        "bitcoincore.org",
        "coinbase.com",
        "binance.com",
        "kraken.com",
        "blackrock.com",
        "ishares.com",
        "fidelity.com",
        "grayscale.com",
        "strategy.com",
        "tether.to",
        "circle.com",
        "ethereum.org",
        "blog.ethereum.org",
    }
)
PRIMARY_DOMAINS: frozenset[str] = OFFICIAL_DOMAINS | COMPANY_PRIMARY_DOMAINS


# Restricted government TLDs/second-level domains: any host under them is an official source.
GOVERNMENT_SUFFIXES: tuple[str, ...] = ("gov", "gov.uk", "mil")


def is_primary_url(url_host: str) -> bool:
    return host_matches(url_host, PRIMARY_DOMAINS) or host_matches(url_host, GOVERNMENT_SUFFIXES)


_FED = ("federalreserve.gov",)
_SEC = ("sec.gov",)

SOURCES: tuple[SourceSpec, ...] = (
    # --- Official institutional sources (primary) -------------------------------------------
    SourceSpec(
        "fed_press_monetary",
        "Federal Reserve Board - press releases (monetary policy)",
        "Federal Reserve Board",
        "feed",
        "https://www.federalreserve.gov/feeds/press_monetary.xml",
        "primary_official",
        _FED,
        ("US",),
        "monetary_policy",
    ),
    SourceSpec(
        "fed_press_all",
        "Federal Reserve Board - press releases (all)",
        "Federal Reserve Board",
        "feed",
        "https://www.federalreserve.gov/feeds/press_all.xml",
        "primary_official",
        _FED,
        ("US",),
    ),
    SourceSpec(
        "fed_speeches",
        "Federal Reserve Board - speeches",
        "Federal Reserve Board",
        "feed",
        "https://www.federalreserve.gov/feeds/speeches.xml",
        "primary_official",
        _FED,
        ("US",),
        "monetary_policy",
    ),
    SourceSpec(
        "sec_press",
        "SEC - press releases",
        "U.S. Securities and Exchange Commission",
        "feed",
        "https://www.sec.gov/news/pressreleases.rss",
        "primary_official",
        _SEC,
        ("US",),
        "regulation_legal",
    ),
    SourceSpec(
        "sec_statements",
        "SEC - public statements",
        "U.S. Securities and Exchange Commission",
        "feed",
        "https://www.sec.gov/news/statements.rss",
        "primary_official",
        _SEC,
        ("US",),
        "regulation_legal",
    ),
    SourceSpec(
        "cftc_press",
        "CFTC - press releases",
        "U.S. Commodity Futures Trading Commission",
        "feed",
        "https://www.cftc.gov/RSS/RSSGP/rssgp.xml",
        "primary_official",
        ("cftc.gov",),
        ("US",),
        "regulation_legal",
    ),
    SourceSpec(
        "ecb_press",
        "ECB - press releases, speeches, interviews",
        "European Central Bank",
        "feed",
        "https://www.ecb.europa.eu/rss/press.html",
        "primary_official",
        ("ecb.europa.eu",),
        ("EU",),
        "monetary_policy",
    ),
    SourceSpec(
        "boe_news",
        "Bank of England - news",
        "Bank of England",
        "feed",
        "https://www.bankofengland.co.uk/rss/news",
        "primary_official",
        ("bankofengland.co.uk",),
        ("GB",),
    ),
    SourceSpec(
        "boj_whatsnew",
        "Bank of Japan - what's new",
        "Bank of Japan",
        "feed",
        "https://www.boj.or.jp/en/rss/whatsnew.xml",
        "primary_official",
        ("boj.or.jp",),
        ("JP",),
    ),
    SourceSpec(
        "bea_releases",
        "U.S. Bureau of Economic Analysis - releases",
        "U.S. Bureau of Economic Analysis",
        "feed",
        "https://apps.bea.gov/rss/rss.xml",
        "primary_official",
        ("bea.gov",),
        ("US",),
        "macro_release",
    ),
    SourceSpec(
        "bitcoincore_org",
        "Bitcoin Core - announcements and releases",
        "Bitcoin Core",
        "feed",
        "https://bitcoincore.org/en/rss.xml",
        "primary_company",
        ("bitcoincore.org",),
        (),
        "bitcoin_network",
    ),
    # --- Secondary news ---------------------------------------------------------------------
    SourceSpec(
        "bitcoinops",
        "Bitcoin Optech newsletter",
        "Bitcoin Optech",
        "feed",
        "https://bitcoinops.org/feed.xml",
        "secondary_news",
        (),
        (),
        "bitcoin_network",
    ),
    SourceSpec(
        "cointelegraph",
        "Cointelegraph",
        "Cointelegraph",
        "feed",
        "https://cointelegraph.com/rss",
        "secondary_news",
    ),
    SourceSpec(
        "theblock",
        "The Block",
        "The Block",
        "feed",
        "https://www.theblock.co/rss.xml",
        "secondary_news",
    ),
    SourceSpec(
        "bitcoinmagazine",
        "Bitcoin Magazine",
        "Bitcoin Magazine",
        "feed",
        "https://bitcoinmagazine.com/feed",
        "secondary_news",
    ),
    SourceSpec(
        "newsbtc",
        "NewsBTC",
        "NewsBTC",
        "feed",
        "https://www.newsbtc.com/feed/",
        "secondary_news",
    ),
    SourceSpec(
        "bbc_business",
        "BBC News - Business",
        "BBC News",
        "feed",
        "https://feeds.bbci.co.uk/news/business/rss.xml",
        "secondary_news",
    ),
    # --- Official calendars -------------------------------------------------------------------
    SourceSpec(
        "fed_fomc_calendar",
        "Federal Reserve - FOMC meeting calendar",
        "Federal Reserve Board",
        "fomc_calendar",
        "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
        "primary_official",
        _FED,
        ("US",),
        "monetary_policy",
    ),
    SourceSpec(
        "ecb_mp_calendar",
        "ECB - Governing Council meeting calendar",
        "European Central Bank",
        "ecb_calendar",
        "https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html",
        "primary_official",
        ("ecb.europa.eu",),
        ("EU",),
        "monetary_policy",
    ),
    SourceSpec(
        "bea_release_schedule",
        "BEA - release schedule",
        "U.S. Bureau of Economic Analysis",
        "bea_schedule",
        "https://www.bea.gov/news/schedule",
        "primary_official",
        ("bea.gov",),
        ("US",),
        "macro_release",
    ),
    # --- Registered but unreachable from the development environment (2026-12-11) -----------
    SourceSpec(
        "bls_latest",
        "BLS - latest releases",
        "U.S. Bureau of Labor Statistics",
        "feed",
        "https://www.bls.gov/feed/bls_latest.rss",
        "primary_official",
        ("bls.gov",),
        ("US",),
        "macro_release",
        enabled=False,
        status_note="HTTP 403 (bot protection) from dev environment, 2026-12-11",
    ),
    SourceSpec(
        "treasury_press",
        "U.S. Treasury - press releases",
        "U.S. Department of the Treasury",
        "feed",
        "https://home.treasury.gov/news/press-releases/feed",
        "primary_official",
        ("treasury.gov",),
        ("US",),
        enabled=False,
        status_note="HTTP 404 (no public RSS at this URL), 2026-12-11",
    ),
    SourceSpec(
        "imf_news",
        "IMF - news",
        "International Monetary Fund",
        "feed",
        "https://www.imf.org/en/News/rss?language=eng",
        "primary_official",
        ("imf.org",),
        (),
        enabled=False,
        status_note="HTTP 403 from dev environment, 2026-12-11",
    ),
    SourceSpec(
        "bitcoin_core_github_releases",
        "bitcoin/bitcoin GitHub releases (Atom)",
        "Bitcoin Core",
        "feed",
        "https://github.com/bitcoin/bitcoin/releases.atom",
        "primary_company",
        ("github.com",),
        (),
        "bitcoin_network",
        enabled=False,
        status_note="HTTP 403 (egress proxy policy) from dev environment, 2026-12-11; "
        "bitcoincore.org feed used instead",
    ),
    SourceSpec(
        "coindesk",
        "CoinDesk",
        "CoinDesk",
        "feed",
        "https://www.coindesk.com/arc/outboundfeeds/rss/",
        "secondary_news",
        enabled=False,
        status_note="HTTP 403 from dev environment, 2026-12-11",
    ),
    SourceSpec(
        "decrypt",
        "Decrypt",
        "Decrypt",
        "feed",
        "https://decrypt.co/feed",
        "secondary_news",
        enabled=False,
        status_note="connection timeout from dev environment, 2026-12-11",
    ),
)

SOURCES_BY_ID: dict[str, SourceSpec] = {s.source_id: s for s in SOURCES}
FEED_KINDS = frozenset({"feed"})
CALENDAR_KINDS = frozenset({"fomc_calendar", "ecb_calendar", "bea_schedule"})


def get_source(source_id: str) -> SourceSpec:
    try:
        return SOURCES_BY_ID[source_id]
    except KeyError:
        raise KeyError(f"unknown news source {source_id!r}") from None
