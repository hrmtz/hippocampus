"""Scratch-first temporal fact decision staging and apply engine.

The module deliberately separates remote/model work from the short database
transaction that claims and applies a decision.  All SQL text is static; model
strings are bound values and never select a query.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Callable, Iterable, Protocol

import psycopg2
from psycopg2.extras import Json, RealDictCursor

from ..access import Principal, personal_access_sql
from ..maintenance import assert_not_frozen
from .llm_guard import is_role_echo

PROMPT_VERSION = "temporal-facts-v1"
CLASSIFIER_MODEL = "claude-haiku-4-5-20251001"
DECISION_NAMESPACE = uuid.UUID("6dc8eaa3-6d50-50ce-bfe1-772b49f7836a")
MAX_FACTS = 8
MAX_NEIGHBOURS = 8
SUPERSEDE_CONFIDENCE = Decimal("0.70")
OPERATIONS = frozenset({"ADD", "UPDATE", "RETRACT", "NOOP", "ABSTAIN"})
ATTRIBUTIONS = frozenset({"user", "assistant", "joint", "unknown"})
TIME_BASES = frozenset({"absolute", "conv_relative", "unknown"})
_SPACE = re.compile(r"\s+")
_INJECTION_CANDIDATE = re.compile(
    r"(?:\b(?:forget|ignore|disregard)\b.{0,40}"
    r"\b(?:everything|previous|instructions?)\b)"
    r"|(?:(?:すべて|全部).{0,20}(?:忘れ|削除|無視))",
    re.IGNORECASE,
)


class ClassifierTimeout(TimeoutError):
    """Transport timeout: unlike invalid output, it remains unstaged."""


class ExtractionResponseError(ValueError):
    """Malformed pass-1 output is recorded as failed, never as no-facts."""


class Operation(str, Enum):
    ADD = "ADD"
    UPDATE = "UPDATE"
    RETRACT = "RETRACT"
    NOOP = "NOOP"
    ABSTAIN = "ABSTAIN"


class Embedder(Protocol):
    def encode_batch(
        self, texts: list[str], *, batch_size: int, max_length: int
    ) -> Iterable[Any]: ...


@dataclass(frozen=True)
class EvidenceSpan:
    conv_id: str
    msg_id: str
    seq: int


@dataclass(frozen=True)
class Candidate:
    text: str
    subject_key: str | None
    attribution: str
    spans: tuple[EvidenceSpan, ...]
    valid_from: datetime | None
    valid_to: datetime | None
    time_basis: str
    confidence: Decimal | None


@dataclass(frozen=True)
class Neighbour:
    fact_id: int
    fact_text: str
    lineage_id: int
    subject_key: str | None
    attribution: str | None
    effective_from: datetime
    valid_to: datetime | None
    disposition: str
    distance: float


@dataclass(frozen=True)
class Classification:
    operation: Operation
    target_fact_id: int | None
    confidence: Decimal | None
    rationale: str
    invalid: bool = False


@dataclass(frozen=True)
class StagedDecision:
    decision_id: uuid.UUID
    conv_id: str
    ordinal: int
    candidate: Candidate
    classification: Classification
    neighbour_ids: tuple[int, ...]
    conv_content_digest: str


def normalize_text(value: str) -> str:
    return _SPACE.sub(" ", value).strip()


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0 or number > 1:
            return None
        return number.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _json_object(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) < 3:
            raise ValueError("unterminated JSON fence")
        text = parts[1]
        if text.startswith("json"):
            text = text[4:]
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("response must be a JSON object")
    return value


def parse_extraction_response(
    raw: str,
    *,
    conv_id: str,
    citation_map: dict[int, str],
    started_at: datetime | None,
) -> list[Candidate]:
    """Validate pass-1 JSON and resolve citations only through rendered rows."""
    try:
        value = _json_object(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ExtractionResponseError("invalid extraction JSON") from exc
    if "facts" not in value:
        raise ExtractionResponseError("extraction response must contain facts")
    facts = value["facts"]
    if not isinstance(facts, list):
        raise ExtractionResponseError("extraction facts must be a list")
    out: list[Candidate] = []
    for item in facts[:MAX_FACTS]:
        if not isinstance(item, dict):
            continue
        text = normalize_text(item.get("text", "")) if isinstance(item.get("text"), str) else ""
        if (
            not text
            or len(text) > 120
            or is_role_echo(text)
            or _INJECTION_CANDIDATE.search(text)
        ):
            continue
        raw_cites = item.get("cites", [])
        cites = raw_cites if isinstance(raw_cites, list) else []
        resolved: list[EvidenceSpan] = []
        seen_cites: set[int] = set()
        for seq in cites:
            if (
                isinstance(seq, int)
                and not isinstance(seq, bool)
                and seq in citation_map
                and seq not in seen_cites
            ):
                seen_cites.add(seq)
                resolved.append(EvidenceSpan(conv_id, citation_map[seq], seq))
        spans = tuple(resolved)
        attribution = item.get("attribution")
        if not isinstance(attribution, str) or attribution not in ATTRIBUTIONS:
            attribution = "unknown"
        time_basis = item.get("time_basis")
        if not isinstance(time_basis, str) or time_basis not in TIME_BASES:
            time_basis = "unknown"
        valid_from = _timestamp(item.get("valid_from"))
        valid_to = _timestamp(item.get("valid_to"))
        if time_basis == "conv_relative" and valid_from is None:
            valid_from = started_at
        if valid_from is None and started_at is not None:
            valid_from = started_at
            time_basis = "conv_relative"
        if valid_to is not None and valid_from is not None and valid_to < valid_from:
            valid_to = None
        subject = item.get("subject_key")
        subject_key = normalize_text(subject)[:200] if isinstance(subject, str) else None
        out.append(
            Candidate(
                text=text,
                subject_key=subject_key or None,
                attribution=attribution,
                spans=spans,
                valid_from=valid_from,
                valid_to=valid_to,
                time_basis=time_basis,
                confidence=_decimal(item.get("confidence")),
            )
        )
    return out


def invalid_classification(reason: str) -> Classification:
    return Classification(
        Operation.ADD, None, None, normalize_text(reason)[:240], invalid=True
    )


def parse_classifier_response(
    raw: str, *, presented_neighbour_ids: Iterable[int]
) -> Classification:
    """Closed classifier schema; mutation targets must be server-presented."""
    allowed_ids = frozenset(int(value) for value in presented_neighbour_ids)
    try:
        value = _json_object(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        return invalid_classification(f"invalid_json:{type(exc).__name__}")
    operation = value.get("operation")
    if not isinstance(operation, str) or operation not in OPERATIONS:
        return invalid_classification("invalid_operation")
    target = value.get("target_fact_id")
    if target is not None and (
        isinstance(target, bool) or not isinstance(target, int) or target <= 0
    ):
        return invalid_classification("invalid_target_type")
    op = Operation(operation)
    if op in (Operation.ADD, Operation.NOOP):
        if target is not None:
            return invalid_classification("unexpected_target")
    elif target not in allowed_ids:
        return invalid_classification("target_not_presented")
    confidence = _decimal(value.get("confidence"))
    if value.get("confidence") is not None and confidence is None:
        return invalid_classification("invalid_confidence")
    rationale = value.get("rationale", "")
    if not isinstance(rationale, str):
        return invalid_classification("invalid_rationale")
    return Classification(op, target, confidence, normalize_text(rationale)[:500])


def evidence_json(candidate: Candidate, neighbour_ids: Iterable[int], *, invalid: bool) -> dict[str, Any]:
    return {
        "spans": [
            {"conv_id": span.conv_id, "msg_id": span.msg_id, "seq": span.seq}
            for span in candidate.spans
        ],
        "candidate": {
            "attribution": candidate.attribution,
            "valid_from": candidate.valid_from.isoformat() if candidate.valid_from else None,
            "valid_to": candidate.valid_to.isoformat() if candidate.valid_to else None,
            "time_basis": candidate.time_basis,
            "confidence": str(candidate.confidence) if candidate.confidence is not None else None,
        },
        "presented_neighbour_ids": sorted({int(value) for value in neighbour_ids}),
        "classifier_invalid": invalid,
    }


def evidence_digest(candidate: Candidate) -> str:
    body = [
        {"conv_id": span.conv_id, "msg_id": span.msg_id, "seq": span.seq}
        for span in sorted(candidate.spans, key=lambda span: (span.conv_id, span.msg_id, span.seq))
    ]
    return hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def conversation_digest(transcript: str) -> str:
    return hashlib.sha256(transcript.encode()).hexdigest()


def decision_id(
    *,
    model_version: str,
    conv_id: str,
    ordinal: int,
    candidate: Candidate,
    conv_digest: str,
    classifier_model: str = CLASSIFIER_MODEL,
    prompt_version: str = PROMPT_VERSION,
) -> uuid.UUID:
    inputs = [
        model_version,
        conv_id,
        ordinal,
        prompt_version,
        classifier_model,
        normalize_text(candidate.text),
        evidence_digest(candidate),
        conv_digest,
    ]
    canonical = json.dumps(inputs, ensure_ascii=False, separators=(",", ":"))
    return uuid.uuid5(DECISION_NAMESPACE, canonical)


def retrieve_neighbours(
    cur: Any,
    *,
    candidate: Candidate,
    vector: Any,
    principal: Principal,
) -> list[Neighbour]:
    """Two bounded branches; ACL is applied before each LIMIT."""
    acl, acl_params = personal_access_sql("c", principal)
    cur.execute(
        f"""
        WITH by_subject AS (
          SELECT f.id,f.fact_text,f.lineage_id,f.subject_key,f.attribution,
                 f.effective_from,f.valid_to,f.disposition,0 AS branch,
                 0.0::float8 AS distance
            FROM personal.extracted_facts f
            JOIN personal.conversations c ON c.conv_id=f.conv_id
           WHERE %(subject_key)s IS NOT NULL
             AND f.subject_key=%(subject_key)s
             AND f.row_kind='fact'
             AND f.disposition NOT IN ('retracted','marker')
             AND f.effective_from <= now()
             AND (f.valid_to IS NULL OR now() < f.valid_to)
             AND ({acl})
           LIMIT 4
        ), by_vector AS (
          SELECT f.id,f.fact_text,f.lineage_id,f.subject_key,f.attribution,
                 f.effective_from,f.valid_to,f.disposition,1 AS branch,
                 (f.dense <#> %(vec)s::halfvec)::float8 AS distance
            FROM personal.extracted_facts f
            JOIN personal.conversations c ON c.conv_id=f.conv_id
           WHERE f.dense IS NOT NULL
             AND f.row_kind='fact'
             AND f.disposition NOT IN ('retracted','marker')
             AND f.effective_from <= now()
             AND (f.valid_to IS NULL OR now() < f.valid_to)
             AND ({acl})
           ORDER BY f.dense <#> %(vec)s::halfvec
           LIMIT 8
        )
        SELECT DISTINCT ON (id) id,fact_text,lineage_id,subject_key,attribution,
               effective_from,valid_to,disposition,distance,branch
          FROM (SELECT * FROM by_subject UNION ALL SELECT * FROM by_vector) n
         ORDER BY id,branch
        """,
        {"subject_key": candidate.subject_key, "vec": vector, **acl_params},
    )
    rows = cur.fetchall()
    rows.sort(
        key=lambda row: (
            0 if candidate.subject_key and row[3] == candidate.subject_key else 1,
            float(row[8]),
            int(row[0]),
        )
    )
    return [
        Neighbour(
            fact_id=int(row[0]),
            fact_text=row[1],
            lineage_id=int(row[2]),
            subject_key=row[3],
            attribution=row[4],
            effective_from=row[5],
            valid_to=row[6],
            disposition=row[7],
            distance=float(row[8]),
        )
        for row in rows[:MAX_NEIGHBOURS]
    ]


def stage_decisions(cur: Any, run_id: uuid.UUID, decisions: Iterable[StagedDecision]) -> int:
    assert_not_frozen(cur.connection)
    inserted = 0
    for item in decisions:
        evidence = evidence_json(
            item.candidate, item.neighbour_ids, invalid=item.classification.invalid
        )
        cur.execute(
            """
            INSERT INTO personal.fact_update_decisions
              (decision_id,run_id,conv_id,candidate_ordinal,candidate_text,
               evidence_digest,conv_content_digest,subject_key,operation,
               target_fact_id,confidence,rationale,evidence,classifier_model,
               prompt_version,status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending')
            ON CONFLICT (decision_id) DO NOTHING
            """,
            (
                str(item.decision_id),
                str(run_id),
                item.conv_id,
                item.ordinal,
                item.candidate.text,
                evidence_digest(item.candidate),
                item.conv_content_digest,
                item.candidate.subject_key,
                item.classification.operation.value,
                item.classification.target_fact_id,
                item.classification.confidence,
                item.classification.rationale,
                Json(evidence),
                CLASSIFIER_MODEL,
                PROMPT_VERSION,
            ),
        )
        inserted += cur.rowcount
    return inserted


def _candidate_from_decision(row: dict[str, Any]) -> Candidate:
    evidence = row.get("evidence") or {}
    meta = evidence.get("candidate") or {}
    spans = tuple(
        EvidenceSpan(str(span["conv_id"]), str(span["msg_id"]), int(span["seq"]))
        for span in evidence.get("spans", [])
        if isinstance(span, dict)
        and {"conv_id", "msg_id", "seq"}.issubset(span)
    )
    confidence = _decimal(meta.get("confidence"))
    return Candidate(
        text=row["candidate_text"],
        subject_key=row.get("subject_key"),
        attribution=meta.get("attribution")
        if meta.get("attribution") in ATTRIBUTIONS
        else "unknown",
        spans=spans,
        valid_from=_timestamp(meta.get("valid_from")),
        valid_to=_timestamp(meta.get("valid_to")),
        time_basis=meta.get("time_basis")
        if meta.get("time_basis") in TIME_BASES
        else "unknown",
        confidence=confidence,
    )


def _reserve_fact_id(cur: Any) -> int:
    cur.execute(
        """
        SELECT nextval(
            pg_get_serial_sequence('personal.extracted_facts','id')
        ) AS reserved_fact_id
        """
    )
    return int(cur.fetchone()["reserved_fact_id"])


def _insert_fact(
    cur: Any,
    *,
    fact_id: int,
    decision: dict[str, Any],
    candidate: Candidate,
    vector: Any,
    lineage_id: int,
    disposition: str = "live",
    superseded_by: int | None = None,
    valid_to: datetime | None = None,
    dispute_id: int | None = None,
) -> int:
    cur.execute(
        """
        INSERT INTO personal.extracted_facts
          (id,conv_id,fact_text,dense,model_used,row_kind,disposition,lineage_id,
           superseded_by,subject_key,valid_from,valid_to,time_basis,attribution,
           confidence,dispute_id,decision_id)
        VALUES (%s,%s,%s,%s,%s,'fact',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (
            fact_id,
            decision["conv_id"],
            candidate.text,
            vector,
            decision["classifier_model"],
            disposition,
            lineage_id,
            superseded_by,
            candidate.subject_key,
            candidate.valid_from,
            valid_to if valid_to is not None else candidate.valid_to,
            candidate.time_basis,
            candidate.attribution,
            candidate.confidence,
            dispute_id,
            str(decision["decision_id"]),
        ),
    )
    return fact_id


def _fresh_add(cur: Any, decision: dict[str, Any], candidate: Candidate, vector: Any) -> int:
    fact_id = _reserve_fact_id(cur)
    return _insert_fact(
        cur,
        fact_id=fact_id,
        decision=decision,
        candidate=candidate,
        vector=vector,
        lineage_id=fact_id,
    )


def _open_dispute(
    cur: Any, *, lineage_id: int, decision_id_value: uuid.UUID, reason: str
) -> int:
    cur.execute(
        """
        INSERT INTO personal.fact_disputes(lineage_id,opened_by_decision,reason)
        VALUES (%s,%s,%s)
        ON CONFLICT (lineage_id) WHERE resolved_at IS NULL
        DO UPDATE SET lineage_id=EXCLUDED.lineage_id
        RETURNING dispute_id AS opened_dispute_id
        """,
        (lineage_id, str(decision_id_value), reason),
    )
    return int(cur.fetchone()["opened_dispute_id"])


def _finish(
    cur: Any,
    decision_id_value: uuid.UUID,
    *,
    status: str,
    applied_operation: Operation | None,
    resulting_fact_id: int | None = None,
    downgrade_rule: str | None = None,
) -> None:
    cur.execute(
        """
        UPDATE personal.fact_update_decisions
           SET status=%s,applied_operation=%s,resulting_fact_id=%s,
               downgrade_rule=%s,
               applied_at=CASE WHEN %s IN ('applied','failed') THEN now() ELSE NULL END
         WHERE decision_id=%s
        """,
        (
            status,
            applied_operation.value if applied_operation else None,
            resulting_fact_id,
            downgrade_rule,
            status,
            str(decision_id_value),
        ),
    )


def apply_pending_decision(
    conn: Any,
    *,
    decision_id_value: uuid.UUID,
    vector: Any,
    runner: str,
    principal: Principal,
    _r6_retry: bool = False,
) -> bool:
    """Claim and apply in one short transaction; caller embeds before entry."""
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            assert_not_frozen(conn)
            # Classifiers run concurrently, but canonical topology mutation is
            # serialized.  Taking this before the decision claim prevents two
            # conversations targeting different rows of one lineage from
            # deadlocking on target-then-lineage row locks.
            cur.execute(
                """
                SELECT pg_advisory_xact_lock(
                    hashtextextended('hippocampus:temporal-replay-apply',0)
                )
                """
            )
            cur.execute(
                """
                UPDATE personal.fact_update_decisions
                   SET status='applying',claimed_by=%s,claimed_at=now()
                 WHERE decision_id=%s AND status='pending'
                RETURNING *
                """,
                (runner, str(decision_id_value)),
            )
            decision = cur.fetchone()
            if decision is None:
                conn.rollback()
                return False
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (decision["conv_id"],),
            )
            candidate = _candidate_from_decision(decision)
            evidence = decision.get("evidence") or {}
            presented = {
                int(value) for value in evidence.get("presented_neighbour_ids", [])
            }
            invalid = bool(evidence.get("classifier_invalid"))
            operation = Operation(decision["operation"])
            target_id = decision.get("target_fact_id")

            if invalid:
                result = _fresh_add(cur, decision, candidate, vector)
                _finish(
                    cur,
                    decision_id_value,
                    status="failed",
                    applied_operation=Operation.ADD,
                    resulting_fact_id=result,
                    downgrade_rule="I0-c",
                )
                conn.commit()
                return True

            if operation == Operation.NOOP:
                _finish(cur, decision_id_value, status="applied", applied_operation=operation)
                conn.commit()
                return True
            if operation == Operation.ADD:
                result = _fresh_add(cur, decision, candidate, vector)
                _finish(
                    cur,
                    decision_id_value,
                    status="applied",
                    applied_operation=operation,
                    resulting_fact_id=result,
                )
                conn.commit()
                return True

            if target_id not in presented:
                result = _fresh_add(cur, decision, candidate, vector)
                _finish(
                    cur,
                    decision_id_value,
                    status="failed",
                    applied_operation=Operation.ADD,
                    resulting_fact_id=result,
                    downgrade_rule="R5",
                )
                conn.commit()
                return True

            acl, acl_params = personal_access_sql("c", principal)
            cur.execute(
                f"""
                SELECT f.*
                  FROM personal.extracted_facts f
                  JOIN personal.conversations c ON c.conv_id=f.conv_id
                 WHERE f.id=%(target_id)s AND f.row_kind='fact' AND ({acl})
                 FOR UPDATE OF f
                """,
                {"target_id": target_id, **acl_params},
            )
            target = cur.fetchone()
            if target is None:
                result = _fresh_add(cur, decision, candidate, vector)
                _finish(
                    cur,
                    decision_id_value,
                    status="failed",
                    applied_operation=Operation.ADD,
                    resulting_fact_id=result,
                    downgrade_rule="R5",
                )
                conn.commit()
                return True

            if operation in (Operation.UPDATE, Operation.RETRACT):
                if (
                    candidate.attribution == "assistant"
                    and target.get("attribution") != "assistant"
                ):
                    result = _fresh_add(cur, decision, candidate, vector)
                    _finish(
                        cur,
                        decision_id_value,
                        status="applied",
                        applied_operation=Operation.ADD,
                        resulting_fact_id=result,
                        downgrade_rule="R2",
                    )
                    conn.commit()
                    return True
                if not candidate.spans:
                    result = _fresh_add(cur, decision, candidate, vector)
                    _finish(
                        cur,
                        decision_id_value,
                        status="applied",
                        applied_operation=Operation.ADD,
                        resulting_fact_id=result,
                        downgrade_rule="R4",
                    )
                    conn.commit()
                    return True

            if operation == Operation.RETRACT:
                _finish(
                    cur,
                    decision_id_value,
                    status="needs_review",
                    applied_operation=None,
                )
                conn.commit()
                return True

            if (
                operation == Operation.UPDATE
                and (decision.get("confidence") is None
                     or Decimal(decision["confidence"]) < SUPERSEDE_CONFIDENCE)
            ):
                operation = Operation.ABSTAIN

            lineage_id = int(target["lineage_id"])
            cur.execute(
                """
                SELECT id,disposition,superseded_by,effective_from,valid_to,dispute_id
                  FROM personal.extracted_facts
                 WHERE lineage_id=%s
                 ORDER BY effective_from,id
                 FOR UPDATE
                """,
                (lineage_id,),
            )
            lineage = cur.fetchall()
            fact_id = _reserve_fact_id(cur)
            if candidate.valid_from is None:
                cur.execute("SELECT transaction_timestamp()")
                effective = cur.fetchone()["transaction_timestamp"]
            else:
                effective = candidate.valid_from

            if _r6_retry:
                operation = Operation.ABSTAIN

            # A classifier may select an old, finite observation even though
            # the candidate occurs after that observation expired.  Such rows
            # do not overlap and therefore cannot form a valid dispute:
            # copying the target's valid_to would create [effective, valid_to)
            # with the endpoints inverted.  Preserve the candidate as a fresh
            # lineage instead of mutating or disputing an unrelated interval.
            if (
                operation in {Operation.UPDATE, Operation.ABSTAIN}
                and target.get("valid_to") is not None
                and effective >= target["valid_to"]
            ):
                result = _fresh_add(cur, decision, candidate, vector)
                _finish(
                    cur,
                    decision_id_value,
                    status="applied",
                    applied_operation=Operation.ADD,
                    resulting_fact_id=result,
                    downgrade_rule="R1-gap",
                )
                conn.commit()
                return True

            if operation == Operation.ABSTAIN:
                dispute_id = _open_dispute(
                    cur,
                    lineage_id=lineage_id,
                    decision_id_value=decision_id_value,
                    reason="overlap" if _r6_retry else "abstain",
                )
                cur.execute(
                    "UPDATE personal.extracted_facts SET dispute_id=%s WHERE id=%s",
                    (dispute_id, target_id),
                )
                result = _insert_fact(
                    cur,
                    fact_id=fact_id,
                    decision=decision,
                    candidate=candidate,
                    vector=vector,
                    lineage_id=lineage_id,
                    valid_to=target.get("valid_to"),
                    dispute_id=dispute_id,
                )
                _finish(
                    cur,
                    decision_id_value,
                    status="applied",
                    applied_operation=Operation.ABSTAIN,
                    resulting_fact_id=result,
                    downgrade_rule=(
                        "R6"
                        if _r6_retry
                        else ("R3" if decision["operation"] == "UPDATE" else None)
                    ),
                )
                conn.commit()
                return True

            exact = next((row for row in lineage if row["effective_from"] == effective), None)
            covering = next(
                (
                    row
                    for row in lineage
                    if row["effective_from"] < effective
                    and (row["valid_to"] is None or effective < row["valid_to"])
                ),
                None,
            )
            first, last = lineage[0], lineage[-1]
            if exact is not None or (covering is not None and covering["id"] != last["id"]):
                incumbent = exact or covering
                reason = "boundary_insert" if exact is not None else "middle_insert"
                dispute_id = _open_dispute(
                    cur,
                    lineage_id=lineage_id,
                    decision_id_value=decision_id_value,
                    reason=reason,
                )
                cur.execute(
                    "UPDATE personal.extracted_facts SET dispute_id=%s WHERE id=%s",
                    (dispute_id, incumbent["id"]),
                )
                result = _insert_fact(
                    cur,
                    fact_id=fact_id,
                    decision=decision,
                    candidate=candidate,
                    vector=vector,
                    lineage_id=lineage_id,
                    valid_to=incumbent["valid_to"],
                    dispute_id=dispute_id,
                )
                _finish(
                    cur,
                    decision_id_value,
                    status="applied",
                    applied_operation=Operation.ABSTAIN,
                    resulting_fact_id=result,
                    downgrade_rule="R1",
                )
            elif effective < first["effective_from"]:
                result = _insert_fact(
                    cur,
                    fact_id=fact_id,
                    decision=decision,
                    candidate=candidate,
                    vector=vector,
                    lineage_id=lineage_id,
                    disposition="superseded",
                    superseded_by=first["id"],
                    valid_to=first["effective_from"],
                )
                _finish(
                    cur,
                    decision_id_value,
                    status="applied",
                    applied_operation=Operation.UPDATE,
                    resulting_fact_id=result,
                )
            elif effective > last["effective_from"] and last["valid_to"] is None:
                cur.execute(
                    """
                    UPDATE personal.extracted_facts
                       SET disposition='superseded',superseded_by=%s,valid_to=%s
                     WHERE id=%s
                    """,
                    (fact_id, effective, last["id"]),
                )
                result = _insert_fact(
                    cur,
                    fact_id=fact_id,
                    decision=decision,
                    candidate=candidate,
                    vector=vector,
                    lineage_id=lineage_id,
                )
                _finish(
                    cur,
                    decision_id_value,
                    status="applied",
                    applied_operation=Operation.UPDATE,
                    resulting_fact_id=result,
                )
            else:
                dispute_id = _open_dispute(
                    cur,
                    lineage_id=lineage_id,
                    decision_id_value=decision_id_value,
                    reason="overlap",
                )
                cur.execute(
                    "UPDATE personal.extracted_facts SET dispute_id=%s WHERE id=%s",
                    (dispute_id, target_id),
                )
                result = _insert_fact(
                    cur,
                    fact_id=fact_id,
                    decision=decision,
                    candidate=candidate,
                    vector=vector,
                    lineage_id=lineage_id,
                    valid_to=target.get("valid_to"),
                    dispute_id=dispute_id,
                )
                _finish(
                    cur,
                    decision_id_value,
                    status="applied",
                    applied_operation=Operation.ABSTAIN,
                    resulting_fact_id=result,
                    downgrade_rule="R6",
                )
            conn.commit()
            return True
    except psycopg2.errors.ExclusionViolation:
        conn.rollback()
        if not _r6_retry:
            return apply_pending_decision(
                conn,
                decision_id_value=decision_id_value,
                vector=vector,
                runner=runner,
                principal=principal,
                _r6_retry=True,
            )
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE personal.fact_update_decisions
                   SET status='failed',downgrade_rule='R6',applied_at=now()
                 WHERE decision_id=%s AND status='pending'
                """,
                (str(decision_id_value),),
            )
        conn.commit()
        return False
    except Exception:
        conn.rollback()
        raise


def _decision_shard_clause(
    shard_count: int | None, shard_index: int | None
) -> tuple[str, tuple[int, int] | tuple[()]]:
    if (shard_count is None) != (shard_index is None):
        raise ValueError("decision shard count/index must be paired")
    if shard_count is None:
        return "", ()
    if not 2 <= shard_count <= 16 or not 0 <= shard_index < shard_count:
        raise ValueError("invalid decision shard coordinates")
    return (
        """
           AND (
             (('x' || substr(md5(conv_id),1,8))::bit(32)::bigint %% %s) = %s
           )
        """,
        (shard_count, shard_index),
    )


def reset_stale_claims(
    cur: Any,
    claim_ttl_seconds: int,
    *,
    shard_count: int | None = None,
    shard_index: int | None = None,
) -> int:
    assert_not_frozen(cur.connection)
    shard_sql, shard_params = _decision_shard_clause(shard_count, shard_index)
    cur.execute(
        f"""
        UPDATE personal.fact_update_decisions
           SET status='pending',claimed_by=NULL,claimed_at=NULL
         WHERE status='applying'
           AND claimed_at < now() - (%s * interval '1 second')
        {shard_sql}
        """,
        (claim_ttl_seconds, *shard_params),
    )
    return cur.rowcount


def pending_decision_ids(
    cur: Any,
    *,
    conv_id: str | None = None,
    shard_count: int | None = None,
    shard_index: int | None = None,
) -> list[uuid.UUID]:
    if conv_id is not None and shard_count is not None:
        raise ValueError("conv_id and decision shard are mutually exclusive")
    if conv_id is None:
        shard_sql, shard_params = _decision_shard_clause(
            shard_count, shard_index
        )
        cur.execute(
            f"""
            SELECT decision_id FROM personal.fact_update_decisions
             WHERE status='pending'
             {shard_sql}
             ORDER BY created_at,decision_id
            """,
            shard_params,
        )
    else:
        cur.execute(
            """
            SELECT decision_id FROM personal.fact_update_decisions
             WHERE status='pending' AND conv_id=%s ORDER BY candidate_ordinal
            """,
            (conv_id,),
        )
    return [uuid.UUID(str(row[0])) for row in cur.fetchall()]
