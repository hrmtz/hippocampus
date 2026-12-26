"""arXiv ingest orchestration → library.books + library.chunks.

Pipeline per paper:
    arXiv API meta → e-print source → L1 extract (pandoc/pdf) → L2 scan
    → status gate → chunk → per-chunk scan → embed → upsert.

Degrades to abstract-only ingest when full-text extraction is unavailable
(no TeX/PDF, or pymupdf/pandoc missing) — title+abstract still make the paper
retrievable via search_library.
"""
from __future__ import annotations

import json
import logging
import re
import tempfile
from dataclasses import dataclass, field

from . import arxiv_client, extract, sanitize

log = logging.getLogger(__name__)

# Initial content set — LLM-agent long-term-memory papers (design §7).
PAPERS: list[str] = [
    "2304.03442",  # Generative Agents
    "2310.08560",  # MemGPT
    "2404.02737",  # Survey on the Memory Mechanism of LLM-based Agents
    "2303.11366",  # Reflexion
    "2305.16291",  # Voyager
    "2308.10144",  # ExpeL
    "2504.19413",  # Mem0
    "2501.13956",  # Zep
    "2511.02979",  # Four-Quadrant Taxonomy for AI Companion Applications
    "2405.14831",  # HippoRAG
    "2309.02427",  # CoALA
    "2305.10250",  # MemoryBank
    "2306.07174",  # LongMem
]

# Automatic content rejection is OFF by default (keep-all). hippocampus never
# compiles/executes stored text, so no content pattern is "physically dangerous"
# here — a quoted \write18 is inert. Dropping papers on content only risks losing
# the injection-DEFENSE papers this layer targets; the retrieval frame + token
# escaping are the real defenses, and 'rejected'/'suspended' are operator-manual
# quarantine states. An operator who wants an automatic gate passes an explicit
# reject_threshold (compared against scanned.max_family_risk); None = keep-all.
DEFAULT_REJECT_THRESHOLD: float | None = None


def chunk_text(text: str, target: int = 1200) -> list[str]:
    """Split (English academic) prose into ~target-char chunks at paragraph
    boundaries. target is larger than the aozora default (400) because English
    packs ~1 token per ~4 chars and BGE-M3 handles 512 tokens comfortably."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    chunks, buf = [], ""
    for para in paragraphs:
        if len(buf) + len(para) + 1 > target and buf:
            chunks.append(buf)
            buf = para
        else:
            buf = (buf + "\n" + para) if buf else para
        while len(buf) > target * 2:
            chunks.append(buf[:target])
            buf = buf[target:]
    if buf:
        chunks.append(buf)
    return [c for c in chunks if len(c) >= 10]


@dataclass
class IngestResult:
    arxiv_id: str
    ok: bool = False
    status: str = ""
    version: int | None = None
    extract_method: str = ""
    injection_risk: float = 0.0
    flags: list[str] = field(default_factory=list)
    n_chunks: int = 0
    action: str = ""          # inserted | updated | skipped | rejected | error
    error: str | None = None


def _book_id(arxiv_id: str) -> str:
    return f"arxiv:{arxiv_id}"


def _existing(cur, book_id: str) -> tuple[bool, int | None, str | None]:
    cur.execute(
        "SELECT arxiv_version, status FROM library.books WHERE book_id = %s",
        (book_id,),
    )
    row = cur.fetchone()
    if row is None:
        return False, None, None
    return True, row[0], row[1]


def ingest_paper(
    conn,
    embed_client,
    arxiv_id: str,
    *,
    refresh: bool = False,
    chunk_target: int = 1200,
    batch_size: int = 32,
    reject_threshold: float | None = DEFAULT_REJECT_THRESHOLD,
) -> IngestResult:
    """Ingest one arXiv paper. Idempotent: existing same-version papers are
    skipped unless refresh=True; a newer version triggers rebuild (Attack 2).

    reject_threshold: None (default) keeps every paper active (relies on token
    escaping + the retrieval frame). A float quarantines papers whose
    max_family_risk >= it as status='rejected' (operator opt-in)."""
    from psycopg2.extras import execute_values

    res = IngestResult(arxiv_id=arxiv_id)
    cur = conn.cursor()

    try:
        meta = arxiv_client.fetch_meta(arxiv_id)
    except arxiv_client.RateGateError:
        raise
    except Exception as e:  # noqa: BLE001
        res.action, res.error = "error", f"meta fetch: {type(e).__name__}: {e}"
        return res
    res.version = meta.version
    # Canonical, version-STRIPPED id from the API response — not the caller's
    # (which may carry a vN suffix); keeps one row per paper (idempotency + the
    # version-bump check both key on this).
    book_id = _book_id(meta.arxiv_id)

    exists, stored_version, stored_status = _existing(cur, book_id)
    # Rebuild on a newer version. A NULL stored version is unknown, so any paper
    # that now reports a version is treated as a bump (don't leave stale chunks).
    version_bump = exists and meta.version is not None and \
        (stored_version is None or meta.version > stored_version)
    if exists and not refresh and not version_bump:
        # Report the ACTUAL stored status — a previously rejected/suspended paper
        # must not be misreported as active on an idempotent skip.
        res.action, res.ok, res.status = "skipped", True, (stored_status or "active")
        return res

    # --- L1 extract (full text) with graceful degrade to abstract-only ---
    full_text = ""
    method = "abstract_only"
    extract_flags: list[str] = []
    with tempfile.TemporaryDirectory(prefix="arxiv_src_") as tmp:
        try:
            sb = arxiv_client.fetch_source(arxiv_id, tmp)
        except arxiv_client.RateGateError:
            raise
        except Exception as e:  # noqa: BLE001
            sb = arxiv_client.SourceBundle(kind="none", error=str(e))
        if sb.kind == "tex":
            # tex_root=tmp lets extract inline dir-confined \input/\include
            # (multi-file full text) while refusing any out-of-root path (LFI).
            r = extract.extract(arxiv_id, tex_path=sb.main_tex, tex_root=tmp)
            if r.ok:
                full_text, method, extract_flags = r.text, r.method, r.flags
        elif sb.kind == "pdf":
            r = extract.extract(arxiv_id, pdf_bytes=sb.pdf_bytes)
            if r.ok:
                full_text, method, extract_flags = r.text, r.method, r.flags

    # Always prepend title + abstract (searchable even if full text failed).
    header = f"{meta.title}\n\n{meta.summary}".strip()
    body = f"{header}\n\n{full_text}".strip() if full_text else header

    # --- L2 scan (full text, aggregate) ---
    scanned = sanitize.scan(body)
    res.injection_risk = round(scanned.injection_risk, 2)
    res.flags = sorted(set(scanned.flags))
    res.extract_method = method

    # Sanitize the STORED title/author too: search_library builds the result
    # HEADER from these columns, and author-controlled metadata would otherwise
    # be an unconditional path around the body sanitizer (raw ChatML/[INST]/bidi
    # in a title/author reaching the LLM). Store the escaped/stripped forms.
    safe_title = sanitize.scan(meta.title).cleaned_text[:1000] if meta.title else None
    safe_author = (sanitize.scan(meta.author_display).cleaned_text
                   if meta.author_display else None)

    # Automatic rejection is operator opt-in (default None = keep-all). No content
    # pattern is executed here, so we never auto-drop on content by default.
    status = "active"
    if reject_threshold is not None and scanned.max_family_risk >= reject_threshold:
        status = "rejected"
    res.status = status

    # --- upsert book row ---
    meta_blob = {
        "arxiv_id": meta.arxiv_id,
        "version": meta.version,
        "authors": meta.authors,
        "primary_category": meta.primary_category,
        "categories": meta.categories,
        "summary": meta.summary,
        "published": meta.published,
        "updated": meta.updated,
        "extract_method": method,
        "extract_flags": extract_flags,
        "injection_risk": res.injection_risk,
        "sanitize_flags": res.flags,
    }
    if version_bump or (refresh and exists):
        # Attack 2 (version bump) / --refresh: atomically replace old chunks in
        # this one transaction (no separate persisted 'suspended' window — the
        # rebuild commits together with the new book row below).
        cur.execute("DELETE FROM library.chunks WHERE book_id = %s", (book_id,))

    cur.execute("""
        INSERT INTO library.books
            (book_id, source, title, author, published, source_url, meta,
             arxiv_version, status, injection_risk, sanitize_flags, extract_method)
        VALUES (%s, 'arxiv', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (book_id) DO UPDATE SET
            title=EXCLUDED.title, author=EXCLUDED.author,
            published=EXCLUDED.published, source_url=EXCLUDED.source_url,
            meta=EXCLUDED.meta, arxiv_version=EXCLUDED.arxiv_version,
            status=EXCLUDED.status, injection_risk=EXCLUDED.injection_risk,
            sanitize_flags=EXCLUDED.sanitize_flags,
            extract_method=EXCLUDED.extract_method
    """, (
        book_id, safe_title, safe_author,
        meta.published[:10] if meta.published else None,
        meta.abs_url, json.dumps(meta_blob, ensure_ascii=False),
        meta.version, status, res.injection_risk, res.flags, method,
    ))

    if status == "rejected":
        # Store audit row (book) but no embeddable chunks reach retrieval.
        cur.execute("UPDATE library.books SET chunk_count=0 WHERE book_id=%s", (book_id,))
        conn.commit()
        res.action, res.ok, res.n_chunks = "rejected", True, 0
        return res

    # --- chunk cleaned text + per-chunk flag record + embed ---
    chunks = chunk_text(scanned.cleaned_text, target=chunk_target)
    if not chunks:
        cur.execute("UPDATE library.books SET chunk_count=0 WHERE book_id=%s", (book_id,))
        conn.commit()
        res.action = "updated" if (exists or version_bump) else "inserted"
        res.ok, res.n_chunks = True, 0
        return res

    # chunks are slices of the already-sanitized cleaned_text, so a flag-only
    # pass suffices — no need to re-run the full normalize/decode/escape pipeline.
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

    res.action = "updated" if (exists or version_bump) else "inserted"
    res.ok, res.n_chunks = True, len(chunks)
    return res


__all__ = ["PAPERS", "chunk_text", "ingest_paper", "IngestResult",
           "DEFAULT_REJECT_THRESHOLD"]
