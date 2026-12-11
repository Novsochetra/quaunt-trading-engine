"""Deterministic event classification (rules ``news.classify@1``).

Inputs: headline(s), source summary, source category hint and source geography. Output:
category, event type, assets, entities, geography and the rule hits that produced them.

Scoring: every rule whose pattern occurs in the headline scores ``2 * weight``, in the summary
``1 * weight`` (each rule counted at most once per field); the source's category hint adds
``HINT_WEIGHT``. The highest-scoring category wins; ties are broken by
:data:`CATEGORY_PRIORITY`. ``event_type`` is the best-scoring rule of the winning category.
No hits and no hint -> ``other`` / ``general_news``. Changing any rule bumps
:data:`CLASSIFIER_VERSION`.

Calendar matching (:func:`match_calendar`) decides *scheduled vs unexpected*: an article is
scheduled if an official calendar entry that the system already knew (``known_at <=
discovered_at``) has an anchor time (release time, else scheduled time) within
``[anchor - 1h, anchor + 36h]`` of the article's availability time and one of the entry's
match terms occurs in the text.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from quantlab.news.models import Category

CLASSIFIER_VERSION = "news.classify@1"
HINT_WEIGHT = 1.5
CALENDAR_WINDOW_BEFORE = timedelta(hours=1)
CALENDAR_WINDOW_AFTER = timedelta(hours=36)

CATEGORY_PRIORITY: tuple[Category, ...] = (
    "hack_exploit",
    "exchange_incident",
    "monetary_policy",
    "macro_release",
    "regulation_legal",
    "institutional_etf",
    "geopolitical",
    "bitcoin_network",
    "protocol_development",
    "cross_market",
    "crypto_ecosystem",
    "other",
)


@dataclass(frozen=True)
class Rule:
    category: Category
    event_type: str
    pattern: re.Pattern[str]
    weight: float
    requires_entity_type: str | None = None


def _rx(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.I)


RULES: tuple[Rule, ...] = (
    Rule(
        "hack_exploit",
        "security_incident",
        _rx(
            r"\b(hack(s|ed|er|ers)?|exploit(s|ed)?|drain(s|ed)?|stolen|theft|heist|phishing|rug ?pull|data breach)\b"
        ),
        2.5,
    ),
    Rule(
        "hack_exploit",
        "security_advisory",
        _rx(
            r"\b(cve-\d{4}-\d+|vulnerabilit(y|ies)|security (flaw|warning|advisory)|flaw|bug bounty)\b"
        ),
        1.5,
    ),
    Rule(
        "exchange_incident",
        "exchange_outage",
        _rx(
            r"\b(outage|downtime|halt(s|ed)?|suspend(s|ed)? (withdrawals|deposits|trading)|paus(e|es|ed) (withdrawals|deposits|trading))\b"
        ),
        2.0,
        "exchange",
    ),
    Rule(
        "exchange_incident",
        "exchange_insolvency",
        _rx(r"\b(insolven(t|cy)|bankrupt(cy)?|chapter 11|liquidat(ion|ed) of the exchange)\b"),
        2.5,
        "exchange",
    ),
    Rule(
        "monetary_policy",
        "rate_decision",
        _rx(
            r"\b(fomc statement|rate decision|(raises?|cuts?|hikes?|holds?|lowers?|keeps?|leaves?) (interest )?rates?|basis points?|federal funds rate|policy rate|deposit facility rate|monetary policy decisions?|decisions taken by the governing council)\b"
        ),
        3.0,
    ),
    Rule(
        "monetary_policy",
        "fomc_minutes",
        _rx(r"\b(minutes of the (federal open market committee|fomc)|fomc minutes)\b"),
        3.0,
    ),
    Rule(
        "monetary_policy", "economic_projections", _rx(r"\b(economic projections|dot plot)\b"), 2.0
    ),
    Rule(
        "monetary_policy",
        "central_bank_communication",
        _rx(
            r"\b(fomc|federal open market committee|federal reserve|fed|central banks?|ecb|governing council|bank of england|bank of japan|boj|monetary policy|quantitative (easing|tightening)|hawkish|dovish)\b"
        ),
        1.0,
    ),
    Rule(
        "macro_release",
        "economic_release",
        _rx(
            r"\b(cpi|consumer price index|inflation (data|rate|report|figures?|holds|rises|falls|eases|cools|accelerates)|ppi|producer prices?|gdp|gross domestic product|nonfarm payrolls?|payrolls|jobs report|unemployment (rate|claims)|jobless claims|pce|personal income|personal consumption|retail sales|trade (balance|deficit)|international transactions|ism (manufacturing|services)|pmi|consumer (spending|confidence|sentiment)|economy (grows|grew|shrinks|shrank|stalls|stalled|contracts|contracted|expands|expanded)|economic growth|recession)\b"
        ),
        2.5,
    ),
    Rule(
        "regulation_legal",
        "enforcement_action",
        _rx(
            r"\b(charges?|charged (with|in|over)|sues|sued|lawsuit|settle(s|d|ment)|penalt(y|ies)|indict(ed|ment)|fraud|enforcement action|cease[- ]and[- ]desist|sanctioned)\b"
        ),
        2.0,
    ),
    Rule(
        "regulation_legal",
        "court_ruling",
        _rx(r"\b(judge|court|ruling|verdict|appeals? court)\b"),
        1.5,
    ),
    Rule(
        "regulation_legal",
        "rulemaking",
        _rx(
            r"\b(propos(es|ed)|final rules?|rulemaking|regulat(ion|ions|ory|or|ors)|guidance|exemptive relief|no-action|comment period|genius act|clarity act|mica)\b"
        ),
        1.5,
    ),
    Rule(
        "regulation_legal",
        "legislation",
        _rx(
            r"\b(bill|legislation|congress|senate|house financial services|lawmakers?|parliament)\b"
        ),
        1.5,
    ),
    Rule(
        "regulation_legal", "regulator_action", _rx(r"\b(sec|cftc|fdic|occ|finra|esma|fca)\b"), 1.0
    ),
    Rule(
        "institutional_etf",
        "etf",
        _rx(r"\b(etfs?|etps?|exchange[- ]traded (funds?|products?))\b"),
        2.0,
    ),
    Rule("institutional_etf", "fund_flows", _rx(r"\b(inflows?|outflows?)\b"), 1.0),
    Rule(
        "institutional_etf",
        "institutional_adoption",
        _rx(
            r"\b(treasury (company|firm)|corporate treasury|blackrock|fidelity|grayscale|bitwise|vaneck|microstrategy|saylor|institutional investors?)\b"
        ),
        1.5,
    ),
    Rule(
        "geopolitical",
        "geopolitical",
        _rx(
            r"\b(war|military|invasion|missiles?|sanctions|tariffs?|trade war|elections?|geopolitic\w*|ceasefire|nato|embargo)\b"
        ),
        2.0,
    ),
    Rule(
        "bitcoin_network",
        "software_release",
        _rx(
            r"\b(bitcoin core (version )?\d+(\.\d+)*|release candidate|bitcoin core \d+(\.\d+)* released)\b"
        ),
        3.0,
    ),
    Rule(
        "bitcoin_network",
        "mining",
        _rx(r"\b(hash ?rate|mining difficulty|difficulty adjustment|miners?|mining|halving)\b"),
        2.0,
    ),
    Rule(
        "bitcoin_network",
        "network_development",
        _rx(r"\b(mempool|lightning network|taproot|utxos?|soft ?fork|bip[- ]?\d+|optech)\b"),
        1.5,
    ),
    Rule(
        "protocol_development",
        "protocol_upgrade",
        _rx(
            r"\b(upgrades?|hard ?fork|mainnet|testnet|consensus|validators?|post-quantum|quantum[- ](safe|resistant|security|threat|upgrades?))\b"
        ),
        1.5,
    ),
    Rule(
        "cross_market",
        "cross_asset",
        _rx(
            r"\b(stocks?|equities|s&p 500|nasdaq|dow jones|treasury yields?|bond yields?|dollar|dxy|gold|oil prices?|risk[- ](off|on)|stock futures|wall street)\b"
        ),
        1.5,
    ),
    Rule("crypto_ecosystem", "tokenization", _rx(r"\b(tokeni[sz](ation|ed|e))\b"), 1.5),
    Rule(
        "crypto_ecosystem",
        "crypto_market",
        _rx(
            r"\b(crypto(currency|currencies)?|altcoins?|stablecoins?|defi|nfts?|web3|blockchains?|on-?chain|whales?|liquidations?|open interest|funding rates?)\b"
        ),
        1.0,
    ),
)

ASSET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("BTC", _rx(r"\b(bitcoin|btc)\b")),
    ("ETH", _rx(r"\b(ethereum|ether|eth)\b")),
    ("SOL", _rx(r"\bsolana\b")),
    ("XRP", _rx(r"\bxrp\b")),
    ("BNB", _rx(r"\bbnb\b")),
    ("DOGE", _rx(r"\b(dogecoin|doge)\b")),
    ("XMR", _rx(r"\b(monero|xmr)\b")),
    ("USDT", _rx(r"\b(tether|usdt)\b")),
    ("USDC", _rx(r"\busdc\b")),
)


@dataclass(frozen=True)
class EntityDef:
    name: str
    type: str  # NewsEvent entity type enum
    pattern: re.Pattern[str]
    geo: str | None = None


ENTITIES: tuple[EntityDef, ...] = (
    EntityDef("Federal Reserve", "government", _rx(r"\b(federal reserve|the fed|fed)\b"), "US"),
    EntityDef(
        "Federal Open Market Committee",
        "government",
        _rx(r"\b(fomc|federal open market committee)\b"),
        "US",
    ),
    EntityDef(
        "U.S. Securities and Exchange Commission",
        "government",
        re.compile(r"\bSEC\b|[Ss]ecurities and [Ee]xchange [Cc]ommission"),
        "US",
    ),
    EntityDef(
        "U.S. Commodity Futures Trading Commission",
        "government",
        _rx(r"\b(cftc|commodity futures trading commission)\b"),
        "US",
    ),
    EntityDef(
        "U.S. Treasury",
        "government",
        _rx(
            r"\b(u\.s\. treasury|us treasury|treasury department|department of the treasury|ofac)\b"
        ),
        "US",
    ),
    EntityDef(
        "U.S. Bureau of Economic Analysis",
        "government",
        _rx(r"\b(bea|bureau of economic analysis)\b"),
        "US",
    ),
    EntityDef(
        "U.S. Bureau of Labor Statistics",
        "government",
        _rx(r"\b(bls|bureau of labor statistics)\b"),
        "US",
    ),
    EntityDef("FDIC", "government", _rx(r"\b(fdic|federal deposit insurance)\b"), "US"),
    EntityDef(
        "U.S. Congress", "government", _rx(r"\b(congress|senate|house financial services)\b"), "US"
    ),
    EntityDef("White House", "government", _rx(r"\bwhite house\b"), "US"),
    EntityDef("European Central Bank", "government", _rx(r"\b(ecb|european central bank)\b"), "EU"),
    EntityDef(
        "European Union",
        "government",
        _rx(r"\b(european union|european commission|eu council|european parliament)\b"),
        "EU",
    ),
    EntityDef("Bank of England", "government", _rx(r"\b(bank of england)\b"), "GB"),
    EntityDef("Bank of Japan", "government", _rx(r"\b(bank of japan|boj)\b"), "JP"),
    EntityDef(
        "International Monetary Fund", "government", _rx(r"\b(imf|international monetary fund)\b")
    ),
    EntityDef("Jerome Powell", "person", _rx(r"\bpowell\b"), "US"),
    EntityDef("Kevin Warsh", "person", _rx(r"\bwarsh\b"), "US"),
    EntityDef("Michelle Bowman", "person", _rx(r"\bbowman\b"), "US"),
    EntityDef("Christine Lagarde", "person", _rx(r"\blagarde\b"), "EU"),
    EntityDef("Paul Atkins", "person", _rx(r"\batkins\b"), "US"),
    EntityDef("Maxine Waters", "person", _rx(r"\bmaxine waters\b"), "US"),
    EntityDef("Cynthia Lummis", "person", _rx(r"\blummis\b"), "US"),
    EntityDef("Donald Trump", "person", _rx(r"\btrump\b"), "US"),
    EntityDef("Michael Saylor", "person", _rx(r"\bsaylor\b")),
    EntityDef("Vitalik Buterin", "person", _rx(r"\b(buterin|vitalik)\b")),
    EntityDef("Binance", "exchange", _rx(r"\bbinance\b")),
    EntityDef("Coinbase", "exchange", _rx(r"\bcoinbase\b")),
    EntityDef("Kraken", "exchange", _rx(r"\bkraken\b")),
    EntityDef("OKX", "exchange", _rx(r"\bokx\b")),
    EntityDef("Bybit", "exchange", _rx(r"\bbybit\b")),
    EntityDef("Bitfinex", "exchange", _rx(r"\bbitfinex\b")),
    EntityDef("Gemini", "exchange", _rx(r"\bgemini exchange\b")),
    EntityDef("Upbit", "exchange", _rx(r"\bupbit\b"), "KR"),
    EntityDef("Bithumb", "exchange", _rx(r"\bbithumb\b"), "KR"),
    EntityDef("Crypto.com", "exchange", _rx(r"\bcrypto\.com\b")),
    EntityDef("Nasdaq", "exchange", _rx(r"\bnasdaq\b"), "US"),
    EntityDef("NYSE", "exchange", _rx(r"\b(nyse|new york stock exchange)\b"), "US"),
    EntityDef("BlackRock", "organization", _rx(r"\bblackrock\b")),
    EntityDef("Fidelity", "organization", _rx(r"\bfidelity\b")),
    EntityDef("Grayscale", "organization", _rx(r"\bgrayscale\b")),
    EntityDef("Bitwise", "organization", _rx(r"\bbitwise\b")),
    EntityDef("VanEck", "organization", _rx(r"\bvaneck\b")),
    EntityDef("Strategy (MicroStrategy)", "organization", _rx(r"\b(microstrategy|mstr)\b")),
    EntityDef("Tether", "organization", _rx(r"\btether\b")),
    EntityDef("Circle", "organization", _rx(r"\bcircle\b")),
    EntityDef(
        "Ledger",
        "organization",
        _rx(
            r"\bledger (users|devices?|wallets?|live|nano|stax)\b|\bledger\b(?= (says|warns|urges))"
        ),
    ),
    EntityDef("BitGo", "organization", _rx(r"\bbitgo\b")),
    EntityDef("Bitcoin Core", "protocol", _rx(r"\bbitcoin core\b")),
    EntityDef("Lightning Network", "protocol", _rx(r"\blightning( network)?\b")),
    EntityDef("Taproot", "protocol", _rx(r"\btaproot\b")),
    EntityDef("Ethereum", "protocol", _rx(r"\bethereum\b")),
    EntityDef("Solana", "protocol", _rx(r"\bsolana\b")),
    EntityDef("Tezos", "protocol", _rx(r"\btezos\b")),
    EntityDef("Aave", "protocol", _rx(r"\baave\b")),
)

GEO_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "US",
        re.compile(
            r"\bU\.S\.|\bUS\b|\bUnited States\b|\bAmerican?s?\b|\bWashington\b|\bWall Street\b"
        ),
    ),
    ("EU", re.compile(r"\bEU\b|\beuro area\b|\beurozone\b|\bEuropean\b|\bEurope\b", re.I)),
    ("GB", re.compile(r"\bUK\b|\bU\.K\.|\bUnited Kingdom\b|\bBritain\b|\bBritish\b")),
    ("JP", _rx(r"\bjapan(ese)?\b|\btokyo\b")),
    ("CN", _rx(r"\bchina\b|\bchinese\b|\bbeijing\b|\bpboc\b")),
    ("HK", _rx(r"\bhong kong\b")),
    ("KR", _rx(r"\bsouth korea(n)?\b|\bkorean?\b")),
    ("SG", _rx(r"\bsingapore\b")),
    ("RU", _rx(r"\brussia(n)?\b|\bkremlin\b")),
    ("UA", _rx(r"\bukrain(e|ian)\b")),
    ("IL", _rx(r"\bisrael(i)?\b")),
    ("IR", _rx(r"\biran(ian)?\b")),
    ("IN", _rx(r"\bindia(n)?\b")),
    ("AE", _rx(r"\buae\b|\bdubai\b|\babu dhabi\b")),
    ("CH", _rx(r"\bswitzerland\b|\bswiss\b")),
    ("CA", _rx(r"\bcanad(a|ian)\b")),
    ("AU", _rx(r"\baustralia(n)?\b")),
    ("BR", _rx(r"\bbrazil(ian)?\b")),
    ("SV", _rx(r"\bel salvador\b")),
    ("AR", _rx(r"\bargentin(a|e|ian)\b")),
    ("TR", _rx(r"\bturkey\b|\bturkish\b|\bt[uü]rkiye\b")),
)


def normalize_text(text: str | None) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    return text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')


@dataclass(frozen=True)
class Entity:
    name: str
    type: str


@dataclass(frozen=True)
class Classification:
    category: Category
    event_type: str
    assets: tuple[str, ...]
    entities: tuple[Entity, ...]
    geography: tuple[str, ...]
    rule_hits: tuple[str, ...]
    scores: tuple[tuple[str, float], ...]
    version: str = CLASSIFIER_VERSION


def extract_entities(text: str) -> tuple[Entity, ...]:
    return tuple(Entity(e.name, e.type) for e in ENTITIES if e.pattern.search(text))


def classify(
    headlines: Sequence[str],
    summary: str | None = None,
    category_hint: Category | None = None,
    geography_hint: Sequence[str] = (),
) -> Classification:
    """Classify an article (one headline) or an event (all member headlines + lead summary)."""
    head = "\n".join(normalize_text(h) for h in headlines)
    body = normalize_text(summary)
    full = f"{head}\n{body}"
    entity_defs = [e for e in ENTITIES if e.pattern.search(full)]
    entity_types = {e.type for e in entity_defs}
    scores: dict[str, float] = {}
    best_rule: dict[str, tuple[float, str]] = {}
    hits: list[str] = []
    for rule in RULES:
        if rule.requires_entity_type and rule.requires_entity_type not in entity_types:
            continue
        s = 0.0
        if rule.pattern.search(head):
            s += 2 * rule.weight
        if body and rule.pattern.search(body):
            s += rule.weight
        if s <= 0:
            continue
        hits.append(f"{rule.category}:{rule.event_type}")
        scores[rule.category] = scores.get(rule.category, 0.0) + s
        prev = best_rule.get(rule.category)
        if prev is None or s > prev[0]:
            best_rule[rule.category] = (s, rule.event_type)
    if category_hint is not None:
        scores[category_hint] = scores.get(category_hint, 0.0) + HINT_WEIGHT
    if scores:
        category: Category = max(
            CATEGORY_PRIORITY, key=lambda c: (scores.get(c, 0.0), -CATEGORY_PRIORITY.index(c))
        )
        if scores.get(category, 0.0) <= 0:
            category = "other"
    else:
        category = "other"
    event_type = (
        best_rule[category][1]
        if category in best_rule
        else ("official_announcement" if category_hint == category else "general_news")
    )
    assets = tuple(sym for sym, pat in ASSET_PATTERNS if pat.search(full))
    geo = set(geography_hint)
    geo.update(e.geo for e in entity_defs if e.geo)
    geo.update(code for code, pat in GEO_PATTERNS if pat.search(full))
    return Classification(
        category=category,
        event_type=event_type,
        assets=assets,
        entities=tuple(Entity(e.name, e.type) for e in entity_defs),
        geography=tuple(sorted(geo)),
        rule_hits=tuple(hits),
        scores=tuple(sorted(scores.items())),
    )


@dataclass(frozen=True)
class CalendarRef:
    """The parts of an EconomicCalendarEvent version needed for matching."""

    event_id: str
    series_key: str
    name: str
    anchor_time: datetime  # release_time if known, else scheduled_time
    known_at: datetime
    match_terms: tuple[str, ...]
    anchor_is_release: bool = False
    release_url: str | None = None  # canonical URL of the official release, if known


def match_calendar(
    text: str,
    available_at: datetime,
    discovered_at: datetime,
    calendar: Sequence[CalendarRef],
) -> CalendarRef | None:
    """Closest known calendar entry whose window contains ``available_at`` and whose terms match."""
    norm = normalize_text(text).lower()
    latest: dict[str, CalendarRef] = {}
    for cal in calendar:
        if cal.known_at > discovered_at:
            continue  # the system did not know this schedule (version) yet - point-in-time
        prev = latest.get(cal.series_key)
        if prev is None or (cal.known_at, cal.event_id) > (prev.known_at, prev.event_id):
            latest[cal.series_key] = cal
    best: tuple[timedelta, CalendarRef] | None = None
    for cal in latest.values():
        if not (
            cal.anchor_time - CALENDAR_WINDOW_BEFORE
            <= available_at
            <= cal.anchor_time + CALENDAR_WINDOW_AFTER
        ):
            continue
        if not any(re.search(rf"\b{re.escape(t)}\b", norm) for t in cal.match_terms):
            continue
        dist = abs(available_at - cal.anchor_time)
        if best is None or dist < best[0] or (dist == best[0] and cal.event_id < best[1].event_id):
            best = (dist, cal)
    return None if best is None else best[1]
