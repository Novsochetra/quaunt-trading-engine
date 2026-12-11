"""RSS 2.0 / RSS 1.0 (RDF) / Atom parsing with ``defusedxml`` (no DTDs, no entity expansion).

The parser never invents values: a missing or unparseable publication date stays ``None``;
items without a usable link are skipped and counted by the caller.
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as StdET  # only for serialising already-parsed elements
from dataclasses import dataclass
from typing import Any

import defusedxml.ElementTree as SafeET
from defusedxml import DefusedXmlException

from quantlab.news.models import FeedItem
from quantlab.news.timeparse import parse_feed_datetime
from quantlab.news.urls import InvalidUrlError, canonical_url, resolve_url

MAX_SUMMARY_CHARS = 2000
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)


class FeedParseError(ValueError):
    pass


@dataclass(frozen=True)
class ParsedFeed:
    feed_format: str  # rss | rdf | atom
    title: str | None
    items: list[FeedItem]
    skipped: int  # items without a usable link/title


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(el: Any, name: str) -> Any | None:
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _children(el: Any, name: str) -> list[Any]:
    return [c for c in el if _local(c.tag) == name]


def _text(el: Any | None) -> str | None:
    if el is None:
        return None
    txt = "".join(el.itertext()).strip()
    return txt or None


def strip_html(value: str | None) -> str | None:
    if not value:
        return None
    text = _WS_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", value))).strip()
    return text[:MAX_SUMMARY_CHARS] or None


def _links_in(fragments: list[str | None], base: str) -> tuple[str, ...]:
    out: list[str] = []
    for frag in fragments:
        if not frag:
            continue
        for href in _HREF_RE.findall(frag):
            try:
                url = resolve_url(html.unescape(href), base)
                canonical_url(url)
            except (InvalidUrlError, ValueError):
                continue
            if url not in out:
                out.append(url)
    return tuple(out)


def parse_feed(content: bytes, base_url: str) -> ParsedFeed:
    try:
        root = SafeET.fromstring(content)
    except (SafeET.ParseError, DefusedXmlException) as exc:
        raise FeedParseError(f"cannot parse feed {base_url}: {exc}") from exc
    kind = _local(root.tag)
    if kind == "rss":
        channel = _child(root, "channel")
        if channel is None:
            raise FeedParseError("rss without channel")
        return _parse_items(
            "rss", _text(_child(channel, "title")), _children(channel, "item"), base_url
        )
    if kind == "RDF":
        channel = _child(root, "channel")
        title = _text(_child(channel, "title")) if channel is not None else None
        return _parse_items("rdf", title, _children(root, "item"), base_url)
    if kind == "feed":
        return _parse_atom(root, base_url)
    raise FeedParseError(f"unsupported feed root element {kind!r}")


def _parse_items(fmt: str, title: str | None, elements: list[Any], base: str) -> ParsedFeed:
    items: list[FeedItem] = []
    skipped = 0
    for el in elements:
        headline = _text(_child(el, "title"))
        link = _text(_child(el, "link"))
        guid_el = _child(el, "guid")
        guid = _text(guid_el)
        if not link and guid and guid_el is not None and guid_el.get("isPermaLink") != "false":
            link = guid
        if not headline or not link:
            skipped += 1
            continue
        try:
            url = resolve_url(link, base)
            canonical_url(url)
        except InvalidUrlError:
            skipped += 1
            continue
        date_field, date_raw = None, None
        for name in ("pubDate", "date", "published", "updated"):
            raw = _text(_child(el, name))
            if raw:
                date_field = "dc:date" if name == "date" else name
                date_raw = raw
                break
        published_at, precision = parse_feed_datetime(date_raw)
        description = _text(_child(el, "description"))
        encoded = _text(_child(el, "encoded"))
        items.append(
            FeedItem(
                url=url,
                guid=guid,
                headline=_WS_RE.sub(" ", headline).strip(),
                summary=strip_html(description),
                published_at=published_at,
                published_raw=date_raw,
                published_precision=precision,
                published_field=date_field,
                categories=tuple(c for c in (_text(x) for x in _children(el, "category")) if c),
                links=_links_in([description, encoded], url),
                raw_payload=StdET.tostring(el, encoding="unicode"),
            )
        )
    return ParsedFeed(fmt, title, items, skipped)


def _atom_link(entry: Any) -> str | None:
    fallback = None
    for link in _children(entry, "link"):
        href = link.get("href")
        if not href:
            continue
        rel = link.get("rel", "alternate")
        if rel == "alternate":
            return str(href)
        fallback = fallback or str(href)
    return fallback


def _parse_atom(root: Any, base: str) -> ParsedFeed:
    items: list[FeedItem] = []
    skipped = 0
    for entry in _children(root, "entry"):
        headline = _text(_child(entry, "title"))
        link = _atom_link(entry)
        if not headline or not link:
            skipped += 1
            continue
        try:
            url = resolve_url(link, base)
            canonical_url(url)
        except InvalidUrlError:
            skipped += 1
            continue
        # 'published' is the publication time; 'updated' (modification time, never earlier than
        # publication) is used only when 'published' is absent - conservative for look-ahead.
        date_field, date_raw = None, None
        for name in ("published", "updated"):
            raw = _text(_child(entry, name))
            if raw:
                date_field, date_raw = name, raw
                break
        published_at, precision = parse_feed_datetime(date_raw)
        summary_raw = _text(_child(entry, "summary"))
        content_raw = _text(_child(entry, "content"))
        items.append(
            FeedItem(
                url=url,
                guid=_text(_child(entry, "id")),
                headline=_WS_RE.sub(" ", html.unescape(headline)).strip(),
                summary=strip_html(summary_raw or content_raw),
                published_at=published_at,
                published_raw=date_raw,
                published_precision=precision,
                published_field=date_field,
                categories=tuple(
                    str(c.get("term")) for c in _children(entry, "category") if c.get("term")
                ),
                links=_links_in([summary_raw, content_raw], url),
                raw_payload=StdET.tostring(entry, encoding="unicode"),
            )
        )
    return ParsedFeed("atom", _text(_child(root, "title")), items, skipped)
