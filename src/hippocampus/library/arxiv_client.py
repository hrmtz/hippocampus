"""arXiv API metadata + e-print source fetch (stdlib only).

- fetch_meta(arxiv_id)   -> ArxivMeta   (title, authors, categories, version, ...)
- fetch_source(arxiv_id, dest_dir) -> SourceBundle (main .tex path OR pdf bytes)

Endpoints (https mandatory — http 301s):
  meta:   https://export.arxiv.org/api/query?id_list=<id>
  source: https://arxiv.org/e-print/<id>   (gzip tar of LaTeX, or gzip .tex, or PDF)
"""
from __future__ import annotations

import gzip
import io
import json
import logging
import math
import os
import pwd
import re
import stat
import tarfile
import time
import urllib.parse
import urllib.request
import fcntl
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

try:  # prefer hardened parser when available
    from defusedxml.ElementTree import fromstring as _xml_fromstring
    _DEFUSED = True
except ImportError:  # stdlib fallback + explicit DTD/entity rejection (below)
    from xml.etree.ElementTree import fromstring as _xml_fromstring
    _DEFUSED = False

log = logging.getLogger(__name__)

# XXE / billion-laughs defense-in-depth: arXiv's Atom feed never contains a
# DOCTYPE or entity declaration. When defusedxml is unavailable, refuse any
# payload that does before handing it to the stdlib (expat) parser.
_DTD_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _parse_xml(raw: bytes):
    if not _DEFUSED and _DTD_RE.search(raw):
        raise ValueError("refusing XML with DOCTYPE/ENTITY declaration (XXE guard)")
    return _xml_fromstring(raw)

_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV = "{http://arxiv.org/schemas/atom}"

API_URL = "https://export.arxiv.org/api/query"
EPRINT_URL = "https://arxiv.org/e-print/"
UA = "hippocampus-arxiv-layer/1.0"
_ALLOWED_ARXIV_HOSTS = {"arxiv.org", "export.arxiv.org"}

# arXiv asks for <= 1 request / 3s. Be polite.
_POLITE_DELAY = 3.0
_MAX_FUTURE_RATE_SECONDS = 3600.0
_shared_gate = None


class RateGateError(RuntimeError):
    """The host-wide arXiv request-start gate could not be used safely."""


def _validate_arxiv_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in _ALLOWED_ARXIV_HOSTS
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("refusing non-arXiv HTTPS URL")


class _ArxivRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, rate_gate: "SharedRateGate | None" = None):
        super().__init__()
        self.rate_gate = rate_gate

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_arxiv_url(newurl)
        if self.rate_gate is not None:
            self.rate_gate.reserve()
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _urlopen(
    request: urllib.request.Request,
    timeout: float,
    rate_gate: "SharedRateGate",
):
    return urllib.request.build_opener(_ArxivRedirectHandler(rate_gate)).open(
        request, timeout=timeout
    )


def _default_rate_state_dir() -> Path:
    base = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state"
    return base / "hippocampus" / "arxiv"


def _boot_id() -> str:
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(
            encoding="ascii"
        ).strip()
    except OSError:
        return "boot-id-unavailable"
    return value if re.fullmatch(r"[0-9a-fA-F-]{16,64}", value) else "boot-id-invalid"


def _boot_clock() -> float:
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is not None:
        return time.clock_gettime(clock)
    return time.monotonic()


def _check_owned_regular(fd: int, label: str) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise RateGateError(f"{label} is not a regular file")
    if info.st_uid != os.getuid():
        raise RateGateError(f"{label} owner mismatch")


def _open_gate_file(path: Path, flags: int) -> int:
    try:
        fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise RateGateError(f"unsafe rate-gate state: {type(exc).__name__}") from exc
    try:
        _check_owned_regular(fd, "rate-gate file")
        os.fchmod(fd, 0o600)
        return fd
    except Exception:
        os.close(fd)
        raise


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise RateGateError("rate-gate state write made no progress")
        view = view[written:]


def _finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


class SharedRateGate:
    """Host-wide, crash-conservative arXiv request-start gate."""

    def __init__(
        self,
        state_dir: Path,
        *,
        delay_seconds: float = _POLITE_DELAY,
        wall_clock: Callable[[], float] = time.time,
        boot_clock: Callable[[], float] = _boot_clock,
        boot_id_reader: Callable[[], str] = _boot_id,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        self.state_dir = state_dir
        self.delay_seconds = delay_seconds
        self.wall_clock = wall_clock
        self.boot_clock = boot_clock
        self.boot_id_reader = boot_id_reader
        self.sleeper = sleeper

    def _ensure_dir(self) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.state_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise RateGateError("rate-gate state directory must be a real directory")
        if info.st_uid != os.getuid():
            raise RateGateError("rate-gate state directory owner mismatch")
        os.chmod(self.state_dir, 0o700)

    def reserve(self) -> None:
        try:
            self._reserve()
        except RateGateError:
            raise
        except OSError as exc:
            raise RateGateError(
                f"rate-gate filesystem failure: {type(exc).__name__}"
            ) from exc

    def _reserve(self) -> None:
        self._ensure_dir()
        lock_fd = _open_gate_file(
            self.state_dir / "request.lock", os.O_CREAT | os.O_RDWR
        )
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            state_path = self.state_dir / "request-state.json"
            now_wall = self.wall_clock()
            now_boot = self.boot_clock()
            current_boot_id = self.boot_id_reader()
            state = None
            state_present = False
            malformed_existing_state = False
            try:
                state_fd = _open_gate_file(state_path, os.O_RDONLY)
            except RateGateError:
                if state_path.exists() or state_path.is_symlink():
                    raise
            else:
                state_present = True
                try:
                    raw = os.read(state_fd, 1025)
                    if len(raw) > 1024:
                        raise ValueError("state too long")
                    state = json.loads(
                        raw.decode("ascii"),
                        parse_constant=lambda value: (_ for _ in ()).throw(
                            ValueError(value)
                        ),
                    )
                except (UnicodeError, ValueError, json.JSONDecodeError, TypeError):
                    state = None
                    malformed_existing_state = True
                finally:
                    os.close(state_fd)

            expected_keys = {
                "schema_version",
                "boot_id",
                "next_wall",
                "next_boot",
            }
            state_is_valid = (
                isinstance(state, dict)
                and set(state) == expected_keys
                and state.get("schema_version") == 1
                and not isinstance(state.get("schema_version"), bool)
                and isinstance(state.get("boot_id"), str)
                and _finite_number(state.get("next_wall"))
                and _finite_number(state.get("next_boot"))
            )
            waits = [0.0]
            if malformed_existing_state or (state_present and not state_is_valid):
                waits.append(self.delay_seconds)
            if state_is_valid:
                next_wall = state.get("next_wall")
                next_boot = state.get("next_boot")
                if next_wall <= now_wall + _MAX_FUTURE_RATE_SECONDS:
                    waits.append(next_wall - now_wall)
                else:
                    waits.append(self.delay_seconds)
                reliable_boot_id = bool(
                    re.fullmatch(
                        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                        current_boot_id,
                    )
                )
                if (
                    reliable_boot_id
                    and state.get("boot_id") == current_boot_id
                ):
                    if next_boot <= now_boot + _MAX_FUTURE_RATE_SECONDS:
                        waits.append(next_boot - now_boot)
                    else:
                        waits.append(self.delay_seconds)
                else:
                    waits.append(self.delay_seconds)
            wait = max(0.0, *waits)
            if wait:
                self.sleeper(wait)

            reserved = {
                "schema_version": 1,
                "boot_id": current_boot_id,
                "next_wall": self.wall_clock() + self.delay_seconds,
                "next_boot": self.boot_clock() + self.delay_seconds,
            }
            payload = (
                json.dumps(
                    reserved,
                    allow_nan=False,
                    separators=(",", ":"),
                    sort_keys=True,
                )
                + "\n"
            ).encode("ascii")
            state_fd = _open_gate_file(
                state_path, os.O_CREAT | os.O_WRONLY
            )
            try:
                os.ftruncate(state_fd, 0)
                _write_all(state_fd, payload)
                os.fsync(state_fd)
            finally:
                os.close(state_fd)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


def get_shared_rate_gate() -> SharedRateGate:
    global _shared_gate
    state_dir = _default_rate_state_dir()
    if _shared_gate is None or _shared_gate.state_dir != state_dir:
        _shared_gate = SharedRateGate(state_dir)
    return _shared_gate


# Resource bounds — arXiv e-prints are untrusted third-party payloads; cap them
# so a huge or highly-compressible upload can't exhaust memory / temp disk.
MAX_DOWNLOAD_BYTES = 80 * 1024 * 1024      # 80 MB compressed response ceiling
MAX_EXTRACT_BYTES = 300 * 1024 * 1024      # 300 MB total expanded tar ceiling
MAX_TAR_MEMBERS = 5000                     # member-count ceiling (tar bomb)


class DownloadTooLarge(Exception):
    pass


def _get(
    url: str,
    timeout: float = 60.0,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    *,
    rate_gate: SharedRateGate | None = None,
) -> bytes:
    _validate_arxiv_url(url)
    gate = rate_gate or get_shared_rate_gate()
    gate.reserve()
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with _urlopen(req, timeout=timeout, rate_gate=gate) as r:
        # bounded read: +1 so we can detect an over-limit body deterministically
        data = r.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise DownloadTooLarge(f"response exceeds {max_bytes} bytes")
    return data


def build_search_url(query: str, max_results: int) -> str:
    params = {
        "search_query": query,
        "start": "0",
        "max_results": str(max_results),
        "sortBy": "lastUpdatedDate",
        "sortOrder": "descending",
    }
    return f"{API_URL}?{urllib.parse.urlencode(params)}"


def fetch_search(
    query: str,
    max_results: int,
    *,
    timeout: float = 60.0,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    rate_gate: SharedRateGate | None = None,
) -> bytes:
    return _get(
        build_search_url(query, max_results),
        timeout=timeout,
        max_bytes=max_bytes,
        rate_gate=rate_gate,
    )


@dataclass
class ArxivMeta:
    arxiv_id: str                       # bare id, no version (e.g. 2304.03442)
    version: int | None = None          # latest version int (from id suffix vN)
    title: str = ""
    authors: list[str] = field(default_factory=list)
    summary: str = ""                   # abstract
    primary_category: str = ""
    categories: list[str] = field(default_factory=list)
    published: str = ""
    updated: str = ""

    @property
    def first_author(self) -> str:
        return self.authors[0] if self.authors else ""

    @property
    def author_display(self) -> str:
        if not self.authors:
            return ""
        if len(self.authors) == 1:
            return self.authors[0]
        return f"{self.authors[0]} et al."

    @property
    def abs_url(self) -> str:
        return f"https://arxiv.org/abs/{self.arxiv_id}"


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _parse_id_version(raw_id: str) -> tuple[str, int | None]:
    """Parse the Atom <id> into (bare_id, version).

    New-style:  'http://arxiv.org/abs/2304.03442v2'      -> ('2304.03442', 2)
    Old-style:  'http://arxiv.org/abs/hep-th/9901001v2'  -> ('hep-th/9901001', 2)

    Old-style ids carry an archive prefix WITH a slash, so we must keep the
    segment after '/abs/' (or '/e-print/') rather than the last path component,
    which would drop 'hep-th/' and produce a wrong id / 404 abs_url (Kimi K3
    cross-family review)."""
    s = raw_id.rstrip("/")
    for marker in ("/abs/", "/e-print/", "/pdf/"):
        i = s.find(marker)
        if i != -1:
            s = s[i + len(marker):]
            break
    else:
        s = s.split("/")[-1]  # not a known arXiv URL shape — last segment
    m = re.match(r"(.+?)v(\d+)$", s)
    if m:
        return m.group(1), int(m.group(2))
    return s, None


def fetch_meta(
    arxiv_id: str,
    timeout: float = 60.0,
    *,
    rate_gate: SharedRateGate | None = None,
) -> ArxivMeta:
    """Fetch metadata for a bare arXiv id via the Atom API."""
    url = f"{API_URL}?id_list={urllib.parse.quote(arxiv_id)}&max_results=1"
    raw = _get(url, timeout=timeout, rate_gate=rate_gate)
    root = _parse_xml(raw)
    entry = root.find(f"{_ATOM}entry")
    if entry is None:
        raise ValueError(f"no arXiv entry for id_list={arxiv_id}")

    raw_id = (entry.findtext(f"{_ATOM}id") or "").strip()
    bare_id, version = _parse_id_version(raw_id)

    authors = [
        _norm_ws(a.findtext(f"{_ATOM}name") or "")
        for a in entry.findall(f"{_ATOM}author")
    ]
    authors = [a for a in authors if a]

    prim = entry.find(f"{_ARXIV}primary_category")
    primary_category = prim.get("term", "") if prim is not None else ""
    categories = [c.get("term", "") for c in entry.findall(f"{_ATOM}category")]
    categories = [c for c in categories if c]

    return ArxivMeta(
        arxiv_id=bare_id,
        version=version,
        title=_norm_ws(entry.findtext(f"{_ATOM}title") or ""),
        authors=authors,
        summary=_norm_ws(entry.findtext(f"{_ATOM}summary") or ""),
        primary_category=primary_category,
        categories=categories,
        published=(entry.findtext(f"{_ATOM}published") or "").strip(),
        updated=(entry.findtext(f"{_ATOM}updated") or "").strip(),
    )


@dataclass
class SourceBundle:
    kind: str = ""                 # tex | pdf | none
    main_tex: Path | None = None   # main .tex path inside dest_dir (kind=tex)
    pdf_bytes: bytes | None = None # (kind=pdf)
    error: str | None = None


_TEX_MAIN_RE = re.compile(r"\\begin\s*\{document\}")
_TEX_CLASS_RE = re.compile(r"\\documentclass")


def _pick_main_tex(tex_files: list[Path]) -> Path | None:
    """Choose the main .tex: prefer one containing \\begin{document}; among
    those, the largest; else the one with \\documentclass; else the largest."""
    if not tex_files:
        return None
    with_doc: list[Path] = []
    with_class: list[Path] = []
    for p in tex_files:
        try:
            # \documentclass and \begin{document} live near the top; a bounded
            # prefix is enough and avoids slurping megabyte .tex files here (and
            # again in pandoc).
            with p.open(encoding="utf-8", errors="replace") as fh:
                head = fh.read(65536)
        except Exception:  # noqa: BLE001
            continue
        if _TEX_MAIN_RE.search(head):
            with_doc.append(p)
        if _TEX_CLASS_RE.search(head):
            with_class.append(p)
    pool = with_doc or with_class or tex_files
    return max(pool, key=lambda p: p.stat().st_size if p.exists() else 0)


def fetch_source(
    arxiv_id: str,
    dest_dir: "str | Path",
    timeout: float = 120.0,
    *,
    rate_gate: SharedRateGate | None = None,
) -> SourceBundle:
    """Download the e-print package and materialize it under dest_dir.

    Handles: gzip'd tar of LaTeX (common), gzip'd single .tex, and raw PDF.
    Returns a SourceBundle pointing at the main .tex (kind=tex) or PDF bytes.
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    try:
        raw = _get(
            EPRINT_URL + urllib.parse.quote(arxiv_id),
            timeout=timeout,
            rate_gate=rate_gate,
        )
    except RateGateError:
        raise
    except Exception as e:  # noqa: BLE001
        return SourceBundle(kind="none", error=f"eprint fetch fail: {type(e).__name__}: {e}")

    if raw[:5] == b"%PDF-":
        return SourceBundle(kind="pdf", pdf_bytes=raw)

    # try gzip'd tar
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
            _safe_extract(tf, dest)
        tex_files = sorted(dest.rglob("*.tex"))
        main = _pick_main_tex(tex_files)
        if main is None:
            return SourceBundle(kind="none", error="tar had no .tex file")
        return SourceBundle(kind="tex", main_tex=main)
    except DownloadTooLarge as e:
        return SourceBundle(kind="none", error=f"eprint too large: {e}")
    except tarfile.ReadError:
        pass  # not a tar — try single gzipped file below

    # try single gzipped file (.tex or .pdf) — bounded decompression
    try:
        inner = _gunzip_bounded(raw, MAX_EXTRACT_BYTES)
    except DownloadTooLarge:
        return SourceBundle(kind="none", error="single-gzip payload exceeds size ceiling")
    except Exception as e:  # noqa: BLE001
        return SourceBundle(kind="none", error=f"unrecognized eprint payload: {type(e).__name__}")
    if inner[:5] == b"%PDF-":
        return SourceBundle(kind="pdf", pdf_bytes=inner)
    main = dest / "paper.tex"
    main.write_bytes(inner)
    return SourceBundle(kind="tex", main_tex=main)


def _gunzip_bounded(raw: bytes, max_bytes: int) -> bytes:
    """gzip-decompress with a hard output ceiling (defends decompression bombs)."""
    import zlib
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)  # 16 = gzip header
    out = d.decompress(raw, max_bytes + 1)
    if len(out) > max_bytes:
        raise DownloadTooLarge(f"gunzip output exceeds {max_bytes} bytes")
    return out


def _safe_extract(tf: tarfile.TarFile, dest: Path,
                  max_total: int = MAX_EXTRACT_BYTES,
                  max_members: int = MAX_TAR_MEMBERS) -> None:
    """Extract a tar, refusing path-traversal members and bounding member count +
    total expanded size (arXiv tarballs are untrusted third-party content; guards
    both path traversal and tar/decompression bombs)."""
    dest = dest.resolve()
    total = 0
    count = 0
    for member in tf.getmembers():
        if not (member.isfile() or member.isdir()):
            continue  # skip symlinks/devices
        count += 1
        if count > max_members:
            raise DownloadTooLarge(f"tar exceeds {max_members} members")
        if member.isfile():
            total += max(member.size, 0)
            if total > max_total:
                raise DownloadTooLarge(f"tar expands beyond {max_total} bytes")
        target = (dest / member.name).resolve()
        if not str(target).startswith(str(dest) + "/") and target != dest:
            log.warning("skip path-traversal member: %s", member.name)
            continue
        tf.extract(member, dest)


__all__ = [
    "ArxivMeta",
    "SourceBundle",
    "SharedRateGate",
    "RateGateError",
    "fetch_search",
    "fetch_meta",
    "fetch_source",
]
