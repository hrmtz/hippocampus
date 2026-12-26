"""Human-reviewed diary-reflection import gate (gh #125, Slice 2b).

This module owns the ONLY initial path from a validated Slice 2 dry-run
artifact into ``personal.diary_reflections``.  Compiler or model output is
never sufficient write authority by itself: an operator must independently
confirm the artifact digest, the target database identity, and the diary
entry date, and the store gate must be explicitly enabled.

Structure (kept deliberately layered so the fail-closed decisions are
provable without a database):

    validate_artifact()      pure   — artifact shape, versions, dry-run marker,
                                      digest/date confirmation, kill switches
    recompile_artifact()     read   — repeats the FULL §7.3 validation against
                                      live diary/message rows and requires a
                                      byte-identical artifact
    row_set_digest()         pure   — stable digest of the exact row set, also
                                      recomputable from stored rows
    execute_import()         write   — one transaction: rows + evidence + receipt
    execute_rollback()       write   — one transaction: receipt-bound deletion

Rollback is reversible (gh #172).  Reflections are the agent's regenerable
impressions, not irreplaceable records, so the receipt lifecycle allows
``imported -> rolled_back -> imported``: re-importing the same artifact
restores exactly the row set the retained receipt already names.

Every mutating statement in this module targets one of ALLOWED_WRITE_TABLES.
No fact, fact-decision, ghost, diary, or source-message write exists here.
"""

from __future__ import annotations

import hashlib
import json
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Mapping, Sequence

from . import reflection_compiler as compiler
from . import reflection_gates
from .maintenance import assert_not_frozen

IMPORTER_VERSION = "diary-reflection-importer-v1"
ROW_SET_DIGEST_VERSION = "reflection-row-set-v1"

# The import gate is authorized by the store component (design §7.6).
GATE_COMPONENT = "store"

MAX_ARTIFACT_BYTES = compiler.MAX_OUTPUT_BYTES

# Structural allowlist. Asserted by the offline suite against this module's
# own source text, so a future edit that reaches for another table fails a
# test rather than shipping.
ALLOWED_WRITE_TABLES = frozenset(
    {
        "personal.diary_reflections",
        "personal.diary_reflection_evidence",
        "personal.diary_reflection_import_receipts",
    }
)

ARTIFACT_KEYS = frozenset(
    {
        "schema_version",
        "compiler_version",
        "normalization_version",
        "writer_family_mapping_version",
        "entry_date",
        "candidates",
        "dry_run",
        "database_writes",
        "validation_errors",
    }
)

ARTIFACT_CANDIDATE_KEYS = frozenset(
    {
        "id",
        "entry_date",
        "writer_family",
        "writer_model",
        "writer_runtime",
        "writer_host",
        "writer_codename",
        "subject_kind",
        "epistemic_kind",
        "statement",
        "confidence",
        "lineage_id",
        "valid_from",
        "valid_to",
        "state",
        "superseded_by",
        "grounding_status",
        "evidence_digest",
        "independent_evidence_count",
        "duplicate_content_hashes",
        "evidence",
    }
)

ARTIFACT_EVIDENCE_KEYS = frozenset(
    {
        "conv_id",
        "message_id",
        "message_seq",
        "evidence_kind",
        "excerpt",
        "excerpt_hash",
        "content_hash",
    }
)

# Keys fed back into the compiler as the reconstructed input bundle.
_BUNDLE_CANDIDATE_KEYS = (
    "id",
    "lineage_id",
    "subject_kind",
    "epistemic_kind",
    "statement",
    "confidence",
    "valid_from",
    "valid_to",
    "grounding_status",
)
_BUNDLE_EVIDENCE_KEYS = (
    "conv_id",
    "message_id",
    "message_seq",
    "evidence_kind",
    "excerpt",
)


class ImportRefusal(Exception):
    """One stable fail-closed importer refusal.

    The message never carries a DSN, a password, statement text, or excerpt
    text: refusals are printed by an operator CLI and end up in terminal
    scrollback and receipts.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)

    def as_dict(self) -> dict[str, str]:
        result = {"error": self.code}
        if self.detail:
            result["detail"] = self.detail
        return result


@dataclass(frozen=True)
class ImportPlan:
    """A validated artifact plus the operator's confirmed coordinates."""

    artifact_digest: str
    entry_date: date
    artifact_bytes: bytes
    bundle: Mapping[str, Any]
    candidate_count: int


# ---------------------------------------------------------------------------
# Database identity
# ---------------------------------------------------------------------------

def format_identity(host: str, port: int | str, dbname: str) -> str:
    """The stable ``host:port/dbname`` identity an operator confirms."""
    return f"{host}:{port}/{dbname}"


def dsn_identity(dsn: str) -> str:
    """Derive the confirmable identity from a DSN without connecting."""
    parts = urllib.parse.urlsplit(dsn)
    if parts.scheme not in ("postgresql", "postgres"):
        raise ImportRefusal("unsupported_dsn_scheme", parts.scheme or "<none>")
    dbname = urllib.parse.unquote(parts.path.lstrip("/"))
    if not dbname:
        raise ImportRefusal("dsn_names_no_database")
    return format_identity(parts.hostname or "local", parts.port or 5432, dbname)


def session_identity(conn, cursor) -> str:
    """Identity as the OPEN SESSION sees it.

    The DSN is what the operator typed; this is where the transaction actually
    landed.  Both must match the confirmation value, so a query-parameter
    override or a libpq environment variable cannot redirect a confirmed
    import onto a different database.
    """
    cursor.execute("SELECT current_database()")
    row = cursor.fetchone()
    if not row or not row[0]:
        raise ImportRefusal("session_database_unknown")
    info = getattr(conn, "info", None)
    host = (getattr(info, "host", "") or "").strip() or "local"
    port = str(getattr(info, "port", "") or "").strip() or "5432"
    return format_identity(host, port, row[0])


def assert_confirmed_database(conn, cursor, dsn: str, confirmed: str) -> str:
    """Refuse unless the DSN and the live session both match ``confirmed``."""
    if not confirmed or not confirmed.strip():
        raise ImportRefusal("database_confirmation_required")
    confirmed = confirmed.strip()
    from_dsn = dsn_identity(dsn)
    if from_dsn != confirmed:
        raise ImportRefusal(
            "database_identity_mismatch",
            f"confirmed {confirmed!r} but the DSN names {from_dsn!r}",
        )
    live = session_identity(conn, cursor)
    if live != confirmed:
        raise ImportRefusal(
            "database_identity_mismatch",
            f"confirmed {confirmed!r} but the session is on {live!r}",
        )
    return live


# ---------------------------------------------------------------------------
# Artifact validation (pure)
# ---------------------------------------------------------------------------

def artifact_digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _expect_exact_keys(
    value: Mapping[str, Any], expected: frozenset[str], path: str
) -> None:
    actual = frozenset(value)
    unknown = sorted(actual - expected)
    missing = sorted(expected - actual)
    if unknown:
        raise ImportRefusal("artifact_unknown_key", f"{path}: {','.join(unknown)}")
    if missing:
        raise ImportRefusal("artifact_missing_key", f"{path}: {','.join(missing)}")


def _parse(raw: bytes, *, decimals: bool) -> Any:
    kwargs: dict[str, Any] = {"object_pairs_hook": _no_duplicate_keys}
    if decimals:
        kwargs["parse_float"] = Decimal
    try:
        return json.loads(raw.decode("utf-8"), **kwargs)
    except UnicodeDecodeError as exc:
        raise ImportRefusal("artifact_invalid_utf8") from exc
    except ImportRefusal:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise ImportRefusal("artifact_invalid_json", type(exc).__name__) from exc


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ImportRefusal("artifact_duplicate_json_key", key)
        result[key] = value
    return result


def assert_env_gate_clear(environ: Mapping[str, str] | None = None) -> None:
    """Refuse before ANY database work when a kill switch is set.

    Called by both the import and the rollback entry points so a disabled
    deployment never opens a connection. No argument bypasses this.
    """
    env = dict(environ) if environ is not None else None
    if reflection_gates.env_killswitch_active(GATE_COMPONENT, env):
        raise ImportRefusal("store_disabled_by_environment")


def parse_artifact_date(value: str, flag: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ImportRefusal("invalid_date", flag) from exc
    if parsed.isoformat() != value:
        raise ImportRefusal("invalid_date", flag)
    return parsed


def read_artifact_file(path) -> bytes:
    """Read at most one byte past the allowed size; never slurp a huge file."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_ARTIFACT_BYTES + 1)
    except OSError as exc:
        raise ImportRefusal("artifact_read_failed", type(exc).__name__) from exc
    if len(raw) > MAX_ARTIFACT_BYTES:
        raise ImportRefusal(
            "artifact_too_large", f"exceeds {MAX_ARTIFACT_BYTES} bytes"
        )
    if not raw:
        raise ImportRefusal("artifact_empty")
    return raw


def _reconstruct_bundle(artifact: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild the compiler INPUT bundle from the artifact.

    Recompiling this bundle must reproduce the artifact byte for byte.  The
    compiler clamps confidence to a ceiling derived from evidence, so feeding
    back the already-clamped value is a fixed point while a weakened evidence
    set lowers the ceiling and breaks the equality.
    """
    candidates = []
    for candidate in artifact["candidates"]:
        rebuilt = {key: candidate[key] for key in _BUNDLE_CANDIDATE_KEYS}
        rebuilt["evidence"] = [
            {key: item[key] for key in _BUNDLE_EVIDENCE_KEYS}
            for item in candidate["evidence"]
        ]
        candidates.append(rebuilt)
    return {
        "schema_version": compiler.SCHEMA_VERSION,
        "entry_date": artifact["entry_date"],
        "candidates": candidates,
    }


def validate_artifact(
    raw: bytes,
    *,
    confirm_digest: str,
    confirm_date: str,
    environ: Mapping[str, str] | None = None,
) -> ImportPlan:
    """Validate a canonical Slice 2 artifact and the operator's confirmations.

    Fails closed BEFORE any database work: the environment kill switches are
    checked here, so a disabled deployment refuses without opening a
    connection.  No ``--force`` bypass exists (design §3 I9).
    """
    assert_env_gate_clear(environ)

    if len(raw) > MAX_ARTIFACT_BYTES:
        raise ImportRefusal("artifact_too_large", f"{len(raw)} bytes")

    digest = artifact_digest(raw)
    confirmed_digest = (confirm_digest or "").strip().lower()
    if not confirmed_digest:
        raise ImportRefusal("digest_confirmation_required")
    if len(confirmed_digest) != 64 or any(
        char not in "0123456789abcdef" for char in confirmed_digest
    ):
        raise ImportRefusal("invalid_digest_confirmation")
    if confirmed_digest != digest:
        # Report only the ACTUAL digest; the operator compares by eye.
        raise ImportRefusal("artifact_digest_mismatch", f"actual {digest}")

    artifact = _parse(raw, decimals=False)
    if not isinstance(artifact, dict):
        raise ImportRefusal("artifact_invalid_type", "expected object")
    _expect_exact_keys(artifact, ARTIFACT_KEYS, "$")

    # Byte-level canonicality: a canonical artifact must survive a
    # parse/re-serialize round trip unchanged.  Re-indented, re-ordered, or
    # hand-edited JSON is refused even when every field is individually legal.
    if compiler.canonical_json_bytes(artifact) != raw:
        raise ImportRefusal("artifact_not_canonical")

    for key, expected in (
        ("schema_version", compiler.SCHEMA_VERSION),
        ("compiler_version", compiler.COMPILER_VERSION),
        ("normalization_version", compiler.NORMALIZATION_VERSION),
        ("writer_family_mapping_version", compiler.WRITER_FAMILY_MAPPING_VERSION),
    ):
        actual = artifact[key]
        if isinstance(actual, bool) or actual != expected:
            raise ImportRefusal(
                f"artifact_{key}_mismatch", f"expected {expected!r}"
            )

    # The dry-run markers are the proof that this artifact came out of a
    # read-only compilation. Anything else is not an importable artifact.
    if artifact["dry_run"] is not True:
        raise ImportRefusal("artifact_not_dry_run")
    if isinstance(artifact["database_writes"], bool) or (
        artifact["database_writes"] != 0
    ):
        raise ImportRefusal("artifact_reports_database_writes")
    if artifact["validation_errors"] != []:
        raise ImportRefusal("artifact_has_validation_errors")

    entry_date_text = artifact["entry_date"]
    if not isinstance(entry_date_text, str):
        raise ImportRefusal("artifact_invalid_type", "$.entry_date")
    entry_date = parse_artifact_date(entry_date_text, "$.entry_date")

    confirmed_date = (confirm_date or "").strip()
    if not confirmed_date:
        raise ImportRefusal("date_confirmation_required")
    if parse_artifact_date(confirmed_date, "--confirm-date") != entry_date:
        raise ImportRefusal(
            "entry_date_mismatch", f"artifact carries {entry_date.isoformat()}"
        )

    candidates = artifact["candidates"]
    if not isinstance(candidates, list) or not candidates:
        raise ImportRefusal("artifact_empty_candidates")
    if len(candidates) > compiler.MAX_CANDIDATES:
        raise ImportRefusal(
            "artifact_too_many_candidates",
            f"{len(candidates)} exceeds {compiler.MAX_CANDIDATES}",
        )
    for index, candidate in enumerate(candidates):
        path = f"$.candidates[{index}]"
        if not isinstance(candidate, dict):
            raise ImportRefusal("artifact_invalid_type", path)
        _expect_exact_keys(candidate, ARTIFACT_CANDIDATE_KEYS, path)
        if candidate["entry_date"] != entry_date_text:
            raise ImportRefusal("candidate_entry_date_mismatch", path)
        evidence = candidate["evidence"]
        if not isinstance(evidence, list):
            raise ImportRefusal("artifact_invalid_type", f"{path}.evidence")
        if len(evidence) > compiler.MAX_EVIDENCE_PER_CANDIDATE:
            raise ImportRefusal("artifact_too_many_evidence", path)
        for item_index, item in enumerate(evidence):
            item_path = f"{path}.evidence[{item_index}]"
            if not isinstance(item, dict):
                raise ImportRefusal("artifact_invalid_type", item_path)
            _expect_exact_keys(item, ARTIFACT_EVIDENCE_KEYS, item_path)

    # Reparse with Decimal floats: the compiler's confidence validator is
    # exact-decimal and rejects binary floats outright.
    decimal_artifact = _parse(raw, decimals=True)
    return ImportPlan(
        artifact_digest=digest,
        entry_date=entry_date,
        artifact_bytes=raw,
        bundle=_reconstruct_bundle(decimal_artifact),
        candidate_count=len(candidates),
    )


def recompile_artifact(
    plan: ImportPlan,
    *,
    source: compiler.ReflectionSource,
    environ: Mapping[str, str] | None = None,
) -> list[Mapping[str, Any]]:
    """Repeat the complete §7.3 validation against live rows.

    Runs INSIDE the write transaction.  Reloads the diary row and every
    referenced message, revalidates identity, provenance, roles, excerpts,
    hashes, confidence ceilings and the evidence digest, and requires the
    recompiled artifact to be byte-identical to the confirmed one.  A stale or
    mutated source therefore refuses rather than importing a row whose
    evidence no longer supports it.
    """
    try:
        recompiled = compiler.compile_bundle(
            plan.bundle,
            cli_date=plan.entry_date,
            source=source,
            environ=environ,
            gate_component=GATE_COMPONENT,
        )
    except compiler.CompileError as exc:
        raise ImportRefusal("revalidation_failed", exc.code) from exc
    if recompiled != plan.artifact_bytes:
        raise ImportRefusal(
            "revalidation_artifact_drift",
            "recompiled artifact does not match the confirmed digest",
        )
    return list(_parse(recompiled, decimals=False)["candidates"])


# ---------------------------------------------------------------------------
# Row-set digest
# ---------------------------------------------------------------------------

def _confidence_text(value: Any) -> str:
    """Render confidence exactly as NUMERIC(4,3) stores it."""
    return f"{Decimal(str(value)):.3f}"


def _timestamp_text(value: Any) -> str | None:
    """Render a timestamp in the compiler's canonical UTC ``...Z`` form."""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.astimezone(timezone.utc)
        return moment.isoformat().replace("+00:00", "Z")
    return str(value)


def row_set_digest(rows: Sequence[Mapping[str, Any]]) -> str:
    """Digest the exact row set, recomputable from artifact OR stored rows.

    Only fields that survive into storage participate: excerpt text is never
    stored, so evidence contributes its hashes.  This is what binds a receipt
    to the rows it created, and what a rollback revalidates before deleting.
    """
    tuples = []
    for row in rows:
        evidence = [
            [
                item["conv_id"],
                int(item["message_id"]),
                int(item["message_seq"]),
                item["evidence_kind"],
                item["excerpt_hash"],
                item["content_hash"],
            ]
            for item in row["evidence"]
        ]
        evidence.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))
        tuples.append(
            [
                str(row["id"]),
                str(row["entry_date"]),
                row["writer_family"],
                row["writer_model"],
                row["writer_runtime"],
                row["writer_host"],
                row["writer_codename"],
                row["subject_kind"],
                row["epistemic_kind"],
                row["statement"],
                _confidence_text(row["confidence"]),
                str(row["lineage_id"]),
                _timestamp_text(row["valid_from"]),
                _timestamp_text(row["valid_to"]),
                row["state"],
                None if row["superseded_by"] is None else str(row["superseded_by"]),
                row["grounding_status"],
                row["evidence_digest"],
                evidence,
            ]
        )
    tuples.sort(key=lambda item: item[0])
    payload = {"version": ROW_SET_DIGEST_VERSION, "rows": tuples}
    return hashlib.sha256(compiler.canonical_json_bytes(payload)).hexdigest()


# ---------------------------------------------------------------------------
# Transactional write paths
# ---------------------------------------------------------------------------

def load_receipt(cursor, digest: str) -> dict[str, Any] | None:
    """Read a receipt FOR UPDATE so concurrent imports serialize on it."""
    # reflection_ids is cast to text[] because psycopg2 has no array
    # typecaster for an unregistered uuid OID: without the cast the driver
    # hands back the raw '{a,b}' array literal, which silently iterates as
    # individual characters.
    cursor.execute(
        """
        SELECT artifact_digest, normalization_version, entry_date,
               reflection_ids::text[], reflection_count, row_set_digest,
               importer_version, state
          FROM personal.diary_reflection_import_receipts
         WHERE artifact_digest = %s
           FOR UPDATE
        """,
        (digest,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    reflection_ids = row[3]
    if not isinstance(reflection_ids, (list, tuple)):
        raise ImportRefusal("receipt_reflection_ids_unreadable")
    return {
        "artifact_digest": row[0],
        "normalization_version": row[1],
        "entry_date": row[2],
        "reflection_ids": [str(value) for value in reflection_ids],
        "reflection_count": row[4],
        "row_set_digest": row[5],
        "importer_version": row[6],
        "state": row[7],
    }


def load_stored_rows(cursor, reflection_ids: Sequence[str]) -> list[dict[str, Any]]:
    """Reload stored rows in the shape ``row_set_digest`` consumes."""
    if not reflection_ids:
        return []
    cursor.execute(
        """
        SELECT id::text, entry_date, writer_family, writer_model,
               writer_runtime, writer_host, writer_codename, subject_kind,
               epistemic_kind, statement, confidence, lineage_id::text,
               valid_from, valid_to, state, superseded_by::text,
               grounding_status, evidence_digest
          FROM personal.diary_reflections
         WHERE id = ANY(%s::uuid[])
        """,
        (list(reflection_ids),),
    )
    rows = {}
    for record in cursor.fetchall():
        rows[str(record[0])] = {
            "id": str(record[0]),
            "entry_date": record[1].isoformat(),
            "writer_family": record[2],
            "writer_model": record[3],
            "writer_runtime": record[4],
            "writer_host": record[5],
            "writer_codename": record[6],
            "subject_kind": record[7],
            "epistemic_kind": record[8],
            "statement": record[9],
            "confidence": record[10],
            "lineage_id": str(record[11]),
            "valid_from": record[12],
            "valid_to": record[13],
            "state": record[14],
            "superseded_by": record[15],
            "grounding_status": record[16],
            "evidence_digest": record[17],
            "evidence": [],
        }
    cursor.execute(
        """
        SELECT reflection_id::text, conv_id, message_id, message_seq,
               evidence_kind, excerpt_hash, content_hash
          FROM personal.diary_reflection_evidence
         WHERE reflection_id = ANY(%s::uuid[])
        """,
        (list(reflection_ids),),
    )
    for record in cursor.fetchall():
        holder = rows.get(str(record[0]))
        if holder is None:
            raise ImportRefusal("orphan_evidence_row")
        holder["evidence"].append(
            {
                "conv_id": record[1],
                "message_id": record[2],
                "message_seq": record[3],
                "evidence_kind": record[4],
                "excerpt_hash": record[5],
                "content_hash": record[6],
            }
        )
    missing = [rid for rid in reflection_ids if rid not in rows]
    if missing:
        raise ImportRefusal("receipt_rows_missing", f"{len(missing)} of "
                            f"{len(reflection_ids)}")
    return [rows[rid] for rid in reflection_ids]


def assert_store_enabled(cursor, environ: Mapping[str, str] | None = None) -> None:
    """The complete I9 store gate. No ``--force`` argument reaches this."""
    env = dict(environ) if environ is not None else None
    if reflection_gates.env_killswitch_active(GATE_COMPONENT, env):
        raise ImportRefusal("store_disabled_by_environment")
    if not reflection_gates.schema_capability_probe(cursor):
        raise ImportRefusal("reflection_schema_unavailable")

    def flag_reader(flag_name: str):
        cursor.execute(
            "SELECT enabled FROM personal.feature_flags WHERE flag_name = %s",
            (flag_name,),
        )
        row = cursor.fetchone()
        return None if row is None else row[0]

    if not reflection_gates.component_enabled(GATE_COMPONENT, flag_reader, env):
        raise ImportRefusal("store_disabled")


def _insert_rows(cursor, candidates: Sequence[Mapping[str, Any]]) -> int:
    """Write every reflection row and its evidence; return the evidence count.

    Shared by a first import and by a re-import after rollback, so the two
    paths cannot drift into writing different columns.  Both callers have
    already proved the candidates recompile to the confirmed artifact.
    """
    evidence_written = 0
    for candidate in candidates:
        cursor.execute(
            """
            INSERT INTO personal.diary_reflections (
                id, entry_date, writer_family, writer_model, writer_runtime,
                writer_host, writer_codename, subject_kind, epistemic_kind,
                statement, confidence, lineage_id, valid_from, valid_to,
                state, superseded_by, grounding_status, evidence_digest
            ) VALUES (
                %s::uuid, %s::date, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s::numeric, %s::uuid, %s::timestamptz, %s::timestamptz,
                %s, %s::uuid, %s, %s
            )
            """,
            (
                candidate["id"],
                candidate["entry_date"],
                candidate["writer_family"],
                candidate["writer_model"],
                candidate["writer_runtime"],
                candidate["writer_host"],
                candidate["writer_codename"],
                candidate["subject_kind"],
                candidate["epistemic_kind"],
                candidate["statement"],
                _confidence_text(candidate["confidence"]),
                candidate["lineage_id"],
                candidate["valid_from"],
                candidate["valid_to"],
                candidate["state"],
                candidate["superseded_by"],
                candidate["grounding_status"],
                candidate["evidence_digest"],
            ),
        )
        for item in candidate["evidence"]:
            cursor.execute(
                """
                INSERT INTO personal.diary_reflection_evidence (
                    reflection_id, conv_id, message_id, message_seq,
                    evidence_kind, excerpt_hash, content_hash
                ) VALUES (%s::uuid, %s, %s, %s, %s, %s, %s)
                """,
                (
                    candidate["id"],
                    item["conv_id"],
                    item["message_id"],
                    item["message_seq"],
                    item["evidence_kind"],
                    item["excerpt_hash"],
                    item["content_hash"],
                ),
            )
            evidence_written += 1
    return evidence_written


def execute_import(
    conn,
    cursor,
    plan: ImportPlan,
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Insert every reflection row, its evidence, and the receipt.

    Three outcomes, all digest-bound: a first `imported`, an idempotent
    `already_imported` no-op, and a `reimported` restore of a row set a
    previous rollback deleted (gh #172).

    Caller owns the transaction: this either completes fully or raises, and
    the caller rolls back.  There is no partial-import path.

    Routed through the shared maintenance barrier: an import must not land
    while a migration holds writes frozen.
    """
    assert_not_frozen(conn)
    digest = row_set_digest(candidates)
    reflection_ids = sorted(str(candidate["id"]) for candidate in candidates)

    existing = load_receipt(cursor, plan.artifact_digest)
    if existing is not None:
        # Digest binding is checked in BOTH lifecycle states: one artifact
        # digest names exactly one row set, whether or not that row set is
        # currently stored.  A rolled-back receipt is still the authoritative
        # record of what this digest may write.
        if (
            existing["row_set_digest"] != digest
            or sorted(existing["reflection_ids"]) != reflection_ids
        ):
            raise ImportRefusal(
                "receipt_row_set_mismatch",
                "this digest is already recorded with a different row set",
            )
        if existing["state"] == "imported":
            stored = load_stored_rows(cursor, existing["reflection_ids"])
            if row_set_digest(stored) != digest:
                raise ImportRefusal(
                    "stored_rows_drifted",
                    "previously imported rows no longer match the receipt",
                )
            return {
                "outcome": "already_imported",
                "artifact_digest": plan.artifact_digest,
                "entry_date": plan.entry_date.isoformat(),
                "reflection_count": existing["reflection_count"],
                "reflection_ids": existing["reflection_ids"],
                "row_set_digest": existing["row_set_digest"],
                "importer_version": existing["importer_version"],
                "normalization_version": existing["normalization_version"],
                "rows_written": 0,
                "evidence_written": 0,
            }

        # Rolled back: the rows were deleted and the receipt kept.  Rewrite
        # exactly the row set the receipt already names and return the receipt
        # to `imported`.  An id that reappeared under other authority while the
        # receipt was rolled back collides on the primary key and fails the
        # whole transaction closed, exactly as a first import would.
        evidence_written = _insert_rows(cursor, candidates)
        cursor.execute(
            """
            UPDATE personal.diary_reflection_import_receipts
               SET state = 'imported',
                   rolled_back_at = NULL,
                   imported_at = now(),
                   importer_version = %s
             WHERE artifact_digest = %s AND state = 'rolled_back'
            """,
            (IMPORTER_VERSION, plan.artifact_digest),
        )
        if cursor.rowcount != 1:
            raise ImportRefusal("receipt_transition_failed")
        return {
            "outcome": "reimported",
            "artifact_digest": plan.artifact_digest,
            "entry_date": plan.entry_date.isoformat(),
            "reflection_count": existing["reflection_count"],
            "reflection_ids": existing["reflection_ids"],
            "row_set_digest": existing["row_set_digest"],
            "importer_version": IMPORTER_VERSION,
            "normalization_version": existing["normalization_version"],
            "rows_written": len(reflection_ids),
            "evidence_written": evidence_written,
        }

    evidence_written = _insert_rows(cursor, candidates)

    cursor.execute(
        """
        INSERT INTO personal.diary_reflection_import_receipts (
            artifact_digest, normalization_version, entry_date,
            reflection_ids, reflection_count, row_set_digest,
            importer_version, state
        ) VALUES (%s, %s, %s::date, %s::uuid[], %s, %s, %s, 'imported')
        """,
        (
            plan.artifact_digest,
            compiler.NORMALIZATION_VERSION,
            plan.entry_date.isoformat(),
            reflection_ids,
            len(reflection_ids),
            digest,
            IMPORTER_VERSION,
        ),
    )

    return {
        "outcome": "imported",
        "artifact_digest": plan.artifact_digest,
        "entry_date": plan.entry_date.isoformat(),
        "reflection_count": len(reflection_ids),
        "reflection_ids": reflection_ids,
        "row_set_digest": digest,
        "importer_version": IMPORTER_VERSION,
        "normalization_version": compiler.NORMALIZATION_VERSION,
        "rows_written": len(reflection_ids),
        "evidence_written": evidence_written,
    }


def execute_rollback(
    conn,
    cursor,
    digest: str,
    *,
    entry_date: date,
) -> dict[str, Any]:
    """Delete exactly the receipt-bound rows and mark the receipt.

    Revalidates the stored row set against the receipt digest first, so a
    rollback never deletes rows that drifted away from what it recorded.
    Evidence is removed by the schema's ON DELETE CASCADE; nothing else is
    touched.  Routed through the shared maintenance barrier.

    The receipt is retained rather than deleted, so the exact imported ids stay
    auditable AND re-importing the same artifact can restore precisely that row
    set (gh #172).  Rollback is a reversible correction, not a one-way door.
    """
    assert_not_frozen(conn)
    receipt = load_receipt(cursor, digest)
    if receipt is None:
        raise ImportRefusal("receipt_not_found")
    if receipt["state"] == "rolled_back":
        return {
            "outcome": "already_rolled_back",
            "artifact_digest": digest,
            "entry_date": receipt["entry_date"].isoformat(),
            "reflection_count": receipt["reflection_count"],
            "reflection_ids": receipt["reflection_ids"],
            "row_set_digest": receipt["row_set_digest"],
            "rows_deleted": 0,
        }
    if receipt["entry_date"] != entry_date:
        raise ImportRefusal(
            "entry_date_mismatch",
            f"receipt carries {receipt['entry_date'].isoformat()}",
        )

    stored = load_stored_rows(cursor, receipt["reflection_ids"])
    if row_set_digest(stored) != receipt["row_set_digest"]:
        raise ImportRefusal(
            "stored_rows_drifted",
            "rows no longer match the receipt; refusing to delete",
        )

    cursor.execute(
        "DELETE FROM personal.diary_reflections WHERE id = ANY(%s::uuid[])",
        (receipt["reflection_ids"],),
    )
    deleted = cursor.rowcount
    if deleted != receipt["reflection_count"]:
        raise ImportRefusal(
            "rollback_row_count_mismatch",
            f"deleted {deleted} of {receipt['reflection_count']}",
        )

    cursor.execute(
        """
        UPDATE personal.diary_reflection_import_receipts
           SET state = 'rolled_back', rolled_back_at = now()
         WHERE artifact_digest = %s AND state = 'imported'
        """,
        (digest,),
    )
    if cursor.rowcount != 1:
        raise ImportRefusal("receipt_transition_failed")

    return {
        "outcome": "rolled_back",
        "artifact_digest": digest,
        "entry_date": receipt["entry_date"].isoformat(),
        "reflection_count": receipt["reflection_count"],
        "reflection_ids": receipt["reflection_ids"],
        "row_set_digest": receipt["row_set_digest"],
        "rows_deleted": deleted,
    }
