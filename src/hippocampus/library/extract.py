"""L1 extractor for arXiv papers.

TeX source → pandoc macro-expansion → clean plain text. PDF-only → pymupdf
visibility-filtered extraction (degrades gracefully when pymupdf is absent).
Neither available → error result; the caller then falls back to abstract-only
ingest.

API:
    extract(arxiv_id, tex_path=None, tex_source=None, pdf_bytes=None) -> L1Result
      (prefer tex_path — a real file in its extracted tarball dir — so
       \\input/\\include siblings resolve; tex_source is the string fallback.)
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

PANDOC_TIMEOUT = 90   # seconds — bound pandoc; a few arXiv papers hang its LaTeX
                      # reader outright (raising to 180 rescued none in testing),
                      # so on timeout the caller degrades to abstract-only.

# \input{...} / \include{...} (+ the braceless \input form)
_INCLUDE_RE = re.compile(r"\\(?:input|include)\s*\{([^}\n]+)\}")
_INCLUDE_BARE_RE = re.compile(r"\\input\s+([^\s{}\\%]+)")
MAX_FLATTEN_DEPTH = 12
MAX_FLATTEN_BYTES = 20 * 1024 * 1024   # 20 MB flattened output ceiling


@dataclass
class L1Result:
    text: str = ""
    method: str = ""        # tex_pandoc | pdf_only | pdf_fallback
    flags: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return bool(self.text) and self.error is None


def _within_root(target: Path, root: Path) -> bool:
    """True iff `target` is `root` or lives strictly beneath it (post-resolve).
    This is the load-bearing LFI guard: it is what refuses \\input{/etc/passwd}
    and ../ escapes."""
    t, r = str(target), str(root)
    return t == r or t.startswith(r + os.sep)


def _resolve_include(current_dir: Path, root: Path, arg: str) -> Path | None:
    """Resolve a \\input/\\include argument to a real file CONFINED TO `root`.
    Returns None (→ the directive is dropped, never read) for absolute paths,
    `..` escapes, or anything resolving outside root. LaTeX tries `<arg>.tex`
    then `<arg>`; it resolves relative to the main dir, so we try both the
    including file's dir and the root."""
    arg = arg.strip().strip('"')
    if not arg:
        return None
    names = [arg] if arg.endswith(".tex") else [arg + ".tex", arg]
    root = root.resolve()
    for base in (current_dir, root):
        for n in names:
            try:
                p = (base / n).resolve()
            except Exception:  # noqa: BLE001
                continue
            if _within_root(p, root) and p.is_file():
                return p
    return None


def flatten_tex(main_tex: "str | Path", root: "str | Path",
                _depth: int = 0, _seen: set | None = None,
                _budget: list | None = None) -> str:
    """Inline \\input/\\include recursively, but ONLY for files resolving inside
    `root` (the tarball extraction dir). Out-of-root / absolute / missing targets
    are dropped (never read) — this recovers multi-file full text WITHOUT the
    arbitrary-file-read that made raw pandoc an LFI. Cycle- and depth-guarded and
    output-size capped. pandoc --sandbox still runs afterwards as a backstop for
    any include mechanism this doesn't handle."""
    root = Path(root).resolve()
    main_tex = Path(main_tex).resolve()
    if _seen is None:
        _seen = set()
    if _budget is None:
        _budget = [MAX_FLATTEN_BYTES]
    if _depth > MAX_FLATTEN_DEPTH or main_tex in _seen or not _within_root(main_tex, root):
        return ""
    _seen.add(main_tex)
    try:
        text = main_tex.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""
    _budget[0] -= len(text)
    if _budget[0] < 0:
        return text  # size ceiling hit — stop inlining, keep what we have

    def _repl(m: "re.Match") -> str:
        target = _resolve_include(main_tex.parent, root, m.group(1))
        if target is None:
            return ""  # refuse: out-of-root / missing — do NOT read
        return flatten_tex(target, root, _depth + 1, _seen, _budget)

    text = _INCLUDE_RE.sub(_repl, text)
    text = _INCLUDE_BARE_RE.sub(_repl, text)
    return text


def _pandoc_cmd(tex_path: Path) -> L1Result:
    """Run pandoc --sandbox on a single .tex file → plain text.

    SECURITY: `--sandbox` blocks ALL pandoc file reads. Without it, untrusted
    arXiv TeX `\\input{/etc/passwd}` makes pandoc read arbitrary local files into
    the paper text → embedded → retrievable via search_library (confirmed-
    reproducible local-file disclosure). It is the backstop; the dir-confined
    flatten_tex() above is what recovers legitimate multi-file content safely."""
    try:
        result = subprocess.run(
            ["pandoc", str(tex_path), "-f", "latex", "-t", "plain",
             "--wrap=none", "--strip-comments", "--sandbox"],
            capture_output=True, text=True, timeout=PANDOC_TIMEOUT,
            cwd=str(tex_path.parent),
        )
    except subprocess.TimeoutExpired:
        return L1Result(flags=["l1_pandoc_timeout"], error="pandoc timeout")
    except FileNotFoundError:
        return L1Result(flags=["l1_pandoc_missing"], error="pandoc not found in PATH")
    if result.returncode != 0:
        return L1Result(
            flags=["l1_pandoc_error"],
            error=f"pandoc exit {result.returncode}: {result.stderr[:200]}",
        )
    text = result.stdout.strip()
    if not text:
        return L1Result(flags=["l1_pandoc_empty"], error="pandoc produced empty output")
    return L1Result(text=text, method="tex_pandoc")


def _run_pandoc(tex_path: Path, root: Path | None = None) -> L1Result:
    """Flatten dir-confined includes (when a root is known) then pandoc --sandbox.
    Both layers are defense-in-depth against the LFI: flatten refuses out-of-root
    paths, --sandbox blocks any residual read."""
    if root is not None:
        try:
            flat = flatten_tex(tex_path, root)
        except Exception as e:  # noqa: BLE001
            log.warning("[L1] flatten failed (%s); falling back to single-file", e)
            flat = ""
        if flat.strip():
            with tempfile.TemporaryDirectory() as td:
                fp = Path(td) / "flattened.tex"
                fp.write_text(flat, encoding="utf-8")
                return _pandoc_cmd(fp)
    return _pandoc_cmd(tex_path)


def _tex_via_pandoc(tex_source: str) -> L1Result:
    """String-based entry (tests / single-file fallback). Writes to a temp file
    and pandocs it. Prefer `tex_path=` on `extract()` for multi-file papers."""
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "paper.tex"
        src.write_text(tex_source, encoding="utf-8")
        return _pandoc_cmd(src)


def _pdf_extract(pdf_bytes: bytes) -> L1Result:
    """pymupdf visibility-filtered extraction. Absent pymupdf → error (fail-safe)."""
    try:
        import fitz  # pymupdf
    except ImportError:
        return L1Result(flags=["l1_pdf_unavailable"],
                        error="pymupdf not installed (PDF path unavailable)")

    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as e:  # noqa: BLE001
        return L1Result(flags=["l1_pdf_open_fail"],
                        error=f"pdf open fail: {type(e).__name__}")

    out: list[str] = []
    flags: list[str] = []
    total = filtered = 0
    try:
        for page in doc:
            for b in page.get_text("dict").get("blocks", []):
                if b.get("type") != 0:
                    continue
                for line in b.get("lines", []):
                    for span in line.get("spans", []):
                        total += 1
                        size = float(span.get("size", 0))
                        color = span.get("color", 0)
                        if size < 4.0 or color == 0xFFFFFF:
                            filtered += 1
                            continue
                        out.append(span.get("text", ""))
    finally:
        doc.close()

    if total > 0 and filtered / total > 0.3:
        flags.append("l1_pdf_hidden_text_heavy")
    text = " ".join(out).strip()
    if not text:
        return L1Result(flags=flags + ["l1_pdf_empty"], error="pdf produced empty text")
    return L1Result(text=text, method="pdf_only", flags=flags)


def extract(
    arxiv_id: str,
    tex_path: "str | Path | None" = None,
    tex_source: str | None = None,
    pdf_bytes: bytes | None = None,
    tex_root: "str | Path | None" = None,
) -> L1Result:
    """L1 entry point.

    Priority: TeX(pandoc) → (on pandoc failure) PDF fallback → PDF-only. When
    neither source is usable, returns an error result and the caller degrades to
    abstract-only ingest. pandoc failure is NOT a hard reject.

    `tex_path` (a real file inside its extracted tarball dir) is preferred;
    pass `tex_root` (the extraction dir) too so multi-file \\input/\\include are
    inlined — but ONLY for files confined to that root (LFI-safe). `tex_source`
    is the string fallback for tests.
    """
    tex_result: L1Result | None = None
    if tex_path is not None:
        tex_result = _run_pandoc(Path(tex_path),
                                 root=Path(tex_root) if tex_root is not None else None)
    elif tex_source:
        tex_result = _tex_via_pandoc(tex_source)

    if tex_result is not None:
        if tex_result.ok:
            return tex_result
        log.warning("[L1] %s: pandoc failed (%s), trying PDF fallback",
                    arxiv_id, tex_result.error)
        if pdf_bytes:
            fallback = _pdf_extract(pdf_bytes)
            fallback.method = "pdf_fallback"
            fallback.flags = tex_result.flags + fallback.flags
            return fallback
        return tex_result

    if pdf_bytes:
        return _pdf_extract(pdf_bytes)

    return L1Result(flags=["l1_no_source"],
                    error="neither tex source nor pdf_bytes provided")


__all__ = ["extract", "L1Result", "flatten_tex"]
