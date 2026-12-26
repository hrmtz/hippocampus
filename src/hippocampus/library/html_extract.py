"""L1 extractor for HTML articles — stdlib ``html.parser`` only.

claude.com/blog is a server-rendered Webflow site. The article body sits in a
``w-richtext`` container (Webflow's rich-text marker) nested inside ``<main>``,
and a ``BlogPosting`` ``application/ld+json`` block carries the headline,
description and dates.

API:
    extract_article(raw, url) -> HtmlArticle

CONTAINER SELECTION DEGRADES IN LAYERS
    1. largest ``w-richtext`` element   -> method ``html_richtext``
    2. ``<main>``                        -> method ``html_main``,  flag html_no_richtext
    3. whole document                    -> method ``html_body``,  flag html_no_main

Layer 1 matters for retrieval quality, not just tidiness: ``<main>`` on this
site also contains the newsletter CTA, pricing buttons and a related-posts rail
that are byte-identical across posts. Ingesting those would seed a
near-duplicate chunk into every article and let boilerplate outrank prose. The
layered fallback is what keeps a site redesign from breaking ingest outright —
it degrades to the previous behavior and says so in a flag.

WHY NOT BeautifulSoup
``bs4`` may be present in a developer environment but is not a declared
dependency in pyproject.toml. The offline suite must run on a bare interpreter,
so the parser is stdlib-only.

TRUST
Everything returned here is publisher-controlled text, including the title and
dates. The caller must run it through ``sanitize`` before it reaches a database
column or an LLM — see ``blog_ingest``.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

log = logging.getLogger(__name__)

# Tags whose *content* is never article prose.
_SKIP_CONTENT = {
    "script", "style", "noscript", "svg", "template", "iframe",
    "form", "button", "select", "option", "nav", "head", "footer",
}

# Tags that end a text block — a newline goes in so paragraphs survive
# chunking instead of running together into one wall of text.
_BLOCK_TAGS = {
    "p", "div", "section", "article", "main", "header",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "li", "ul", "ol", "tr", "td", "th", "table",
    "blockquote", "pre", "figcaption", "dd", "dt", "dl", "br", "hr",
}

# Elements that never have an end tag; they must not be pushed on the tag
# stack or every later close would unwind to the wrong element.
_VOID = {"br", "hr", "img", "meta", "link", "input", "source", "area",
         "base", "col", "embed", "param", "track", "wbr"}

_RICHTEXT_MARKER = "w-richtext"

# A rich-text container shorter than this is a pull-quote, byline or CTA
# blurb, not the article body — fall through to <main> rather than ingesting
# a caption as the whole post.
_MIN_RICHTEXT_CHARS = 400

_MAX_LDJSON_BYTES = 256 * 1024

# ld+json dates on this site are human-formatted ("Aug 12, 2025"), not ISO.
_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y-%m-%dT%H:%M:%S",
    "%b %d, %Y",
    "%B %d, %Y",
    "%d %b %Y",
    "%d %B %Y",
)

_SITE_TITLE_SUFFIX = re.compile(r"\s*\|\s*Claude by Anthropic\s*$")


@dataclass
class HtmlArticle:
    title: str = ""
    description: str = ""
    published: str | None = None      # ISO date (YYYY-MM-DD) or None
    modified: str | None = None
    text: str = ""
    method: str = ""                  # html_richtext | html_main | html_body
    flags: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return bool(self.text) and self.error is None


def _normalize_date(raw: str) -> str | None:
    """Best-effort publisher date -> ISO ``YYYY-MM-DD``.

    Returns None rather than guessing when nothing parses: a wrong date in a
    ``published`` column is worse than an absent one, because both retrieval
    ordering and "what shipped when" questions trust it.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    candidate = raw.replace("Z", "").split("+")[0].strip()
    for fmt in _DATE_FORMATS:
        try:
            return dt.datetime.strptime(candidate, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _collapse(raw: str) -> str:
    """Whitespace-normalize while preserving paragraph boundaries."""
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in raw.split("\n")]
    out: list[str] = []
    for ln in lines:
        if ln:
            out.append(ln)
        elif out and out[-1] != "":
            out.append("")
    return "\n".join(out).strip()


class _ArticleParser(HTMLParser):
    """Collect text nodes plus the index spans of candidate body containers.

    Text goes into one flat ``parts`` list; containers record ``(start, end)``
    offsets into it. Selecting a container is then a slice, which keeps the
    "which container won" decision out of the parsing pass.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.ldjson: list[str] = []
        self.title = ""
        self.og_title = ""
        self.og_description = ""
        self.richtext_spans: list[tuple[int, int]] = []
        self.main_spans: list[tuple[int, int]] = []
        self._ldjson_len = 0
        # stack entries: (tag, skip, kind_or_None, start_index)
        self._stack: list[tuple[str, bool, str | None, int]] = []
        self._skip_depth = 0
        self._in_title = False
        self._in_ldjson = False

    def _kind(self, tag: str, attrd: dict) -> str | None:
        if tag == "main":
            return "main"
        if _RICHTEXT_MARKER in attrd.get("class", "").split():
            return "richtext"
        return None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrd = {k.lower(): (v or "") for k, v in attrs}

        if tag == "meta":
            prop = attrd.get("property", "") or attrd.get("name", "")
            content = attrd.get("content", "")
            if prop == "og:title" and not self.og_title:
                self.og_title = content
            elif prop == "og:description" and not self.og_description:
                self.og_description = content
            return

        if tag in _VOID:
            if tag in _BLOCK_TAGS and not self._skip_depth:
                self.parts.append("\n")
            return

        if tag == "title":
            self._in_title = True

        if tag == "script" and \
                attrd.get("type", "").strip().lower() == "application/ld+json":
            self._in_ldjson = True

        skip = tag in _SKIP_CONTENT
        kind = None if skip else self._kind(tag, attrd)
        if skip:
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

        self._stack.append((tag, skip, kind, len(self.parts)))

    def handle_startendtag(self, tag, attrs):
        # <div class="w-richtext"/> style self-closing markup: handle the
        # attribute side effects without pushing an unmatched stack frame.
        self.handle_starttag(tag, attrs)
        if tag.lower() not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        if tag == "script":
            self._in_ldjson = False
        if tag in _VOID:
            return

        # Unwind to the nearest matching open tag. Unclosed inner elements are
        # discarded with it — real-world markup is not well-formed, and a
        # strict match would leave the stack permanently desynchronized.
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] != tag:
                continue
            for _ in range(len(self._stack) - idx):
                popped_tag, skip, kind, start = self._stack.pop()
                if skip:
                    self._skip_depth = max(0, self._skip_depth - 1)
                elif kind == "richtext":
                    self.richtext_spans.append((start, len(self.parts)))
                elif kind == "main":
                    self.main_spans.append((start, len(self.parts)))
                if popped_tag in _BLOCK_TAGS and not self._skip_depth:
                    self.parts.append("\n")
            return
        # No matching open tag: a stray close. Ignore it.

    def handle_data(self, data):
        if self._in_ldjson:
            # Running counter, not sum(len(x) for x in self.ldjson): the parser
            # emits one data event per text run, so re-summing the list on every
            # event is quadratic in the number of runs. A hostile page can force
            # many small runs inside one <script>, which would turn the cap meant
            # to bound memory into a CPU sink instead.
            if self._ldjson_len < _MAX_LDJSON_BYTES:
                self.ldjson.append(data)
                self._ldjson_len += len(data)
            return
        if self._in_title:
            self.title += data
            return
        if not self._skip_depth and data.strip():
            self.parts.append(data)

    def close(self):
        super().close()
        # Flush containers left open by truncated or malformed markup so a
        # missing </main> still yields its span instead of nothing.
        while self._stack:
            _tag, skip, kind, start = self._stack.pop()
            if skip:
                self._skip_depth = max(0, self._skip_depth - 1)
            elif kind == "richtext":
                self.richtext_spans.append((start, len(self.parts)))
            elif kind == "main":
                self.main_spans.append((start, len(self.parts)))

    # -- selection -------------------------------------------------------
    def _span_text(self, span: tuple[int, int]) -> str:
        return _collapse("".join(self.parts[span[0]:span[1]]))

    def best_body(self) -> tuple[str, str, list[str]]:
        """Return (text, method, flags) for the best available container."""
        flags: list[str] = []

        best_rich = ""
        for span in self.richtext_spans:
            text = self._span_text(span)
            if len(text) > len(best_rich):
                best_rich = text
        if len(best_rich) >= _MIN_RICHTEXT_CHARS:
            return best_rich, "html_richtext", flags

        flags.append("html_no_richtext")
        best_main = ""
        for span in self.main_spans:
            text = self._span_text(span)
            if len(text) > len(best_main):
                best_main = text
        if best_main:
            return best_main, "html_main", flags

        flags.append("html_no_main")
        return _collapse("".join(self.parts)), "html_body", flags


def _read_ldjson(blocks: list[str]) -> dict:
    """Return the first BlogPosting/Article node found, else ``{}``.

    Publisher-controlled JSON: parsed defensively (bounded, type-checked) and
    only known string fields are read out. A ``@graph`` wrapper is walked one
    level because schema.org emitters commonly use it.
    """
    for raw in blocks:
        raw = raw.strip()
        if not raw or len(raw) > _MAX_LDJSON_BYTES:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        candidates: list = []
        if isinstance(data, dict):
            candidates = [data]
            graph = data.get("@graph")
            if isinstance(graph, list):
                candidates += graph
        elif isinstance(data, list):
            candidates = data
        for node in candidates:
            if not isinstance(node, dict):
                continue
            node_type = node.get("@type")
            types = node_type if isinstance(node_type, list) else [node_type]
            if any(isinstance(t, str)
                   and t in ("BlogPosting", "Article", "NewsArticle")
                   for t in types):
                return node
    return {}


def _str_field(node: dict, key: str) -> str:
    value = node.get(key)
    return value.strip() if isinstance(value, str) else ""


def extract_article(raw: "bytes | str", url: str = "") -> HtmlArticle:
    """Parse one HTML page into title/description/date/body text."""
    if isinstance(raw, bytes):
        # Publisher pages are UTF-8; replace (not fail) on stray bytes so one
        # bad character cannot drop an otherwise fine article.
        html_text = raw.decode("utf-8", errors="replace")
    else:
        html_text = raw

    parser = _ArticleParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception as e:  # noqa: BLE001 — malformed markup must not kill a sweep
        return HtmlArticle(flags=["html_parse_error"],
                           error=f"{type(e).__name__}: {e}")

    body, method, flags = parser.best_body()

    ld = _read_ldjson(parser.ldjson)
    title = (_str_field(ld, "headline") or parser.og_title
             or parser.title.strip())
    # og:title and <title> carry a " | Claude by Anthropic" site suffix; the
    # ld+json headline does not. Strip it when we fell back to either.
    title = _SITE_TITLE_SUFFIX.sub("", title).strip()

    description = _str_field(ld, "description") or parser.og_description
    published = _normalize_date(_str_field(ld, "datePublished"))
    modified = _normalize_date(_str_field(ld, "dateModified"))

    if not ld:
        flags.append("html_no_ldjson")
    if published is None:
        flags.append("html_no_published_date")
    if body and len(body) < 200:
        flags.append("html_short_text")

    if not body:
        return HtmlArticle(title=title, description=description,
                           published=published, modified=modified,
                           method=method, flags=flags + ["html_empty"],
                           error=f"no extractable text: {url}")

    return HtmlArticle(
        title=title,
        description=description,
        published=published,
        modified=modified,
        text=body,
        method=method,
        flags=flags,
    )


__all__ = ["extract_article", "HtmlArticle"]
