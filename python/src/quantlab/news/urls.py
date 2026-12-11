"""URL canonicalisation (dedup identity) and domain matching.

Canonical form (``CANONICAL_URL_VERSION``):

* scheme ``http`` is upgraded to ``https`` (identity only - the original URL is always kept),
  host lower-cased, default ports and userinfo removed;
* fragment removed;
* tracking query parameters removed (``utm_*``, ``fbclid``, ``gclid``, ... see
  :data:`TRACKING_PARAMS` / :data:`TRACKING_PREFIXES`), remaining parameters sorted;
* repeated slashes in the path collapsed; empty path becomes ``/``; a trailing slash on a
  non-root path is removed.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

CANONICAL_URL_VERSION = 1

TRACKING_PREFIXES = ("utm_", "mc_", "pk_", "itm_", "_hs", "vero_", "oly_")
TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "gbraid",
        "wbraid",
        "msclkid",
        "yclid",
        "igshid",
        "twclid",
        "ref",
        "ref_src",
        "ref_url",
        "referrer",
        "cmpid",
        "cmp",
        "guccounter",
        "guce_referrer",
        "guce_referrer_sig",
        "_ga",
        "_gl",
        "at_medium",
        "at_campaign",
        "ncid",
        "sr_share",
        "spm",
    }
)


class InvalidUrlError(ValueError):
    pass


def resolve_url(url: str, base: str | None) -> str:
    url = url.strip()
    return urljoin(base, url) if base else url


def canonical_url(url: str, base: str | None = None) -> str:
    """Canonical identity of a URL (see module docstring). Raises on non-http(s) URLs."""
    parts = urlsplit(resolve_url(url, base))
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        raise InvalidUrlError(f"not an absolute http(s) URL: {url!r}")
    host = parts.hostname.lower().rstrip(".")
    try:
        port = parts.port
    except ValueError as exc:
        raise InvalidUrlError(f"invalid port in URL: {url!r}") from exc
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    path = re.sub(r"/{2,}", "/", parts.path) or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith(TRACKING_PREFIXES)
    ]
    return urlunsplit(("https", netloc, path, urlencode(sorted(query)), ""))


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().rstrip(".")


def host_matches(host: str, domains: tuple[str, ...] | frozenset[str]) -> bool:
    """True if ``host`` equals one of ``domains`` or is a subdomain of one."""
    host = host.lower()
    return any(host == d or host.endswith("." + d) for d in domains)
