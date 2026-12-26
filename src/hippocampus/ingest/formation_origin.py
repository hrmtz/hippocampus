"""Pure, bounded classifier for known Formation-origin conversation turns.

This module deliberately imports only the Python standard library.  It does
not read environment variables, files, a database, or any external service;
callers must supply the already bounded message headers and truncation facts.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from typing import Any, Mapping, Sequence


FORMATION_CLASSIFIER_VERSION = "formation-origin-v2"

FORMATION_SEED_PREFIX = "Formation bootstrap. Your Formation identity is '"
FORMATION_MAILBOX_PREFIX = "mailbox: 新着 from "
COLLABORATION_MESSAGE_PREFIX = "Message Type: MESSAGE"
COLLABORATION_FINAL_PREFIX = "Message Type: FINAL_ANSWER"
AUTOMATION_TASK_NOTIFICATION_PREFIX = "<task-notification>"
AUTOMATION_LOCAL_COMMAND_STDOUT_PREFIX = "<local-command-stdout>"
AUTOMATION_LOCAL_COMMAND_STDERR_PREFIX = "<local-command-stderr>"

_AUTOMATION_CONTROLS = (
    (
        AUTOMATION_TASK_NOTIFICATION_PREFIX,
        "automation_task_notification_v1",
    ),
    (
        AUTOMATION_LOCAL_COMMAND_STDOUT_PREFIX,
        "automation_local_command_stdout_v1",
    ),
    (
        AUTOMATION_LOCAL_COMMAND_STDERR_PREFIX,
        "automation_local_command_stderr_v1",
    ),
)
_AUTOMATION_DETAILS = frozenset(detail for _, detail in _AUTOMATION_CONTROLS)

_ASCII_WHITESPACE = " \t\n\r\v\f"
_MAX_LEADING_WHITESPACE = 64
_MAX_HEADER_CHARS = 2_049
_MAX_ENVELOPE_END = 2_048
_MAX_ENVELOPE_VALUE = 256
_COLLABORATION_RE = re.compile(
    r"\AMessage Type: (MESSAGE|FINAL_ANSWER)\r?\n"
    r"Task name:[ \t]?([^\r\n]{0,256})\r?\n"
    r"Sender:[ \t]?([^\r\n]{0,256})\r?\n"
    r"Payload:"
)


class Origin(str, Enum):
    DIRECT = "DIRECT"
    FORMATION = "FORMATION"
    UNRESOLVED = "UNRESOLVED"


@dataclass(frozen=True, slots=True)
class Classification:
    origin: Origin
    detail: str


@dataclass(frozen=True, slots=True)
class _Normalized:
    text: str
    excess_whitespace: bool = False
    excess_bom: bool = False


def _normalize_prefix(content: str) -> _Normalized:
    """Remove one initial BOM and no more than 64 ASCII whitespace chars."""
    position = 0
    if content.startswith("\ufeff"):
        position = 1

    whitespace = 0
    while position < len(content) and content[position] in _ASCII_WHITESPACE:
        whitespace += 1
        position += 1

    excess_whitespace = whitespace > _MAX_LEADING_WHITESPACE
    if excess_whitespace:
        # Keep the marker visible to the fail-closed bounds check below.  The
        # returned text is never treated as a positively recognized control.
        normalized = content[position:]
    else:
        normalized = content[position:]

    excess_bom = normalized.startswith("\ufeff")
    if excess_bom:
        normalized = normalized.lstrip("\ufeff")
    return _Normalized(normalized, excess_whitespace, excess_bom)


def normalized_nonempty(content: str | None) -> bool:
    """Whether content remains nonempty after the classifier normalization."""
    if content is None:
        return False
    return bool(_normalize_prefix(str(content)).text)


def _could_start(text: str, prefix: str) -> bool:
    return bool(text) and (text.startswith(prefix) or prefix.startswith(text))


def _could_be_control(text: str) -> bool:
    return any(
        _could_start(text, prefix)
        for prefix in (
            FORMATION_SEED_PREFIX,
            FORMATION_MAILBOX_PREFIX,
            COLLABORATION_MESSAGE_PREFIX,
            COLLABORATION_FINAL_PREFIX,
            AUTOMATION_TASK_NOTIFICATION_PREFIX,
            AUTOMATION_LOCAL_COMMAND_STDOUT_PREFIX,
            AUTOMATION_LOCAL_COMMAND_STDERR_PREFIX,
        )
    )


def _automation_detail(text: str) -> str | None:
    for prefix, detail in _AUTOMATION_CONTROLS:
        if text.startswith(prefix):
            return detail
    return None


def _envelope_bound_violation(text: str) -> bool:
    """Recognize an otherwise ordered collaboration envelope over a bound."""
    first_split = re.split(r"\r?\n", text, maxsplit=1)
    if not first_split or first_split[0] not in {
        COLLABORATION_MESSAGE_PREFIX,
        COLLABORATION_FINAL_PREFIX,
    }:
        return False
    if len(first_split) == 1:
        return False
    task_split = re.split(r"\r?\n", first_split[1], maxsplit=1)
    if not task_split[0].startswith("Task name:"):
        return False
    task_value = task_split[0][len("Task name:"):]
    if task_value.startswith((" ", "\t")):
        task_value = task_value[1:]
    if len(task_value) > _MAX_ENVELOPE_VALUE:
        return True
    if len(task_split) == 1:
        return False
    sender_split = re.split(r"\r?\n", task_split[1], maxsplit=1)
    if not sender_split[0].startswith("Sender:"):
        return False
    sender_value = sender_split[0][len("Sender:"):]
    if sender_value.startswith((" ", "\t")):
        sender_value = sender_value[1:]
    if len(sender_value) > _MAX_ENVELOPE_VALUE:
        return True
    if len(sender_split) == 1 or not sender_split[1].startswith("Payload:"):
        return False
    return text.index("Payload:") + len("Payload:") > _MAX_ENVELOPE_END


def classify_user_control(
    content: str | None,
    truncated: bool = False,
) -> Classification:
    """Classify one user boundary without observing any external state.

    Fully observed, unmarked input remains compatibility-classified DIRECT.
    A bounded/truncated prefix that could still be a control fails closed as
    UNRESOLVED instead of being promoted to direct operator evidence.
    """
    raw = "" if content is None else str(content)
    if len(raw) > _MAX_HEADER_CHARS:
        raw = raw[:_MAX_HEADER_CHARS]
        truncated = True
    normalized = _normalize_prefix(raw)
    text = normalized.text

    if normalized.excess_whitespace and _could_be_control(text):
        return Classification(
            Origin.UNRESOLVED,
            "control_leading_whitespace_overflow_v1",
        )
    if normalized.excess_bom and _could_be_control(text):
        return Classification(Origin.UNRESOLVED, "control_bom_overflow_v1")

    if not normalized.excess_whitespace and not normalized.excess_bom:
        automation_detail = _automation_detail(text)
        if automation_detail is not None:
            return Classification(Origin.UNRESOLVED, automation_detail)
        if text.startswith(FORMATION_SEED_PREFIX):
            return Classification(Origin.FORMATION, "formation_seed_v1")
        if text.startswith(FORMATION_MAILBOX_PREFIX):
            return Classification(Origin.FORMATION, "formation_mailbox_v1")
        envelope = _COLLABORATION_RE.match(text)
        if envelope:
            if envelope.end() > _MAX_ENVELOPE_END:
                return Classification(
                    Origin.UNRESOLVED,
                    "collaboration_envelope_oversized_v1",
                )
            kind = envelope.group(1).lower()
            return Classification(
                Origin.FORMATION,
                f"formation_collaboration_{kind}_v1",
            )

    if _envelope_bound_violation(text):
        return Classification(
            Origin.UNRESOLVED,
            "collaboration_envelope_oversized_v1",
        )
    if truncated and _could_be_control(text):
        return Classification(Origin.UNRESOLVED, "truncated_control_prefix_v1")
    return Classification(Origin.DIRECT, "legacy_unmarked_user_v1")


def _field(message: Any, name: str, default: Any = None) -> Any:
    if isinstance(message, Mapping):
        return message.get(name, default)
    return getattr(message, name, default)


def _message_control(message: Any) -> Classification:
    content = _field(message, "content", "")
    truncated = bool(_field(message, "truncated", False))
    full_length = _field(message, "full_content_length", None)
    if full_length is None:
        full_length = _field(message, "content_length", None)
    if full_length is not None and int(full_length) > len(content or ""):
        truncated = True
    return classify_user_control(content, truncated=truncated)


def _first_seed_candidate(messages: Sequence[Any]) -> Classification | None:
    """Find the first genuine user candidate after allowed leading boundaries."""
    for message in messages:
        role = str(_field(message, "role", "")).lower()
        content = _field(message, "content", "")
        if not normalized_nonempty(content):
            continue
        if role == "assistant":
            # Assistant rows do not establish a user boundary.
            continue
        if role != "user":
            # Tool and unsupported roles are existing unresolved boundary rows
            # and may precede a worker bootstrap seed.
            continue

        normalized = _normalize_prefix(str(content)).text
        if normalized.startswith("[tool_result"):
            continue

        classification = _message_control(message)
        if classification.detail in _AUTOMATION_DETAILS:
            continue
        return classification
    return None


def classify_conversation(
    messages: Sequence[Any],
) -> dict[Any, Classification]:
    """Apply the v2 conversation boundary state machine.

    Results retain input order through normal dict insertion order.  Message
    ids must be unique because downstream projection maps are id-keyed.
    """
    ids = [_field(message, "id") for message in messages]
    if any(message_id is None for message_id in ids):
        raise ValueError("classifier message is missing id")
    if len(set(ids)) != len(ids):
        raise ValueError("classifier message ids must be unique")

    seed_candidate = _first_seed_candidate(messages)
    if seed_candidate is not None:
        classification = seed_candidate
        if classification.detail == "formation_seed_v1":
            seeded = Classification(Origin.FORMATION, "seeded_conversation_v2")
            return {message_id: seeded for message_id in ids}
        if classification.origin is Origin.UNRESOLVED:
            quarantined = Classification(
                Origin.UNRESOLVED,
                "unresolved_seed_candidate_quarantine_v2",
            )
            return {message_id: quarantined for message_id in ids}

    current = Classification(Origin.UNRESOLVED, "before_user_boundary_v1")
    results: dict[Any, Classification] = {}
    for message_id, message in zip(ids, messages):
        role = str(_field(message, "role", "")).lower()
        content = _field(message, "content", "")
        nonempty = normalized_nonempty(content)

        if not nonempty:
            results[message_id] = current
            continue
        normalized = _normalize_prefix(str(content)).text
        if role == "user":
            if normalized.startswith("[tool_result"):
                current = Classification(
                    Origin.UNRESOLVED,
                    "flattened_tool_result_boundary_v1",
                )
            else:
                current = _message_control(message)
        elif role != "assistant":
            current = Classification(
                Origin.UNRESOLVED,
                "unsupported_role_boundary_v1",
            )
        else:
            current = Classification(
                current.origin,
                f"assistant_inherits_{current.origin.value.lower()}_v1",
            )
        results[message_id] = current
    return results


__all__ = [
    "Classification",
    "FORMATION_CLASSIFIER_VERSION",
    "Origin",
    "classify_conversation",
    "classify_user_control",
    "normalized_nonempty",
]
