"""Deterministic quota cohorts for diary transcript selection.

Temporal overlap is used only to share transcript budget.  It is not treated
as evidence that conversations belong to the same semantic event.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Iterable

BATCH_GAP_SECONDS = 120
BATCH_MAX_SPAN_SECONDS = 1800
BATCH_MIN_MEMBERS = 3
BATCH_MIN_PEAK_CONCURRENCY = 3
BATCH_REPRESENTATIVE_COUNT = 3


class SalienceError(ValueError):
    """The timing surface cannot be clustered safely."""


@dataclass(frozen=True)
class ConversationTiming:
    conv_id: str
    platform: str
    source_host: str
    project_slug: str
    started_at: datetime | None
    ended_at: datetime | None
    msg_count: int


@dataclass(frozen=True)
class TranscriptUnit:
    member_ids: tuple[str, ...]
    representative_ids: tuple[str, ...]
    is_quota_cohort: bool
    started_at: datetime | None
    ended_at: datetime | None


def _aware(value: datetime | None) -> bool:
    return value is None or (
        value.tzinfo is not None and value.utcoffset() is not None
    )


def effective_end(row: ConversationTiming) -> datetime | None:
    if row.started_at is None:
        return row.ended_at
    return row.ended_at if row.ended_at is not None else row.started_at


def _inverted(row: ConversationTiming) -> bool:
    return (
        row.started_at is not None
        and row.ended_at is not None
        and row.ended_at < row.started_at
    )


def repair_inverted_timings(
    rows: list[ConversationTiming],
) -> tuple[list[ConversationTiming], tuple[str, ...]]:
    """Swap the endpoints of rows whose end precedes their start.

    A session file records its bounds in physical line order, so an entry
    written out of order inverts the pair: an SDK error line stamped before the
    prompt it answers, or a slash-command caveat stamped at expansion time.
    The two timestamps are still the conversation's true extent, so swapping
    recovers the real span.  Rejecting the row instead would cost a whole day
    its diary over one malformed transcript, and the clustering below already
    tolerates degenerate spans (see ``_peak_concurrency``).

    Idempotent: a second pass over the returned rows repairs nothing.  Returns
    the normalised rows and the ids that were repaired, in input order.
    """
    repaired: list[str] = []
    result: list[ConversationTiming] = []
    for row in rows:
        if _inverted(row):
            repaired.append(row.conv_id)
            row = replace(row, started_at=row.ended_at, ended_at=row.started_at)
        result.append(row)
    return result, tuple(repaired)


def _validate(rows: list[ConversationTiming]) -> None:
    seen: set[str] = set()
    for row in rows:
        if not row.conv_id:
            raise SalienceError("empty conversation id")
        if row.conv_id in seen:
            raise SalienceError("duplicate conversation id")
        seen.add(row.conv_id)
        if row.msg_count <= 0:
            raise SalienceError("non-positive message count")
        if not _aware(row.started_at) or not _aware(row.ended_at):
            raise SalienceError("naive timestamp")
        # Unreachable once repair_inverted_timings has run; kept so the
        # ordering invariant the clustering relies on stays enforced.
        if _inverted(row):
            raise SalienceError("end precedes start")


def _timing_key(row: ConversationTiming) -> tuple[datetime, datetime, str]:
    assert row.started_at is not None
    end = effective_end(row)
    assert end is not None
    return row.started_at, end, row.conv_id


def _peak_concurrency(
    rows: list[ConversationTiming], cap: datetime
) -> int:
    events: list[tuple[datetime, int]] = []
    for row in rows:
        assert row.started_at is not None
        end = min(effective_end(row) or row.started_at, cap)
        if end <= row.started_at:
            end = min(row.started_at + timedelta(microseconds=1), cap)
        if end <= row.started_at:
            continue
        # End (-1) sorts before start (+1) for half-open intervals.
        events.append((row.started_at, 1))
        events.append((end, -1))
    active = peak = 0
    for _, delta in sorted(events, key=lambda event: (event[0], event[1])):
        active += delta
        peak = max(peak, active)
    return peak


def _representatives(rows: list[ConversationTiming]) -> tuple[str, ...]:
    ordered = sorted(rows, key=_timing_key)
    picks = [
        ordered[0],
        ordered[(len(ordered) - 1) // 2],
        max(
            ordered,
            key=lambda row: (
                effective_end(row),
                row.started_at,
                row.conv_id,
            ),
        ),
    ]
    result: list[str] = []
    for row in picks[:BATCH_REPRESENTATIVE_COUNT]:
        if row.conv_id not in result:
            result.append(row.conv_id)
    return tuple(result)


def _singleton(row: ConversationTiming) -> TranscriptUnit:
    return TranscriptUnit(
        member_ids=(row.conv_id,),
        representative_ids=(row.conv_id,),
        is_quota_cohort=False,
        started_at=row.started_at,
        ended_at=row.ended_at,
    )


def _close_burst(rows: list[ConversationTiming]) -> list[TranscriptUnit]:
    if not rows:
        return []
    anchor = rows[0].started_at
    assert anchor is not None
    cap = anchor + timedelta(seconds=BATCH_MAX_SPAN_SECONDS)
    if (
        len(rows) < BATCH_MIN_MEMBERS
        or _peak_concurrency(rows, cap) < BATCH_MIN_PEAK_CONCURRENCY
    ):
        return [_singleton(row) for row in rows]
    ordered = sorted(rows, key=_timing_key)
    cohort_end = min(
        max(effective_end(row) or anchor for row in ordered),
        cap,
    )
    return [
        TranscriptUnit(
            member_ids=tuple(row.conv_id for row in ordered),
            representative_ids=_representatives(ordered),
            is_quota_cohort=True,
            started_at=anchor,
            ended_at=cohort_end,
        )
    ]


def build_transcript_units(
    timings: Iterable[ConversationTiming],
) -> list[TranscriptUnit]:
    """Build units while preserving the caller's captured render order."""
    # Repaired here as well as at the call site so no caller can skip it; the
    # pass is idempotent, so a pre-repaired input costs one comparison per row.
    rows, _ = repair_inverted_timings(list(timings))
    _validate(rows)
    by_id = {row.conv_id: row for row in rows}
    grouped: dict[tuple[str, str, str], list[ConversationTiming]] = {}
    null_start: set[str] = set()
    for row in rows:
        if row.started_at is None:
            null_start.add(row.conv_id)
            continue
        key = (row.platform, row.source_host, row.project_slug)
        grouped.setdefault(key, []).append(row)

    unit_by_member: dict[str, TranscriptUnit] = {}
    for partition in grouped.values():
        ordered = sorted(partition, key=_timing_key)
        burst: list[ConversationTiming] = []
        anchor: datetime | None = None
        frontier: datetime | None = None
        for row in ordered:
            end = effective_end(row)
            assert row.started_at is not None and end is not None
            if not burst:
                burst = [row]
                anchor = row.started_at
                cap = anchor + timedelta(seconds=BATCH_MAX_SPAN_SECONDS)
                frontier = min(end, cap)
                continue
            assert anchor is not None and frontier is not None
            cap = anchor + timedelta(seconds=BATCH_MAX_SPAN_SECONDS)
            admitted = (
                row.started_at
                <= frontier + timedelta(seconds=BATCH_GAP_SECONDS)
                and row.started_at < cap
            )
            if admitted:
                burst.append(row)
                frontier = max(frontier, min(end, cap))
                continue
            for unit in _close_burst(burst):
                for member_id in unit.member_ids:
                    unit_by_member[member_id] = unit
            burst = [row]
            anchor = row.started_at
            cap = anchor + timedelta(seconds=BATCH_MAX_SPAN_SECONDS)
            frontier = min(end, cap)
        for unit in _close_burst(burst):
            for member_id in unit.member_ids:
                unit_by_member[member_id] = unit

    for conv_id in null_start:
        unit_by_member[conv_id] = _singleton(by_id[conv_id])

    emitted: set[int] = set()
    result: list[TranscriptUnit] = []
    for row in rows:
        unit = unit_by_member[row.conv_id]
        marker = id(unit)
        if marker in emitted:
            continue
        emitted.add(marker)
        result.append(unit)
    return result


def cohort_peak_concurrency(
    unit: TranscriptUnit,
    timings: Iterable[ConversationTiming],
) -> int:
    """Return the detector's peak value for one already-built cohort."""
    if not unit.is_quota_cohort or unit.ended_at is None:
        return 1
    by_id = {row.conv_id: row for row in timings}
    return _peak_concurrency(
        [by_id[conv_id] for conv_id in unit.member_ids],
        unit.ended_at,
    )
