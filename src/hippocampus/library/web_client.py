"""Bounded HTTPS fetch + sitemap discovery for allowlisted web sources (stdlib only).

Used by the claude.com/blog source layer. The public surface is deliberately
narrow:

- discover_blog_urls()          -> list[str]   (from https://claude.com/sitemap.xml)
- fetch_page(url)               -> bytes       (bounded, host-confined)

SECURITY POSTURE
The fetched host is an allowlist, not a parameter a caller can widen at will:
every URL — including every redirect target — is re-validated against
``_ALLOWED_HOSTS`` before a byte is read. This is what keeps an edited sitemap
(or an open redirect on the origin) from turning this module into an SSRF
primitive against the operator's LAN. Responses are size-capped because the
body is untrusted third-party input.

The XML parser is imported from ``arxiv_client`` on purpose: that is the single
hardened XML entry point in this package (defusedxml with an explicit
DOCTYPE/ENTITY refusal fallback, gh #94). A second local parser would be a
second XXE surface to keep in sync.
"""
from __future__ import annotations

import logging
import os
import pwd
import urllib.parse
import urllib.request
from pathlib import Path

from .arxiv_client import (  # noqa: F401 — deliberate reuse, see module docstring
    RateGateError,
    SharedRateGate,
    _parse_xml,
)

log = logging.getLogger(__name__)

SITEMAP_URL = "https://claude.com/sitemap.xml"
BLOG_PREFIX = "https://claude.com/blog/"
# No contact address here, unlike the arXiv client: arXiv's terms ask for one,
# claude.com does not, and the operator's handle would otherwise ship to the
# public mirror (public_boundary "operator-handle").
UA = "hippocampus-web-layer/1.0 (personal memory ingest)"

_ALLOWED_HOSTS = {"claude.com"}

# claude.com publishes no Crawl-delay. 1 req/s is one request per page and
# keeps the ingest indistinguishable from a slow human reader.
_POLITE_DELAY = 1.0

# Untrusted payload ceilings. Measured on a production corpus, a post and the
# sitemap stay far under these ceilings. The ceilings block an unbounded read.
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_SITEMAP_BYTES = 32 * 1024 * 1024

_SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"

_shared_gate: SharedRateGate | None = None


class FetchTooLarge(Exception):
    """Response body exceeded the configured ceiling."""


def _default_rate_state_dir() -> Path:
    base = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state"
    return base / "hippocampus" / "claude_blog"


def get_shared_rate_gate() -> SharedRateGate:
    """Host-wide request-start gate for claude.com.

    Separate state from the arXiv gate: they are different origins with
    different budgets, and sharing one gate would make an arXiv sweep
    needlessly throttle a blog sweep (and vice versa).
    """
    global _shared_gate
    state_dir = _default_rate_state_dir()
    if _shared_gate is None or _shared_gate.state_dir != state_dir:
        _shared_gate = SharedRateGate(state_dir, delay_seconds=_POLITE_DELAY)
    return _shared_gate


def validate_url(url: str) -> None:
    """Refuse anything that is not a plain HTTPS URL on an allowlisted host.

    Rejecting embedded credentials matters as much as the host check: a
    ``https://claude.com@attacker.example/`` URL has hostname
    ``attacker.example`` under RFC 3986 but reads as claude.com to a human
    skimming a diff.
    """
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in _ALLOWED_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        raise ValueError(f"refusing non-allowlisted URL: {url[:120]!r}")


class _ConfinedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop and charge it to the rate gate.

    Without this, one allowlisted request could be bounced to an arbitrary
    host — the redirect is where a host allowlist normally leaks.
    """

    def __init__(self, rate_gate: SharedRateGate | None = None):
        super().__init__()
        self.rate_gate = rate_gate

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl)
        if self.rate_gate is not None:
            self.rate_gate.reserve()
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _get(
    url: str,
    *,
    timeout: float = 30.0,
    max_bytes: int = MAX_PAGE_BYTES,
    rate_gate: SharedRateGate | None = None,
) -> bytes:
    validate_url(url)
    gate = rate_gate or get_shared_rate_gate()
    gate.reserve()
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    opener = urllib.request.build_opener(_ConfinedRedirectHandler(gate))
    with opener.open(req, timeout=timeout) as r:
        # +1 byte so an over-limit body is detected deterministically rather
        # than silently truncated into a "successful" short read.
        data = r.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise FetchTooLarge(f"response exceeds {max_bytes} bytes: {url}")
    return data


def fetch_page(url: str, *, timeout: float = 30.0,
               rate_gate: SharedRateGate | None = None) -> bytes:
    """Fetch one allowlisted page as raw bytes."""
    return _get(url, timeout=timeout, max_bytes=MAX_PAGE_BYTES,
                rate_gate=rate_gate)


def is_english_post_url(url: str) -> bool:
    """True for ``https://claude.com/blog/<slug>`` and nothing else.

    Localized posts live under ``/ja/blog/`` and ``/ko/blog/``; they are
    translations of the same articles, so admitting them would put two
    chunk sets for one article into retrieval. The blog index (``/blog``)
    carries no article body. Both are excluded by requiring exactly the
    ``blog/<slug>`` path shape with no query or fragment.
    """
    try:
        validate_url(url)
    except ValueError:
        return False
    parsed = urllib.parse.urlsplit(url)
    if parsed.query or parsed.fragment:
        return False
    parts = [p for p in parsed.path.split("/") if p]
    return len(parts) == 2 and parts[0] == "blog"


def parse_sitemap(raw: bytes) -> list[str]:
    """Extract ``<loc>`` values from a urlset sitemap.

    Returns only English blog-post URLs, deduplicated, in document order.
    Malformed or non-allowlisted entries are dropped rather than raising:
    one bad row in a 3,000-row sitemap must not fail the whole sweep.
    """
    root = _parse_xml(raw)
    seen: set[str] = set()
    out: list[str] = []
    for loc in root.iter(f"{_SITEMAP_NS}loc"):
        text = (loc.text or "").strip()
        if not text or text in seen:
            continue
        if is_english_post_url(text):
            seen.add(text)
            out.append(text)
    return out


def discover_blog_urls(*, timeout: float = 30.0,
                       rate_gate: SharedRateGate | None = None) -> list[str]:
    """Fetch claude.com's sitemap and return every English blog-post URL.

    The sitemap is the only discovery path: claude.com publishes no RSS or
    Atom feed (``/blog/rss.xml`` and ``/rss.xml`` both 404).
    It also carries no ``<lastmod>``, so callers cannot diff on timestamps —
    change detection is the ingest layer's content hash.
    """
    raw = _get(SITEMAP_URL, timeout=timeout, max_bytes=MAX_SITEMAP_BYTES,
               rate_gate=rate_gate)
    urls = parse_sitemap(raw)
    log.info("[web] sitemap: %d english blog posts", len(urls))
    return urls


__all__ = [
    "SITEMAP_URL",
    "BLOG_PREFIX",
    "FetchTooLarge",
    "RateGateError",
    "discover_blog_urls",
    "fetch_page",
    "get_shared_rate_gate",
    "is_english_post_url",
    "parse_sitemap",
    "validate_url",
]
