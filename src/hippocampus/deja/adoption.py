"""Conservative, offline deja-code adoption measurement (§7).

The detector is deliberately high-precision and low-recall: only a newly added
reference to the advised implementation is ``adopted``.  Git and filesystem
reads live behind injectable callables so classification tests need neither a
checkout nor subprocesses.

``tree_reader(repo, path)`` returns text for one relative path, or a
``{relative_path: text}`` mapping when path is ``None``.  ``git_log(repo, path,
fire_time)`` returns a mapping with ``is_git``, ``fire_snapshot_known``,
``content_at_fire``, and ``touched_after`` fields.
"""
from __future__ import annotations

import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable, Mapping

from ._stats import wilson_ci
from .pretool_stats import (ADVISORY_BASE, DEFAULT_STATE_DIR, is_probe_record,
                            read_records)

STOP_ADVISORY_BASE = "advisor.jsonl"
TALLY_BASE = "adoption_tally.jsonl"
OUTCOMES_BASE = "adoption_outcomes.jsonl"
OUTCOMES_LOCK_BASE = "adoption_outcomes.lock"
DEFAULT_WORKSHEET = (Path(__file__).resolve().parents[3] / "docs" / "designs" /
                     "deja_demand_sample_20260719" / "worksheet.final.jsonl")
LABELS = ("adopted", "not_adopted", "cant_tell")
TALLY_MARKS = frozenset({"accepted", "ignored", "na"})
HOLD_DECIDED_N = 30

# Identity v2 is intentionally narrower than either advisory source schema.
# Every field is also present in the source snapshot written to outcome rows, so
# an existing v1 outcome can be mapped forward without rewriting append-only
# history. Adding any other advisory metadata does not change the identity.
ADVISORY_IDENTITY_VERSION = 2
ADVISORY_IDENTITY_FIELDS = (
    "surface",
    "source",
    "tool_name",
    "session_id",
    "invocation_id",
    "cwd_repo",
    "new_path",
    "new_symbol",
    "new_content_sha",
    "hit_content_sha",
    "hit_chunk_id",
    "hit_repo",
    "hit_path",
    "hit_symbol",
    "fire_time",
)

# The v1 identity hashed every source field. Freeze the union of fields
# emitted by both hook schemas at that revision so an exact v1 tally remains
# resolvable even after a source row gains unrelated metadata.
LEGACY_ADVISORY_IDENTITY_V1_FIELDS = frozenset({
    "schema_version", "source", "tool_name", "session_id", "cwd_repo",
    "invocation_id",
    "new_path", "new_symbol", "new_content_sha", "hit_content_sha",
    "n_chunks", "dropped", "hit_chunk_id", "hit_repo", "hit_path",
    "hit_symbol", "sim", "fired", "fire_ts", "fire_time", "ts",
    "timestamp", "created_at", "surface",
})

TreeReader = Callable[[str, str | None], str | Mapping[str, str] | None]
GitLog = Callable[[str, str | None, str | None], Mapping[str, object]]


def join_key(record: Mapping[str, object]) -> str:
    """Return the demand-worksheet suffix for an advisory fire record."""
    return f"{str(record.get('session_id') or '')[:8]}-{record.get('hit_chunk_id')}"


def advisory_identity(record: Mapping[str, object]) -> str:
    """Return the versioned, pinned identity for one logical advisory event."""
    fields = {
        field: (_fire_time(record) if field == "fire_time"
                else record.get(field))
        for field in ADVISORY_IDENTITY_FIELDS
    }
    source = {
        "identity_version": ADVISORY_IDENTITY_VERSION,
        "fields": fields,
    }
    encoded = json.dumps(source, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), default=str).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def legacy_advisory_identity_v1(record: Mapping[str, object]) -> str:
    """Reproduce the v1 full-record hash over its frozen source schemas."""
    source = {
        str(key): value for key, value in record.items()
        if key in LEGACY_ADVISORY_IDENTITY_V1_FIELDS
    }
    encoded = json.dumps(source, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), default=str).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def advisory_identity_aliases(record: Mapping[str, object]) -> tuple[str, ...]:
    """Return canonical v2 first, followed by the exact legacy v1 alias."""
    canonical = advisory_identity(record)
    legacy = legacy_advisory_identity_v1(record)
    return (canonical,) if legacy == canonical else (canonical, legacy)


def _repo_root(repo: str) -> Path | None:
    candidate = Path(repo).expanduser()
    if candidate.is_dir():
        return candidate.resolve()
    sibling = Path(__file__).resolve().parents[4] / repo
    return sibling.resolve() if sibling.is_dir() else None


def _default_tree_reader(repo: str, path: str | None):
    root = _repo_root(repo)
    if root is None:
        raise FileNotFoundError(repo)
    probe = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True, text=True, timeout=3, check=False,
    )
    if probe.returncode or probe.stdout.strip() != "true":
        raise FileNotFoundError(f"not a git tree: {root}")
    if path is not None:
        target = (root / path).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise FileNotFoundError(path) from exc
        try:
            return target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    tracked = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], capture_output=True,
        timeout=5, check=False,
    )
    if tracked.returncode:
        raise FileNotFoundError(f"cannot list git tree: {root}")
    result: dict[str, str] = {}
    for raw in tracked.stdout.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="replace")
        try:
            result[rel] = (root / rel).read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            continue
    return result


def _default_git_log(repo: str, path: str | None,
                     fire_time: str | None) -> Mapping[str, object]:
    root = _repo_root(repo)
    base: dict[str, object] = {
        "is_git": False, "fire_snapshot_known": False,
        "content_at_fire": None, "touched_after": None,
    }
    if root is None:
        return base
    inside = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True, text=True, timeout=3, check=False,
    )
    if inside.returncode:
        return base
    base["is_git"] = True
    git_path = path
    if path and os.path.isabs(path):
        try:
            git_path = str(Path(path).resolve().relative_to(root))
        except ValueError:
            return base
    if not fire_time:
        return base
    before = subprocess.run(
        ["git", "-C", str(root), "rev-list", "-1", f"--before={fire_time}",
         "HEAD"], capture_output=True, text=True, timeout=5, check=False,
    )
    revision = before.stdout.strip() if not before.returncode else ""
    if not revision:
        return base
    base["fire_snapshot_known"] = True
    if git_path:
        shown = subprocess.run(
            ["git", "-C", str(root), "show", f"{revision}:{git_path}"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        # A missing path at a known revision is established absence, represented
        # by an empty snapshot rather than an unknown one.
        base["content_at_fire"] = shown.stdout if not shown.returncode else ""
        touched = subprocess.run(
            ["git", "-C", str(root), "log", "--format=%H",
             f"{revision}..HEAD", "--", git_path], capture_output=True, text=True,
            timeout=5, check=False,
        )
        if not touched.returncode:
            base["touched_after"] = bool(touched.stdout.strip())
    return base


def _files(tree: str | Mapping[str, str] | None,
           path: str | None) -> dict[str, str]:
    if isinstance(tree, str):
        return {path or "": tree}
    if isinstance(tree, Mapping):
        return {str(name): str(text) for name, text in tree.items()
                if isinstance(text, str)}
    return {}


def _has_reference(text: str, hit_path: object, hit_symbol: object,
                   new_symbol: object = None) -> bool:
    module = Path(str(hit_path or "")).stem
    symbol = str(hit_symbol or "").split(".")[-1]
    import_hit = False
    if module:
        quoted_module = re.escape(module)
        import_hit = bool(re.search(
            rf"(?m)^\s*(?:from\s+[\w.]*{quoted_module}[\w.]*\s+import\b|"
            rf"import\s+[^\n]*\b{quoted_module}\b|"
            rf"(?:import[^\n]*from\s*|require\s*\()['\"][^'\"]*"
            rf"{quoted_module}[^'\"]*['\"])", text,
        ))
    # Self-name guard: when the advised symbol shares the leaf name of the code
    # being written (the *common* case — deja fires precisely on similarly-named
    # cross-repo code, e.g. wilson_ci↔wilson_ci), a bare call is indistinguishable
    # from the writer calling *their own* copy.  Require an import in that case;
    # counting the self-call would inflate adoption (the §4b −0.26 lesson).
    if symbol and str(new_symbol or "").split(".")[-1] == symbol:
        return import_hit
    call_hit = False
    if symbol:
        call_re = re.compile(rf"(?<![\w$]){re.escape(symbol)}\s*\(")
        for line in text.splitlines():
            match = call_re.search(line)
            if not match:
                continue
            prefix = line[:match.start()].strip()
            # A declaration is not evidence of calling/reusing the advised
            # symbol.  Be conservative for Python/JS named functions and JS
            # method shorthand; false negatives only lower detector recall.
            if re.search(r"\b(?:def|function|class)\s*$", prefix):
                continue
            if not prefix and re.search(r"\)\s*\{\s*$", line):
                continue
            call_hit = True
            break
    return import_hit or call_hit


def _symbol_content(path: str, text: str, symbol: object) -> str | None:
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    wanted = str(symbol or "")
    try:
        # The indexer's parser is an optional deployment dependency.  Adoption
        # remains usable in the light base install and falls back conservatively
        # when it is absent.
        from .chunker import chunk_source
        chunks = chunk_source(text.encode("utf-8", errors="replace"), ext)
    except Exception:
        chunks = None
    if chunks is None:
        return _fallback_symbol_content(text, wanted, ext)
    exact = [chunk for chunk in chunks if chunk.symbol == wanted]
    if exact:
        return exact[0].content
    return None


def _fallback_symbol_content(text: str, symbol: str, ext: str) -> str | None:
    """Best-effort symbol region when tree-sitter is unavailable.

    False negatives become E3/E5/E4, never E1, so this fallback cannot inflate
    adoption.  Python indentation and brace-balanced JS/TS cover the hook's
    supported languages sufficiently for the exact-unchanged E2 check.
    """
    leaf = symbol.split(".")[-1]
    lines = text.splitlines()
    if ext == "py":
        start = next((index for index, line in enumerate(lines)
                      if re.match(rf"^\s*(?:async\s+)?def\s+{re.escape(leaf)}\s*\(",
                                  line)), None)
        if start is None:
            return None
        indent = len(lines[start]) - len(lines[start].lstrip())
        end = len(lines)
        for index in range(start + 1, len(lines)):
            line = lines[index]
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                end = index
                break
        return "\n".join(lines[start:end])

    if ext in {"js", "mjs", "cjs", "ts"}:
        pattern = re.compile(
            rf"\b(?:function\s+)?{re.escape(leaf)}\b[^\n]*?(?:=>\s*)?\{{")
        start = next((index for index, line in enumerate(lines)
                      if pattern.search(line)), None)
        if start is None:
            return None
        depth = 0
        seen = False
        for index in range(start, len(lines)):
            depth += lines[index].count("{") - lines[index].count("}")
            seen = seen or "{" in lines[index]
            if seen and depth <= 0:
                return "\n".join(lines[start:index + 1])
        return None

    if ext in {"sh", "bash"}:
        start = next((index for index, line in enumerate(lines)
                      if re.match(rf"^\s*(?:function\s+)?{re.escape(leaf)}\s*\(?.*\{{",
                                  line)), None)
        if start is None:
            return None
        depth = 0
        for index in range(start, len(lines)):
            depth += lines[index].count("{") - lines[index].count("}")
            if depth <= 0 and index > start:
                return "\n".join(lines[start:index + 1])
    return None


def _fire_time(record: Mapping[str, object]) -> str | None:
    for field in ("fire_ts", "fire_time", "ts", "timestamp", "created_at"):
        value = record.get(field)
        if value:
            return str(value)
    return None


def classify(record: Mapping[str, object], *, tree_reader: TreeReader,
             git_log: GitLog, fire_time: str | None = None) -> tuple[str, str]:
    """Classify one fired advisory using the E0–E5 first-match cascade."""
    if is_probe_record(dict(record)):
        return "excluded", "E0"

    repo = str(record.get("cwd_repo") or "")
    path_value = record.get("new_path")
    path = str(path_value) if path_value else None
    if not repo:
        return "cant_tell", "E5"
    # Path-anchored only.  A path-less record (the Stop surface)
    # cannot be located offline: a repo-wide symbol scan is O(records×files),
    # unsound (a reference in file X can't establish absence in symbol-file Y),
    # and — like every mode — blocked by the missing fire timestamp (§7.2/§7.4).
    # It yields nothing but `cant_tell`, so we return that without touching disk.
    if not path:
        return "cant_tell", "E5"
    try:
        tree = tree_reader(repo, path)
    except (OSError, subprocess.SubprocessError):
        return "cant_tell", "E5"
    files = _files(tree, path)
    if not files:
        return "cant_tell", "E5"

    new_symbol = record.get("new_symbol")
    symbol_content = next(
        (content for name, text in files.items()
         if (content := _symbol_content(name, text, new_symbol)) is not None),
        None)
    reference_now = any(_has_reference(text, record.get("hit_path"),
                                       record.get("hit_symbol"), new_symbol)
                        for text in files.values())

    effective_time = fire_time or _fire_time(record)
    if reference_now:
        # E1 (the ONLY path to `adopted`) requires proving the reference was
        # *absent at fire time*.  That needs a known pre-fire snapshot, which
        # needs a fire timestamp the current logs do not record — so E1 stays
        # dormant (→ E4) rather than ever manufacturing adoption. Adding `fire_ts`
        # to the hook writer would activate it (recommended, out-of-scope here).
        info = git_log(repo, path, effective_time)
        if info.get("is_git") and info.get("fire_snapshot_known"):
            old_text = str(info.get("content_at_fire") or "")
            if not _has_reference(old_text, record.get("hit_path"),
                                  record.get("hit_symbol"), new_symbol):
                return "adopted", "E1"
        return "cant_tell", "E4"

    if symbol_content is None:
        return "cant_tell", "E3"
    expected = str(record.get("new_content_sha") or "")
    if expected and hashlib.sha256(symbol_content.encode(
            "utf-8", errors="replace")).hexdigest() == expected:
        return "not_adopted", "E2"
    return "cant_tell", "E4"


def _read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        pass
    return rows


def _read_jsonl_fd(fd: int) -> list[dict]:
    """Read JSON objects from an already verified regular-file descriptor."""
    payload = bytearray()
    offset = 0
    while True:
        chunk = os.pread(fd, 64 * 1024, offset)
        if not chunk:
            break
        payload.extend(chunk)
        offset += len(chunk)
    rows: list[dict] = []
    for line in payload.decode("utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _open_private_directory(path: Path, *, label: str) -> int:
    """Create/open a real directory without following its final component."""
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise OSError(errno.ENOTSUP,
                      f"{label} requires O_NOFOLLOW support: {path}")
    flags = os.O_RDONLY | os.O_DIRECTORY | nofollow
    flags |= getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.ENOTDIR, f"{label} is not a directory: {path}")
        os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_existing_directory(path: Path, *, label: str) -> int | None:
    """Open an existing real directory without changing it or following it."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise OSError(errno.ENOTSUP,
                      f"{label} requires O_NOFOLLOW support: {path}")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK | nofollow
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.ENOTDIR, f"{label} is not a directory: {path}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_private_regular_at(
        directory_fd: int, name: str, *, label: str, create: bool,
        append: bool = False) -> int | None:
    """Open one regular file relative to a verified directory, race-safely."""
    if not name or name in {".", ".."} or os.path.basename(name) != name:
        raise ValueError(f"{label} must be a filename without separators: {name!r}")
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise OSError(errno.ENOTSUP,
                      f"{label} requires O_NOFOLLOW support: {name}")
    flags = os.O_RDWR | os.O_NONBLOCK | nofollow
    flags |= getattr(os, "O_CLOEXEC", 0)
    if create:
        flags |= os.O_CREAT
    if append:
        flags |= os.O_APPEND
    try:
        fd = os.open(name, flags, 0o600, dir_fd=directory_fd)
    except FileNotFoundError:
        if not create:
            return None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL,
                          f"{label} is not a regular file: {name}")
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _worksheet_key(item_id: object) -> str:
    return re.sub(r"^\d{2}-", "", str(item_id or ""), count=1)


def _metric_label(row: Mapping[str, object]) -> str:
    outcome = str(row.get("outcome") or "")
    return outcome if outcome in {"adopted", "not_adopted"} \
        else str(row.get("label") or "cant_tell")


def _rate(rows: list[dict]) -> dict:
    # Only definitive outcomes enter the precision denominator.  Unknown,
    # cant_tell, malformed persisted rows, and manual ``na`` remain coverage
    # misses rather than silently becoming negatives.
    counts = Counter(_metric_label(row) for row in rows)
    adopted = counts["adopted"]
    decided = adopted + counts["not_adopted"]
    point, low, high = wilson_ci(adopted, decided)
    return {
        "n_total": len(rows), "n_decided": decided, "n_adopted": adopted,
        "n_not_adopted": counts["not_adopted"],
        "n_cant_tell": counts["cant_tell"],
        "rate": round(point, 4) if decided else None,
        "wilson95": [round(low, 4), round(high, 4)] if decided else None,
        "coverage": round(decided / len(rows), 4) if rows else None,
    }


def _breakdowns(rows: list[dict], field: str) -> dict:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        grouped[str(row[field])].append(row)
    return {name: _rate(group) for name, group in sorted(grouped.items())}


def _latest_outcomes(
    rows: list[dict],
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Return persisted-id and canonical/legacy-alias latest outcome maps."""
    persisted: dict[str, dict] = {}
    aliases: dict[str, dict] = {}
    for append_index, event in enumerate(rows):
        advisory_id = event.get("advisory_id")
        outcome = event.get("outcome")
        if not isinstance(advisory_id, str) or \
                outcome not in {"adopted", "not_adopted"}:
            continue
        indexed = {**event, "_append_index": append_index}
        persisted[advisory_id] = indexed
        aliases[advisory_id] = indexed
        declared_aliases = event.get("advisory_id_aliases")
        if isinstance(declared_aliases, list):
            for alias in declared_aliases:
                if isinstance(alias, str) and re.fullmatch(
                        r"sha256:[0-9a-f]{64}", alias):
                    aliases[alias] = indexed
        source = event.get("source")
        if isinstance(source, Mapping):
            for alias in advisory_identity_aliases(source):
                aliases[alias] = indexed
    return persisted, aliases


def _latest_for_identities(
    rows_by_identity: Mapping[str, dict],
    identities: tuple[str, ...] | list[str],
) -> dict | None:
    matches = [
        rows_by_identity[identity]
        for identity in identities
        if identity in rows_by_identity
    ]
    return max(
        matches,
        key=lambda row: int(row.get("_append_index", -1)),
        default=None,
    )


def collect(*, state_dir: str = DEFAULT_STATE_DIR,
            worksheet_final: str | os.PathLike[str] | None = None,
            tally_path: str | os.PathLike[str] | None = None,
            outcomes_path: str | os.PathLike[str] | None = None,
            tree_reader: TreeReader | None = None,
            git_log: GitLog | None = None,
            _outcome_rows: list[dict] | None = None,
            _tally_rows: list[dict] | None = None) -> dict:
    """Read both advisory surfaces, classify fires, and aggregate §7 metrics."""
    reader = tree_reader or _default_tree_reader
    history = git_log or _default_git_log
    raw: list[dict] = []
    for surface, base in (("pretool", ADVISORY_BASE), ("stop", STOP_ADVISORY_BASE)):
        for record in read_records(state_dir, base):
            if record.get("fired"):
                tagged = dict(record)
                tagged["surface"] = surface
                raw.append(tagged)

    records: list[dict] = []
    excluded = 0
    for record in raw:
        label, evidence = classify(record, tree_reader=reader, git_log=history)
        if label == "excluded":
            excluded += 1
            continue
        record_id = join_key(record)
        identities = advisory_identity_aliases(record)
        records.append({**record, "record_id": record_id,
                        "advisory_id": identities[0],
                        "advisory_identity_version":
                            ADVISORY_IDENTITY_VERSION,
                        "legacy_advisory_ids": list(identities[1:]),
                        "label": label, "outcome": None,
                        "evidence_code": evidence,
                        "anchor": "path" if record.get("new_path") else "symbol"})

    actual_outcomes_path = (Path(outcomes_path) if outcomes_path is not None
                            else Path(state_dir) / OUTCOMES_BASE)
    outcome_rows = (_outcome_rows if _outcome_rows is not None
                    else _read_jsonl(actual_outcomes_path))
    persisted_outcomes, latest_outcomes = _latest_outcomes(outcome_rows)
    for record in records:
        event = _latest_for_identities(
            latest_outcomes,
            (record["advisory_id"], *record["legacy_advisory_ids"]),
        )
        if event:
            record["outcome"] = event["outcome"]
            record["outcome_provenance"] = event.get("provenance")
            record["outcome_recorded_at"] = event.get("recorded_at")

    worksheet_path = Path(worksheet_final) if worksheet_final is not None \
        else DEFAULT_WORKSHEET
    worksheet_available = worksheet_path.is_file()
    verdicts = {_worksheet_key(row.get("item_id")): row.get("verdict")
                for row in _read_jsonl(worksheet_path)} if worksheet_available else {}
    for record in records:
        record["reusability_verdict"] = verdicts.get(record["record_id"])
    joined = [row for row in records if row["record_id"] in verdicts]
    reusable = [row for row in joined
                if str(row.get("reusability_verdict") or "").lower() == "reusable"]

    gate = _rate(reusable) if worksheet_available else None
    unconditional = _rate(joined if worksheet_available else records)
    actual_tally_path = (Path(tally_path) if tally_path is not None
                         else Path(state_dir) / TALLY_BASE)
    tally_rows = (_tally_rows if _tally_rows is not None
                  else (_read_jsonl(actual_tally_path)
                        if str(actual_tally_path) else []))
    latest = {str(row.get("record_id") or ""): str(row.get("mark") or "")
              for row in tally_rows if row.get("record_id")}
    known_ids = {row["record_id"] for row in records}
    decided_marks = [mark for key, mark in latest.items()
                     if key in known_ids and mark in {"accepted", "ignored"}]
    accepted = decided_marks.count("accepted")
    tally_point, tally_low, tally_high = wilson_ci(accepted, len(decided_marks))
    reusable_ids = {row["record_id"] for row in reusable}
    reusable_marks = [mark for key, mark in latest.items()
                      if key in reusable_ids and mark in {"accepted", "ignored"}]
    reusable_accepted = reusable_marks.count("accepted")
    rp, rl, rh = wilson_ci(reusable_accepted, len(reusable_marks))
    overlaps = [(row["label"], latest[row["record_id"]]) for row in records
                if row["record_id"] in latest
                and row["label"] in {"adopted", "not_adopted"}
                and latest[row["record_id"]] in {"accepted", "ignored"}]
    agreements = sum((label == "adopted") == (mark == "accepted")
                     for label, mark in overlaps)

    notes = []
    if not worksheet_available:
        notes.append("HOLD: worksheet.final.jsonl absent; reusable-conditioned metric skipped")
    elif gate and gate["n_decided"] < HOLD_DECIDED_N:
        notes.append(f"HOLD: reusable decided-N={gate['n_decided']} is too small")
    organic_pretool_n = sum(row["surface"] == "pretool" for row in records)
    if organic_pretool_n < HOLD_DECIDED_N:
        notes.append(f"organic pretool N={organic_pretool_n}; do not annualize")
    # Structural-blocker banners (§7.2/§7.4): make the two data-schema gaps that
    # cap the detector explicit in every report, so a 0-adopted result is read as
    # "instrument blind", not "measured zero adoption".
    n_pathless = sum(row["anchor"] == "symbol" for row in records)
    if n_pathless:
        notes.append(
            f"{n_pathless} path-less (Stop-surface) records are offline-"
            "undetectable → cant_tell; only the pretool surface carries new_path")
    n_adopted = sum(row["label"] == "adopted" for row in records)
    if n_adopted == 0 and records:
        notes.append(
            "0 `adopted`: E1 needs a fire timestamp the hook does not log — "
            "detector emits only not_adopted/cant_tell until `fire_ts` is added; "
            "use the operator tally (--tally) as the primary adoption signal")

    return {
        "state_dir": state_dir,
        "worksheet": {"path": str(worksheet_path),
                      "available": worksheet_available, "joined_n": len(joined)},
        "n_fired_read": len(raw), "n_excluded_probe": excluded,
        "n_classified": len(records), "organic_pretool_n": organic_pretool_n,
        "adoption": gate,
        "unconditional_complement": unconditional,
        "by_surface": _breakdowns(records, "surface"),
        "by_anchor": _breakdowns(records, "anchor"),
        "tally": {
            "path": str(actual_tally_path), "marks_n": len(latest),
            # The primary tally rate is conditioned on adjudicated reusable
            # fires, matching the ROI adoption term.  ``all_*`` is the non-gate
            # monitoring complement.
            "decided_n": len(reusable_marks),
            "accepted_n": reusable_accepted,
            "rate": round(rp, 4) if reusable_marks else None,
            "wilson95": ([round(rl, 4), round(rh, 4)]
                         if reusable_marks else None),
            "all_decided_n": len(decided_marks),
            "all_accepted_n": accepted,
            "all_rate": round(tally_point, 4) if decided_marks else None,
            "all_wilson95": ([round(tally_low, 4), round(tally_high, 4)]
                             if decided_marks else None),
            "agreement_n": len(overlaps),
            "agreement": round(agreements / len(overlaps), 4) if overlaps else None,
        },
        "outcomes": {
            "path": str(actual_outcomes_path),
            "valid_latest_n": len(persisted_outcomes),
            "joined_n": sum(row["outcome"] is not None for row in records),
        },
        "notes": notes,
        "records": records,
    }


def _latest_tallies(rows: list[dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    """Return latest manual marks keyed by advisory id and legacy record id."""
    by_advisory: dict[str, dict] = {}
    by_record: dict[str, dict] = {}
    for append_index, row in enumerate(rows):
        if row.get("mark") not in TALLY_MARKS:
            continue
        indexed = {**row, "_append_index": append_index}
        if row.get("advisory_id"):
            by_advisory[str(row["advisory_id"])] = indexed
        if row.get("record_id"):
            by_record[str(row["record_id"])] = indexed
    return by_advisory, by_record


def _decision_signature(event: Mapping[str, object]) -> tuple[str, str, str]:
    provenance = event.get("provenance")
    provenance = provenance if isinstance(provenance, Mapping) else {}
    return (str(event.get("outcome") or ""),
            str(provenance.get("kind") or ""),
            str(provenance.get("decision") or
                provenance.get("evidence_code") or ""))


def materialize_outcomes(
        *, state_dir: str = DEFAULT_STATE_DIR,
        worksheet_final: str | os.PathLike[str] | None = None,
        tally_path: str | os.PathLike[str] | None = None,
        outcomes_path: str | os.PathLike[str] | None = None,
        tree_reader: TreeReader | None = None,
        git_log: GitLog | None = None) -> dict:
    """Append new definitive E1/E2 or manual outcomes, idempotently.

    Manual ``accepted``/``ignored`` marks override classifier decisions.
    Advisory-id tallies are exact.  A legacy record-id-only tally is used only
    when that id maps to exactly one advisory identity; collision-ambiguous
    legacy marks are ignored rather than applied to multiple events.
    """
    state = Path(state_dir).expanduser()
    actual_tally = Path(tally_path) if tally_path is not None \
        else state / TALLY_BASE
    actual_outcomes = Path(outcomes_path) if outcomes_path is not None \
        else state / OUTCOMES_BASE
    state_fd = _open_private_directory(state, label="adoption state directory")
    outcomes_dir_fd: int | None = None
    tally_dir_fd: int | None = None
    tally_fd: int | None = None
    lock_fd: int | None = None
    outcomes_fd: int | None = None
    lock_held = False
    try:
        if os.path.abspath(state) == os.path.abspath(actual_outcomes.parent):
            outcomes_dir_fd = os.dup(state_fd)
        else:
            outcomes_dir_fd = _open_private_directory(
                actual_outcomes.parent, label="adoption outcomes directory")
        lock_fd = _open_private_regular_at(
            outcomes_dir_fd, OUTCOMES_LOCK_BASE,
            label="adoption outcomes lock", create=True)
        assert lock_fd is not None
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        lock_held = True
        if os.path.abspath(state) == os.path.abspath(actual_tally.parent):
            tally_dir_fd = os.dup(state_fd)
        else:
            tally_dir_fd = _open_existing_directory(
                actual_tally.parent, label="adoption tally directory")
        if tally_dir_fd is not None:
            tally_fd = _open_private_regular_at(
                tally_dir_fd, actual_tally.name,
                label="adoption tally", create=False)
        tally_rows = (_read_jsonl_fd(tally_fd)
                      if tally_fd is not None else [])
        outcomes_fd = _open_private_regular_at(
            outcomes_dir_fd, actual_outcomes.name,
            label="adoption outcomes", create=False, append=True)
        existing_outcomes = (_read_jsonl_fd(outcomes_fd)
                             if outcomes_fd is not None else [])
        report = collect(
            state_dir=str(state), worksheet_final=worksheet_final,
            tally_path=actual_tally, outcomes_path=actual_outcomes,
            tree_reader=tree_reader, git_log=git_log,
            _outcome_rows=existing_outcomes, _tally_rows=tally_rows)

        exact_tallies, legacy_tallies = _latest_tallies(tally_rows)
        identities_by_record: dict[str, set[str]] = defaultdict(set)
        for record in report["records"]:
            identities_by_record[record["record_id"]].add(record["advisory_id"])

        candidates: list[dict] = []
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        for record in report["records"]:
            advisory_id = record["advisory_id"]
            exact_candidates = [
                exact_tallies[identity]
                for identity in (
                    advisory_id, *record["legacy_advisory_ids"]
                )
                if identity in exact_tallies
            ]
            tally = max(
                exact_candidates,
                key=lambda row: int(row["_append_index"]),
                default=None,
            )
            tally_identity = (
                "advisory_id"
                if tally and tally.get("advisory_id") == advisory_id
                else "legacy_advisory_id"
            )
            if tally is None and \
                    len(identities_by_record[record["record_id"]]) == 1:
                tally = legacy_tallies.get(record["record_id"])
                tally_identity = "legacy_record_id"

            mark = tally.get("mark") if tally else None
            if mark in {"accepted", "ignored"}:
                outcome = "adopted" if mark == "accepted" else "not_adopted"
                provenance = {
                    "kind": "manual", "decision": str(mark),
                    "tally_recorded_at": tally.get("ts"),
                    "tally_identity": tally_identity,
                }
            elif record["label"] in {"adopted", "not_adopted"}:
                outcome = record["label"]
                provenance = {
                    "kind": "classifier",
                    "decision": record["evidence_code"],
                    "evidence_code": record["evidence_code"],
                }
            else:
                continue

            candidates.append({
                "schema_version": 2,
                "advisory_id": advisory_id,
                "advisory_identity_version": ADVISORY_IDENTITY_VERSION,
                "advisory_id_aliases": record["legacy_advisory_ids"],
                "record_id": record["record_id"],
                "outcome": outcome,
                "provenance": provenance,
                "recorded_at": now,
                "source": {
                    "surface": record.get("surface"),
                    "source": record.get("source"),
                    "tool_name": record.get("tool_name"),
                    "session_id": record.get("session_id"),
                    "invocation_id": record.get("invocation_id"),
                    "cwd_repo": record.get("cwd_repo"),
                    "new_path": record.get("new_path"),
                    "new_symbol": record.get("new_symbol"),
                    "new_content_sha": record.get("new_content_sha"),
                    "hit_content_sha": record.get("hit_content_sha"),
                    "hit_chunk_id": record.get("hit_chunk_id"),
                    "hit_repo": record.get("hit_repo"),
                    "hit_path": record.get("hit_path"),
                    "hit_symbol": record.get("hit_symbol"),
                    "fire_time": _fire_time(record),
                },
            })

        appended = 0
        _persisted, latest = _latest_outcomes(existing_outcomes)
        candidate_latest = {event["advisory_id"]: event for event in candidates}
        pending = [
            event for advisory_id, event in candidate_latest.items()
            if _decision_signature(_latest_for_identities(
                latest,
                (advisory_id, *event.get("advisory_id_aliases", [])),
            ) or {})
            != _decision_signature(event)
        ]
        if pending:
            if outcomes_fd is None:
                outcomes_fd = _open_private_regular_at(
                    outcomes_dir_fd, actual_outcomes.name,
                    label="adoption outcomes", create=True, append=True)
                assert outcomes_fd is not None
            payload = "".join(
                json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
                for event in pending).encode("utf-8")
            view = memoryview(payload)
            while view:
                written = os.write(outcomes_fd, view)
                if written <= 0:
                    raise OSError("short append to adoption outcomes")
                view = view[written:]
            os.fsync(outcomes_fd)
            appended = len(pending)
    finally:
        if tally_fd is not None:
            os.close(tally_fd)
        if tally_dir_fd is not None:
            os.close(tally_dir_fd)
        if outcomes_fd is not None:
            os.close(outcomes_fd)
        if lock_fd is not None:
            if lock_held:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        if outcomes_dir_fd is not None:
            os.close(outcomes_dir_fd)
        os.close(state_fd)
    return {
        "path": str(actual_outcomes), "eligible_n": len(candidates),
        "appended_n": appended,
    }


def record_tally(state_dir: str, identity: str, mark: str) -> str:
    """Append one operator mark by legacy record id or exact advisory id."""
    if mark not in TALLY_MARKS:
        raise ValueError(f"mark must be one of {sorted(TALLY_MARKS)}")
    exact = re.fullmatch(r"sha256:[0-9a-f]{64}", identity)
    if identity.startswith("sha256:") and exact is None:
        raise ValueError("advisory_id must be sha256 followed by 64 lowercase hex digits")
    state = Path(state_dir).expanduser()
    path = state / TALLY_BASE
    row = {
        ("advisory_id" if exact else "record_id"): identity,
        "mark": mark,
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    state_fd = _open_private_directory(state, label="adoption state directory")
    fd: int | None = None
    try:
        fd = _open_private_regular_at(
            state_fd, TALLY_BASE, label="adoption tally",
            create=True, append=True)
        assert fd is not None
        payload = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        written = os.write(fd, payload)
        if written != len(payload):
            raise OSError("short append to adoption tally")
        os.fsync(fd)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(state_fd)
    return str(path)
