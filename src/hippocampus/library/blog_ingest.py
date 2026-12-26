"""claude.com/blog ingest orchestration -> library.books + library.chunks.

Pipeline per article:
    sitemap URL -> bounded HTTPS fetch -> L1 HTML extract -> L2 scan
    -> status gate -> content hash -> chunk -> per-chunk scan -> embed -> upsert

Mirrors ``arxiv_ingest`` deliberately: same untrusted-source discipline, same
status/injection_risk/sanitize_flags telemetry, same single-transaction chunk
replacement. The one structural difference is change detection — arXiv exposes
a version number, this source exposes nothing, so ``library.books.content_hash``
(migration 042) is the revision key.

WHY AN ANTHROPIC-OWNED SITE IS STILL UNTRUSTED
The architecture boundary is "external retrieval is untrusted data", and it is
not conditioned on the publisher. Two reasons it especially applies here:
posts about Claude are the highest-leverage place to put text aimed at Claude,
and Anthropic's own security writing quotes attack strings verbatim — the same
property that made the arXiv layer need a sanitizer. Deciding trust by
reputation would put the one exception exactly where the exposure is worst.
"""
from __future__ import annotations

import hashlib
import json
import logging
import urllib.parse
from dataclasses import dataclass, field

from . import html_extract, sanitize, web_client
from .arxiv_ingest import chunk_text

log = logging.getLogger(__name__)

SOURCE = "claude_blog"
AUTHOR = "Anthropic"

# Same posture as the arXiv layer: automatic content rejection is OFF by
# default. hippocampus never compiles or executes stored text, so a quoted
# attack string is inert here; the retrieval frame and token escaping are the
# real defenses, and 'rejected'/'suspended' are operator-manual quarantine
# states. An operator who wants an automatic gate passes an explicit
# reject_threshold (compared against scanned.max_family_risk).
DEFAULT_REJECT_THRESHOLD: float | None = None


@dataclass
class BlogIngestResult:
    url: str
    slug: str = ""
    ok: bool = False
    status: str = ""
    title: str = ""
    published: str | None = None
    extract_method: str = ""
    injection_risk: float = 0.0
    flags: list[str] = field(default_factory=list)
    content_hash: str = ""
    n_chunks: int = 0
    action: str = ""          # inserted | updated | skipped | rejected | error
    error: str | None = None


def slug_for(url: str) -> str:
    """Last path segment of a validated blog URL."""
    if not web_client.is_english_post_url(url):
        raise ValueError(f"not a claude.com English blog post URL: {url[:120]!r}")
    return urllib.parse.urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]


def book_id_for(url: str) -> str:
    return f"{SOURCE}:{slug_for(url)}"


def content_hash(text: str) -> str:
    """sha256 of the exact text that gets chunked and stored.

    Hashing the *sanitized* document rather than the raw HTML is what makes
    this hash describe what is in the database. A sanitizer change therefore
    invalidates the hash and forces a rebuild — which is correct: the stored
    chunks really are stale in that case. Hashing raw HTML would instead make
    every ad-hoc markup tweak look like an edit while a sanitizer upgrade
    looked like no change at all — exactly backwards.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _compose(article: html_extract.HtmlArticle) -> str:
    """Title + description + body, the unit that is hashed and chunked.

    The title and description are prepended for the same reason the arXiv
    layer prepends title+abstract: an article whose body extraction degraded
    must still be findable by what it is about.
    """
    head = "\n\n".join(p for p in (article.title, article.description) if p)
    return f"{head}\n\n{article.text}".strip() if head else article.text.strip()


def _existing(cur, book_id: str) -> tuple[bool, str | None, str | None]:
    cur.execute(
        "SELECT content_hash, status FROM library.books WHERE book_id = %s",
        (book_id,),
    )
    row = cur.fetchone()
    if row is None:
        return False, None, None
    return True, row[0], row[1]


def preview_article(url: str, *, timeout: float = 30.0) -> BlogIngestResult:
    """Fetch + extract + scan one article with no database access.

    Backs ``--dry-run``: it is what lets an operator inspect extraction quality
    and sanitizer telemetry before anything is written to the database.
    """
    res = BlogIngestResult(url=url)
    try:
        res.slug = slug_for(url)
    except ValueError as e:
        res.action, res.error = "error", str(e)
        return res

    try:
        raw = web_client.fetch_page(url, timeout=timeout)
    except web_client.RateGateError:
        raise
    except Exception as e:  # noqa: BLE001
        res.action, res.error = "error", f"fetch: {type(e).__name__}: {e}"
        return res

    article = html_extract.extract_article(raw, url)
    if not article.ok:
        res.action = "error"
        res.error = article.error or "extraction produced no text"
        res.flags = list(article.flags)
        res.extract_method = article.method
        return res

    scanned = sanitize.scan(_compose(article))
    res.title = article.title
    res.published = article.published
    res.extract_method = article.method
    res.injection_risk = round(scanned.injection_risk, 2)
    res.flags = sorted(set(article.flags) | set(scanned.flags))
    res.content_hash = content_hash(scanned.cleaned_text)
    res.n_chunks = len(chunk_text(scanned.cleaned_text))
    res.ok, res.action, res.status = True, "preview", "active"
    return res


def ingest_post(
    conn,
    embed_client,
    url: str,
    *,
    refresh: bool = False,
    chunk_target: int = 1200,
    batch_size: int = 32,
    timeout: float = 30.0,
    reject_threshold: float | None = DEFAULT_REJECT_THRESHOLD,
) -> BlogIngestResult:
    """Ingest one blog post. Idempotent: an article whose sanitized body hashes
    to the stored value is skipped unless refresh=True; a changed hash rebuilds
    its chunks inside one transaction.
    """
    from psycopg2.extras import execute_values

    res = BlogIngestResult(url=url)
    try:
        res.slug = slug_for(url)
    except ValueError as e:
        res.action, res.error = "error", str(e)
        return res
    book_id = book_id_for(url)
    cur = conn.cursor()

    exists, stored_hash, stored_status = _existing(cur, book_id)

    # The upstream exposes no version or lastmod, so the page must be fetched
    # before "did it change?" can be answered at all. Unlike the arXiv layer,
    # there is no cheap metadata probe to short-circuit this.
    try:
        raw = web_client.fetch_page(url, timeout=timeout)
    except web_client.RateGateError:
        raise
    except Exception as e:  # noqa: BLE001
        res.action, res.error = "error", f"fetch: {type(e).__name__}: {e}"
        return res

    article = html_extract.extract_article(raw, url)
    if not article.ok:
        res.action = "error"
        res.error = article.error or "extraction produced no text"
        res.flags = list(article.flags)
        res.extract_method = article.method
        return res

    scanned = sanitize.scan(_compose(article))
    new_hash = content_hash(scanned.cleaned_text)

    res.title = article.title
    res.published = article.published
    res.extract_method = article.method
    res.injection_risk = round(scanned.injection_risk, 2)
    res.flags = sorted(set(article.flags) | set(scanned.flags))
    res.content_hash = new_hash

    unchanged = exists and stored_hash == new_hash
    if unchanged and not refresh:
        # Report the ACTUAL stored status — a previously rejected/suspended
        # article must not be misreported as active on an idempotent skip.
        res.action, res.ok, res.status = "skipped", True, (stored_status or "active")
        cur.execute(
            "UPDATE library.books SET fetched_at = NOW() WHERE book_id = %s",
            (book_id,),
        )
        conn.commit()
        return res

    # Sanitize the STORED title too: search_library builds its result header
    # from this column, so publisher-controlled metadata would otherwise be an
    # unconditional path around the body sanitizer.
    safe_title = (sanitize.scan(article.title).cleaned_text[:1000]
                  if article.title else res.slug)

    status = "active"
    if reject_threshold is not None and scanned.max_family_risk >= reject_threshold:
        status = "rejected"
    res.status = status

    meta_blob = {
        "url": url,
        "slug": res.slug,
        "description": article.description,
        "published": article.published,
        "modified": article.modified,
        "extract_method": article.method,
        "extract_flags": article.flags,
        "injection_risk": res.injection_risk,
        "sanitize_flags": res.flags,
        "content_hash": new_hash,
    }

    if exists:
        # Content changed (or --refresh): atomically replace the old chunks in
        # this same transaction. No persisted 'suspended' window — the rebuild
        # commits together with the new book row, so a failed refresh rolls
        # back and leaves the previous version retrievable.
        cur.execute("DELETE FROM library.chunks WHERE book_id = %s", (book_id,))

    cur.execute("""
        INSERT INTO library.books
            (book_id, source, title, author, published, source_url, meta,
             status, injection_risk, sanitize_flags, extract_method,
             content_hash, fetched_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
        ON CONFLICT (book_id) DO UPDATE SET
            title=EXCLUDED.title, author=EXCLUDED.author,
            published=EXCLUDED.published, source_url=EXCLUDED.source_url,
            meta=EXCLUDED.meta, status=EXCLUDED.status,
            injection_risk=EXCLUDED.injection_risk,
            sanitize_flags=EXCLUDED.sanitize_flags,
            extract_method=EXCLUDED.extract_method,
            content_hash=EXCLUDED.content_hash,
            fetched_at=EXCLUDED.fetched_at
    """, (
        book_id, SOURCE, safe_title, AUTHOR, article.published, url,
        json.dumps(meta_blob, ensure_ascii=False),
        status, res.injection_risk, res.flags, article.method, new_hash,
    ))

    if status == "rejected":
        # Keep the audit row, admit no embeddable chunk into retrieval.
        cur.execute("UPDATE library.books SET chunk_count=0 WHERE book_id=%s",
                    (book_id,))
        conn.commit()
        res.action, res.ok, res.n_chunks = "rejected", True, 0
        return res

    chunks = chunk_text(scanned.cleaned_text, target=chunk_target)
    if not chunks:
        cur.execute("UPDATE library.books SET chunk_count=0 WHERE book_id=%s",
                    (book_id,))
        conn.commit()
        res.action = "updated" if exists else "inserted"
        res.ok, res.n_chunks = True, 0
        return res

    # chunks are slices of already-sanitized cleaned_text, so a flag-only pass
    # suffices — no need to re-run the full normalize/decode/escape pipeline.
    chunk_flags = [sorted(set(sanitize.detect_flags(c))) for c in chunks]
    vecs = embed_client.encode_batch(chunks, batch_size=batch_size, max_length=512)
    if len(vecs) != len(chunks):
        res.action, res.error = "error", f"embed cardinality {len(chunks)}->{len(vecs)}"
        conn.rollback()
        return res

    rows = [
        (book_id, seq, text, vec, flags)
        for seq, (text, vec, flags) in enumerate(zip(chunks, vecs, chunk_flags))
    ]
    execute_values(cur, """
        INSERT INTO library.chunks (book_id, seq, content, dense, sanitize_flags)
        VALUES %s
        ON CONFLICT (book_id, seq) DO UPDATE SET
            content=EXCLUDED.content, dense=EXCLUDED.dense,
            sanitize_flags=EXCLUDED.sanitize_flags
    """, rows, template="(%s, %s, %s, %s::halfvec, %s)")
    cur.execute("UPDATE library.books SET chunk_count=%s WHERE book_id=%s",
                (len(chunks), book_id))
    conn.commit()

    res.action = "updated" if exists else "inserted"
    res.ok, res.n_chunks = True, len(chunks)
    return res


__all__ = [
    "SOURCE",
    "BlogIngestResult",
    "DEFAULT_REJECT_THRESHOLD",
    "book_id_for",
    "content_hash",
    "ingest_post",
    "preview_article",
    "slug_for",
]
