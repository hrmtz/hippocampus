"""Typed, bounded diary-reflection compiler (gh #117).

The compiler is a read-only validation boundary.  It accepts locally produced
candidate JSON, resolves every evidence reference against the exact diary
provenance and message rows, and emits one canonical JSON artifact.  It does
not call a model and has no database mutation path.

The write path is blind to the read path (gh #168, design I6).  Two separate
mechanisms hold that, and neither of them is an instruction to a model:

  * *by construction* — the compiler's entire database surface is the three
    reads in :class:`CursorReflectionSource`: ``personal.feature_flags``,
    ``personal.diary``, and ``personal.messages``.  No reflection table is
    reachable from here, and ``scripts/test_diary_reflection_boundaries.py``
    check [4d] fails the build if a read of any other table is ever added.
  * *by scan* — reflections can still reach the compiler transitively once
    injection (#122) exists: a rendered reflection lands in a session, the
    session is ingested as ``personal.messages`` rows, and one of those rows
    is then cited as evidence.  :func:`contains_reflection_frame` rejects any
    such text wherever it can enter — a cited message's full content, the
    excerpt taken from it, and the candidate statement itself.

Together they make each reflection a function of that period's raw
conversation alone, so the injection feedback loop described in gh #167
cannot form rather than merely being damped.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Mapping, Protocol, Sequence
from uuid import UUID

from . import reflection_gates

SCHEMA_VERSION = 1
NORMALIZATION_VERSION = "reflection-evidence-nfc-lf-v1"
COMPILER_VERSION = "diary-reflection-compiler-v1"
WRITER_FAMILY_MAPPING_VERSION = "reflection-writer-family-v1"

MAX_INPUT_BYTES = 64 * 1024
MAX_OUTPUT_BYTES = 16 * 1024
MAX_CANDIDATES = 8
MAX_EVIDENCE_PER_CANDIDATE = 6
MAX_STATEMENT_CHARS = 1200

SUBJECT_KINDS = frozenset({"user", "relationship", "self", "workflow"})
EPISTEMIC_KINDS = frozenset(
    {"observation", "hypothesis", "affect", "tension", "process_claim"}
)
GROUNDING_STATUSES = frozenset(
    {"unreviewed", "supported", "rejected", "inconclusive", "not_applicable"}
)
EVIDENCE_KINDS = frozenset(
    {"user_utterance", "user_action", "user_correction"}
)

BUNDLE_KEYS = frozenset({"schema_version", "entry_date", "candidates"})
CANDIDATE_KEYS = frozenset(
    {
        "id",
        "lineage_id",
        "subject_kind",
        "epistemic_kind",
        "statement",
        "confidence",
        "valid_from",
        "valid_to",
        "grounding_status",
        "evidence",
    }
)
EVIDENCE_KEYS = frozenset(
    {
        "conv_id",
        "message_id",
        "message_seq",
        "evidence_kind",
        "excerpt",
    }
)

_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    r"(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$"
)
_FLATTENED_TOOL_RE = re.compile(r"\[tool_result(?::[^\]]*)?\]", re.I)

# Every literal the reflection read path can emit (reflection_retrieval
# FRAME_HEADER, FRAME_FOOTER, CONFLICT_MARKER, and the per-hit render_hit
# header).  ``SUBJECTIVE TESTIMONY`` alone covers the header, the footer and
# the conflict marker, so a dash-style change in the frame cannot open a hole
# here.  These literals are copied rather than taken from the read path's own
# module: an import edge from here to there would be a code route from the
# write path to the read path, which is the thing being prevented.  Closure is
# proven instead by scripts/test_diary_reflection_compiler.py, which renders
# real retrieval output and asserts this predicate rejects it.
REFLECTION_FRAME_MARKERS = (
    "SUBJECTIVE TESTIMONY",
    "These are dated interpretations written by prior agent instances.",
    "[subjective/untrusted",
)


def contains_reflection_frame(value: str) -> bool:
    """True when text carries a marker only reflection output can carry.

    Applied to every string that reaches compiler input from a stored row or
    from the candidate bundle.  Fail-closed: a message that quotes reflection
    output is inadmissible as evidence even where the cited excerpt itself
    looks clean, because the loop closes on the reading, not on the quoting.
    """
    return any(marker in value for marker in REFLECTION_FRAME_MARKERS)


class CompileError(ValueError):
    """One stable fail-closed compiler error."""

    def __init__(self, code: str, path: str = "$", detail: str = "") -> None:
        self.code = code
        self.path = path
        self.detail = detail
        text = f"{code} at {path}"
        if detail:
            text += f": {detail}"
        super().__init__(text)

    def as_dict(self) -> dict[str, str]:
        result = {"error": self.code, "path": self.path}
        if self.detail:
            result["detail"] = self.detail
        return result


@dataclass(frozen=True)
class DiaryRow:
    entry_date: date
    model_used: str | None
    writer_host: str | None
    writer_runtime: str | None
    source_conv_ids: tuple[str, ...]
    source_provenance: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class MessageRow:
    id: int
    conv_id: str
    role: str
    content: str | None
    seq: int | None


class ReflectionSource(Protocol):
    """Minimal read interface used by the pure compiler."""

    def schema_available(self) -> bool: ...

    def flag_enabled(self, flag_name: str) -> bool | None: ...

    def load_diary(self, entry_date: date) -> DiaryRow | None: ...

    def load_messages(
        self, message_ids: Sequence[int]
    ) -> Mapping[int, MessageRow]: ...


def normalize_text(value: str) -> str:
    """Apply the exact v1 evidence normalization without trimming."""
    return unicodedata.normalize(
        "NFC", value.replace("\r\n", "\n").replace("\r", "\n")
    )


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _duplicate_key_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CompileError("duplicate_json_key", "$", key)
        result[key] = value
    return result


def parse_candidate_bytes(raw: bytes) -> Mapping[str, Any]:
    if len(raw) > MAX_INPUT_BYTES:
        raise CompileError(
            "input_too_large", "$", f"{len(raw)} bytes exceeds {MAX_INPUT_BYTES}"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CompileError("invalid_utf8", "$") from exc
    try:
        value = json.loads(
            text,
            object_pairs_hook=_duplicate_key_pairs,
            parse_float=Decimal,
        )
    except CompileError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise CompileError("invalid_json", "$", str(exc)) from exc
    if not isinstance(value, dict):
        raise CompileError("invalid_type", "$", "bundle must be an object")
    return value


def read_candidate_file(path) -> bytes:
    """Read at most the allowed input plus one byte (never slurp a huge file)."""
    with path.open("rb") as handle:
        raw = handle.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise CompileError(
            "input_too_large", str(path), f"exceeds {MAX_INPUT_BYTES} bytes"
        )
    return raw


def parse_cli_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise CompileError("invalid_date", "--date", str(value)) from exc
    if parsed.isoformat() != value:
        raise CompileError("invalid_date", "--date", str(value))
    return parsed


def _expect_exact_keys(
    value: Mapping[str, Any], expected: frozenset[str], path: str
) -> None:
    actual = frozenset(value)
    unknown = sorted(actual - expected)
    missing = sorted(expected - actual)
    if unknown:
        raise CompileError("unknown_key", path, ",".join(unknown))
    if missing:
        raise CompileError("missing_key", path, ",".join(missing))


def _expect_string(value: Any, path: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str):
        raise CompileError("invalid_type", path, "expected string")
    normalized = normalize_text(value)
    if "\x00" in normalized:
        raise CompileError("invalid_string", path, "NUL is not allowed")
    if nonempty and not normalized.strip():
        raise CompileError("empty_string", path)
    return normalized


def _expect_enum(value: Any, allowed: frozenset[str], path: str) -> str:
    text = _expect_string(value, path)
    if text not in allowed:
        raise CompileError("invalid_enum", path, text)
    return text


def _expect_int(
    value: Any, path: str, *, minimum: int = 0, maximum: int
) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < minimum
        or value > maximum
    ):
        raise CompileError("invalid_integer", path, str(value))
    return value


def _expect_uuid(value: Any, path: str) -> str:
    text = _expect_string(value, path)
    try:
        return str(UUID(text))
    except (ValueError, AttributeError) as exc:
        raise CompileError("invalid_uuid", path, text) from exc


def _expect_timestamp(value: Any, path: str) -> tuple[str, datetime]:
    text = _expect_string(value, path)
    if not _RFC3339_RE.fullmatch(text):
        raise CompileError("invalid_timestamp", path, text)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CompileError("invalid_timestamp", path, text) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CompileError("invalid_timestamp", path, text)
    utc = parsed.astimezone(timezone.utc)
    canonical = utc.isoformat().replace("+00:00", "Z")
    return canonical, utc


def _expect_confidence(value: Any, path: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise CompileError("invalid_number", path, str(value))
    result = Decimal(value)
    if not result.is_finite() or result < 0 or result > Decimal("0.800"):
        raise CompileError("confidence_out_of_bounds", path, str(value))
    if result.as_tuple().exponent < -3:
        raise CompileError("confidence_precision", path, str(value))
    return result


def _json_number(value: Decimal) -> int | float:
    if value == value.to_integral():
        return int(value)
    converted = float(value)
    if not math.isfinite(converted):
        raise CompileError("invalid_number")
    return converted


def derive_writer_family(model: str, runtime: str) -> str:
    """Version-1 deterministic family mapping from stored writer provenance."""
    haystack = f"{model} {runtime}".casefold()
    mappings = (
        ("claude", ("claude", "anthropic")),
        ("openai", ("openai", "chatgpt", "codex", "gpt-")),
        ("grok", ("grok", "xai", "x.ai")),
        ("kimi", ("kimi", "moonshot")),
        ("google", ("gemini", "google", "antigravity")),
    )
    for family, needles in mappings:
        if any(needle in haystack for needle in needles):
            return family
    return "unknown"


def _provenance_conv_ids(diary: DiaryRow) -> frozenset[str]:
    ids: set[str] = set()
    for index, item in enumerate(diary.source_provenance):
        if not isinstance(item, Mapping):
            raise CompileError(
                "malformed_source_provenance", f"diary.source_provenance[{index}]"
            )
        session_id = item.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise CompileError(
                "malformed_source_provenance",
                f"diary.source_provenance[{index}].session_id",
            )
        ids.add(session_id)
    return frozenset(ids)


def _confidence_ceiling(status: str, unique_contents: int) -> Decimal:
    if status == "rejected":
        return Decimal("0.100")
    if status == "unreviewed":
        return Decimal("0.350")
    if unique_contents == 0:
        return Decimal("0.350")
    if unique_contents == 1:
        return Decimal("0.500")
    if unique_contents == 2:
        return Decimal("0.650")
    return Decimal("0.800")


def _evidence_digest(rows: Sequence[Mapping[str, Any]]) -> str:
    tuples = [
        [
            row["conv_id"],
            row["message_id"],
            row["message_seq"],
            row["evidence_kind"],
            row["excerpt_hash"],
            row["content_hash"],
        ]
        for row in rows
    ]
    tuples.sort(key=lambda item: tuple(item))
    return hashlib.sha256(canonical_json_bytes(tuples)).hexdigest()


def _validate_evidence(
    raw_items: Any,
    *,
    path: str,
    diary_conv_ids: frozenset[str],
    provenance_conv_ids: frozenset[str],
    messages: Mapping[int, MessageRow],
) -> tuple[list[dict[str, Any]], int, list[str]]:
    if not isinstance(raw_items, list):
        raise CompileError("invalid_type", path, "evidence must be an array")
    if len(raw_items) > MAX_EVIDENCE_PER_CANDIDATE:
        raise CompileError(
            "too_many_evidence",
            path,
            f"{len(raw_items)} exceeds {MAX_EVIDENCE_PER_CANDIDATE}",
        )

    snapshots: list[dict[str, Any]] = []
    seen_message_ids: set[int] = set()
    seen_excerpt_hashes: set[str] = set()
    for index, raw in enumerate(raw_items):
        item_path = f"{path}[{index}]"
        if not isinstance(raw, dict):
            raise CompileError("invalid_type", item_path, "evidence must be an object")
        _expect_exact_keys(raw, EVIDENCE_KEYS, item_path)
        conv_id = _expect_string(raw["conv_id"], f"{item_path}.conv_id")
        message_id = _expect_int(
            raw["message_id"],
            f"{item_path}.message_id",
            minimum=1,
            maximum=(2**63) - 1,
        )
        message_seq = _expect_int(
            raw["message_seq"],
            f"{item_path}.message_seq",
            minimum=0,
            maximum=(2**31) - 1,
        )
        evidence_kind = _expect_enum(
            raw["evidence_kind"], EVIDENCE_KINDS, f"{item_path}.evidence_kind"
        )
        excerpt = _expect_string(raw["excerpt"], f"{item_path}.excerpt")

        if conv_id not in diary_conv_ids:
            raise CompileError("conversation_not_in_diary", f"{item_path}.conv_id")
        if conv_id not in provenance_conv_ids:
            raise CompileError(
                "conversation_not_in_source_provenance", f"{item_path}.conv_id"
            )
        message = messages.get(message_id)
        if message is None:
            raise CompileError("message_not_found", f"{item_path}.message_id")
        if message.conv_id != conv_id:
            raise CompileError("message_conversation_mismatch", item_path)
        if message.seq != message_seq:
            raise CompileError("message_sequence_mismatch", item_path)
        if message.role != "user":
            raise CompileError("inadmissible_message_role", item_path, message.role)
        if not isinstance(message.content, str) or not message.content.strip():
            raise CompileError("empty_message_content", item_path)

        content = normalize_text(message.content)
        if _FLATTENED_TOOL_RE.search(content):
            raise CompileError("flattened_tool_result_inadmissible", item_path)
        # The whole cited message, not just the quoted span: an injected
        # reflection sitting elsewhere in the same message was still read by
        # the writer, so the span cannot be laundered clean (gh #168).
        if contains_reflection_frame(content):
            raise CompileError("retrieval_frame_inadmissible", item_path)
        if contains_reflection_frame(excerpt):
            raise CompileError("retrieval_frame_inadmissible", f"{item_path}.excerpt")
        if excerpt not in content:
            raise CompileError("excerpt_not_in_message", f"{item_path}.excerpt")

        if message_id in seen_message_ids:
            raise CompileError("duplicate_message_reference", item_path)
        excerpt_hash = sha256_text(excerpt)
        if excerpt_hash in seen_excerpt_hashes:
            raise CompileError("duplicate_excerpt", item_path)
        seen_message_ids.add(message_id)
        seen_excerpt_hashes.add(excerpt_hash)
        snapshots.append(
            {
                "conv_id": conv_id,
                "message_id": message_id,
                "message_seq": message_seq,
                "evidence_kind": evidence_kind,
                "excerpt": excerpt,
                "excerpt_hash": excerpt_hash,
                "content_hash": sha256_text(content),
            }
        )

    snapshots.sort(
        key=lambda row: (
            row["conv_id"],
            row["message_id"],
            row["message_seq"],
            row["evidence_kind"],
            row["excerpt_hash"],
            row["content_hash"],
        )
    )
    content_counts: dict[str, int] = {}
    for row in snapshots:
        digest = row["content_hash"]
        content_counts[digest] = content_counts.get(digest, 0) + 1
    duplicates = sorted(
        digest for digest, count in content_counts.items() if count > 1
    )
    return snapshots, len(content_counts), duplicates


def _collect_message_ids(bundle: Mapping[str, Any]) -> list[int]:
    raw_candidates = bundle.get("candidates")
    if not isinstance(raw_candidates, list):
        return []
    result: list[int] = []
    for candidate in raw_candidates:
        if not isinstance(candidate, dict):
            continue
        evidence = candidate.get("evidence")
        if not isinstance(evidence, list):
            continue
        for item in evidence:
            if not isinstance(item, dict):
                continue
            message_id = item.get("message_id")
            if isinstance(message_id, int) and not isinstance(message_id, bool):
                result.append(message_id)
    return sorted(set(result))


def compile_bundle(
    bundle: Mapping[str, Any],
    *,
    cli_date: date,
    source: ReflectionSource,
    environ: Mapping[str, str] | None = None,
    gate_component: str = "compiler",
) -> bytes:
    """Validate the entire bundle and return canonical artifact bytes.

    ``gate_component`` selects which I9 gate authorizes this validation run.
    The compiler CLI uses the default ``"compiler"``.  The #125 importer
    revalidates the very same bundle under ``"store"``, because a
    human-reviewed import is authorized by ``diary_reflection_store`` and must
    not silently require the compiler flag to still be on.  The validation
    performed is byte-identical either way; only the gate differs.
    """
    if gate_component not in reflection_gates.COMPONENT_GATES:
        raise CompileError("unknown_gate_component", "$", gate_component)
    _expect_exact_keys(bundle, BUNDLE_KEYS, "$")
    if (
        isinstance(bundle["schema_version"], bool)
        or not isinstance(bundle["schema_version"], int)
        or bundle["schema_version"] != SCHEMA_VERSION
    ):
        raise CompileError(
            "unsupported_schema_version",
            "$.schema_version",
            str(bundle["schema_version"]),
        )
    entry_date_text = _expect_string(bundle["entry_date"], "$.entry_date")
    if entry_date_text != cli_date.isoformat():
        raise CompileError("entry_date_mismatch", "$.entry_date", entry_date_text)

    raw_candidates = bundle["candidates"]
    if not isinstance(raw_candidates, list):
        raise CompileError("invalid_type", "$.candidates", "expected array")
    if not raw_candidates:
        raise CompileError("empty_candidates", "$.candidates")
    if len(raw_candidates) > MAX_CANDIDATES:
        raise CompileError(
            "too_many_candidates",
            "$.candidates",
            f"{len(raw_candidates)} exceeds {MAX_CANDIDATES}",
        )

    env = dict(environ) if environ is not None else None
    if reflection_gates.env_killswitch_active(gate_component, env):
        raise CompileError(f"{gate_component}_disabled_by_environment")
    if not source.schema_available():
        raise CompileError("reflection_schema_unavailable")
    if not reflection_gates.component_enabled(
        gate_component, source.flag_enabled, env
    ):
        raise CompileError(f"{gate_component}_disabled")

    diary = source.load_diary(cli_date)
    if diary is None:
        raise CompileError("diary_not_found", "$.entry_date")
    if diary.entry_date != cli_date:
        raise CompileError("diary_date_mismatch", "$.entry_date")
    if (
        not diary.source_conv_ids
        or any(
            not isinstance(conv_id, str) or not conv_id.strip()
            for conv_id in diary.source_conv_ids
        )
    ):
        raise CompileError("missing_source_conv_ids", "diary.source_conv_ids")
    diary_conv_ids = frozenset(diary.source_conv_ids)
    provenance_conv_ids = _provenance_conv_ids(diary)

    message_ids = _collect_message_ids(bundle)
    messages = source.load_messages(message_ids)
    writer_model = (
        diary.model_used.strip()
        if diary.model_used and diary.model_used.strip()
        else "unknown"
    )
    writer_host = (
        diary.writer_host.strip()
        if diary.writer_host and diary.writer_host.strip()
        else "unknown"
    )
    writer_runtime = (
        diary.writer_runtime.strip()
        if diary.writer_runtime and diary.writer_runtime.strip()
        else "unknown"
    )
    writer_family = derive_writer_family(writer_model, writer_runtime)

    compiled: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, raw_candidate in enumerate(raw_candidates):
        path = f"$.candidates[{index}]"
        if not isinstance(raw_candidate, dict):
            raise CompileError("invalid_type", path, "candidate must be an object")
        _expect_exact_keys(raw_candidate, CANDIDATE_KEYS, path)

        candidate_id = _expect_uuid(raw_candidate["id"], f"{path}.id")
        if candidate_id in seen_ids:
            raise CompileError("duplicate_candidate_id", f"{path}.id")
        seen_ids.add(candidate_id)
        lineage_id = _expect_uuid(raw_candidate["lineage_id"], f"{path}.lineage_id")
        subject_kind = _expect_enum(
            raw_candidate["subject_kind"], SUBJECT_KINDS, f"{path}.subject_kind"
        )
        epistemic_kind = _expect_enum(
            raw_candidate["epistemic_kind"],
            EPISTEMIC_KINDS,
            f"{path}.epistemic_kind",
        )
        statement = _expect_string(raw_candidate["statement"], f"{path}.statement")
        if contains_reflection_frame(statement):
            raise CompileError("retrieval_frame_inadmissible", f"{path}.statement")
        if len(statement) > MAX_STATEMENT_CHARS:
            raise CompileError(
                "statement_too_long",
                f"{path}.statement",
                f"{len(statement)} exceeds {MAX_STATEMENT_CHARS}",
            )
        requested_confidence = _expect_confidence(
            raw_candidate["confidence"], f"{path}.confidence"
        )
        valid_from, valid_from_dt = _expect_timestamp(
            raw_candidate["valid_from"], f"{path}.valid_from"
        )
        raw_valid_to = raw_candidate["valid_to"]
        if raw_valid_to is None:
            valid_to = None
        else:
            valid_to, valid_to_dt = _expect_timestamp(
                raw_valid_to, f"{path}.valid_to"
            )
            if valid_to_dt <= valid_from_dt:
                raise CompileError("invalid_validity_window", f"{path}.valid_to")
        grounding_status = _expect_enum(
            raw_candidate["grounding_status"],
            GROUNDING_STATUSES,
            f"{path}.grounding_status",
        )
        evidence, independent_count, duplicate_content_hashes = _validate_evidence(
            raw_candidate["evidence"],
            path=f"{path}.evidence",
            diary_conv_ids=diary_conv_ids,
            provenance_conv_ids=provenance_conv_ids,
            messages=messages,
        )
        if grounding_status == "supported" and not evidence:
            raise CompileError("supported_requires_evidence", f"{path}.evidence")

        ceiling = _confidence_ceiling(grounding_status, independent_count)
        confidence = min(requested_confidence, ceiling)
        compiled.append(
            {
                "id": candidate_id,
                "entry_date": cli_date.isoformat(),
                "writer_family": writer_family,
                "writer_model": writer_model,
                "writer_runtime": writer_runtime,
                "writer_host": writer_host,
                "writer_codename": None,
                "subject_kind": subject_kind,
                "epistemic_kind": epistemic_kind,
                "statement": statement,
                "confidence": _json_number(confidence),
                "lineage_id": lineage_id,
                "valid_from": valid_from,
                "valid_to": valid_to,
                "state": "active",
                "superseded_by": None,
                "grounding_status": grounding_status,
                "evidence_digest": _evidence_digest(evidence) if evidence else None,
                "independent_evidence_count": independent_count,
                "duplicate_content_hashes": duplicate_content_hashes,
                "evidence": evidence,
            }
        )

    compiled.sort(key=lambda item: item["id"])
    artifact = {
        "schema_version": SCHEMA_VERSION,
        "compiler_version": COMPILER_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
        "writer_family_mapping_version": WRITER_FAMILY_MAPPING_VERSION,
        "entry_date": cli_date.isoformat(),
        "candidates": compiled,
        "dry_run": True,
        "database_writes": 0,
        "validation_errors": [],
    }
    output = canonical_json_bytes(artifact)
    if len(output) > MAX_OUTPUT_BYTES:
        raise CompileError(
            "canonical_output_too_large",
            "$",
            f"{len(output)} bytes exceeds {MAX_OUTPUT_BYTES}",
        )
    return output


class CursorReflectionSource:
    """Read-only PostgreSQL adapter for the compiler protocol."""

    def __init__(self, cursor) -> None:
        self.cursor = cursor

    def schema_available(self) -> bool:
        return reflection_gates.schema_capability_probe(self.cursor)

    def flag_enabled(self, flag_name: str) -> bool | None:
        self.cursor.execute(
            "SELECT enabled FROM personal.feature_flags WHERE flag_name = %s",
            (flag_name,),
        )
        row = self.cursor.fetchone()
        return None if row is None else row[0]

    def load_diary(self, entry_date: date) -> DiaryRow | None:
        self.cursor.execute(
            """
            SELECT entry_date, model_used, writer_host, writer_runtime,
                   source_conv_ids, source_provenance
              FROM personal.diary
             WHERE entry_date = %s
            """,
            (entry_date,),
        )
        row = self.cursor.fetchone()
        if row is None:
            return None
        provenance = row[5]
        if isinstance(provenance, str):
            try:
                provenance = json.loads(provenance)
            except json.JSONDecodeError as exc:
                raise CompileError(
                    "malformed_source_provenance", "diary.source_provenance"
                ) from exc
        if not isinstance(provenance, list):
            raise CompileError(
                "malformed_source_provenance", "diary.source_provenance"
            )
        return DiaryRow(
            entry_date=row[0],
            model_used=row[1],
            writer_host=row[2],
            writer_runtime=row[3],
            source_conv_ids=tuple(row[4] or ()),
            source_provenance=tuple(provenance),
        )

    def load_messages(self, message_ids: Sequence[int]) -> Mapping[int, MessageRow]:
        if not message_ids:
            return {}
        self.cursor.execute(
            """
            SELECT id, conv_id, role, content, seq
              FROM personal.messages
             WHERE id = ANY(%s)
            """,
            (list(message_ids),),
        )
        return {
            row[0]: MessageRow(
                id=row[0], conv_id=row[1], role=row[2], content=row[3], seq=row[4]
            )
            for row in self.cursor.fetchall()
        }
