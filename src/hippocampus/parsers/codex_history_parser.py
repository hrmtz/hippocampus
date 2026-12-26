"""Parse local Codex history or an archived rollout into conversations."""
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from ._jsonl_tail import iter_complete_jsonl
from ._scrub import scrub_text as _scrub


def index_rollouts(sessions_dir: Path) -> tuple[dict[str, str], dict[str, list[Path]]]:
    """(session_id → first cwd, session_id → its rollout files) from session_meta first lines."""
    cwd_map: dict[str, str] = {}
    files: dict[str, list[Path]] = {}
    if not sessions_dir.exists():
        return cwd_map, files
    for f in sorted(sessions_dir.rglob("rollout-*.jsonl")):
        try:
            with f.open(encoding="utf-8") as fh:
                rec = json.loads(fh.readline())
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("type") != "session_meta":
            continue
        payload = rec.get("payload") or {}
        sid, cwd = payload.get("id"), payload.get("cwd")
        if sid:
            files.setdefault(str(sid), []).append(f)
            if cwd:
                cwd_map[str(sid)] = str(cwd)
    return cwd_map, files


def local_session_id(conv_id: str) -> str:
    """A local history/cwd lookup must never strip a fleet namespace."""
    prefix, _, sid = conv_id.partition(":")
    if prefix != "codex" or not sid or ":" in sid:
        raise ValueError("expected a local Codex ID")
    return sid


class UnsupportedRollout(ValueError):
    """A completed message could not be decoded by the backup reader."""


def completed_message(payload: dict, *, strict: bool = False) -> tuple[str, str] | None:
    if payload.get("type") != "item_completed":
        return None
    item = payload["item"]
    role = {"UserMessage": "user", "AgentMessage": "assistant"}.get(item["type"])
    if not role:
        return None
    content = item["content"]
    if isinstance(content, list):
        if strict and any(not isinstance(b, dict) or b.get("type") not in
                          ("text", "Text", "image", "Image", "local_image", "LocalImage") for b in content):
            raise UnsupportedRollout("unsupported rollout message block")
        content = "\n".join(b["text"] for b in content if b.get("type") in ("text", "Text"))
    if strict and not isinstance(content, str):
        raise UnsupportedRollout("unsupported rollout message content")
    return role, content


def parse_rollout_file(path: Path) -> Iterator[tuple[dict, list[dict]]]:
    """Use completed messages once, in file order. Ignore response_item copies."""
    sid = cwd = None
    msgs = []
    expected_roles, completed_roles = set(), set()
    for record in iter_complete_jsonl(path):
        row = record.entry
        if row is None:
            raise ValueError("invalid rollout record")
        payload = row.get("payload") or {}
        if row.get("type") == "session_meta":
            if sid or not payload.get("id") or not path.stem.endswith("-" + payload["id"]):
                raise ValueError("rollout session ID mismatch")
            sid, cwd = payload["id"], payload.get("cwd")
        elif (row.get("type") == "response_item" and payload.get("type") == "message"
              and payload.get("role") in ("user", "assistant")):
            expected_roles.add(payload["role"])
        elif row.get("type") == "event_msg" and (message := completed_message(payload, strict=True)):
            if not sid:
                raise ValueError("missing rollout metadata")
            role, content = message
            completed_roles.add(role)
            text = _scrub(content.strip())
            if not text:
                continue
            seq = len(msgs)
            ts = datetime.fromisoformat(row["timestamp"]) if row.get("timestamp") else None
            msgs.append(dict(conv_id=f"codex:{sid}", msg_id=f"{sid}:{seq}", role=role,
                             content=text, content_type="text", ts=ts, seq=seq,
                             _source_ordinal=seq))
    if not sid:
        raise ValueError("missing rollout metadata")
    if expected_roles - completed_roles:
        raise ValueError("incomplete or unsupported rollout")
    if msgs:
        yield dict(conv_id=f"codex:{sid}", platform="codex", cwd=cwd,
                   title=msgs[0]["content"].replace("\n", " ")[:80],
                   started_at=msgs[0]["ts"], ended_at=msgs[-1]["ts"],
                   msg_count=len(msgs), model=""), msgs


def _ts(epoch: int | float | None) -> datetime | None:
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc)
    except Exception:
        return None


def _title_from_entries(entries: list[dict]) -> str:
    for entry in entries:
        text = (entry.get("text") or "").strip()
        if text and text not in {"exit", "quit"}:
            title = text.replace("\n", " ").strip()
            return title[:80]
    return "Codex history"


def parse_history_file(
    history_path: str | Path,
    *,
    include_source_ordinal: bool = False,
) -> Iterator[tuple[dict, list[dict]]]:
    """Yield (conversation_row, [message_rows]) grouped by session_id.

    Codex currently persists a compact history stream at `~/.codex/history.jsonl`.
    Each row carries `session_id`, `ts`, and `text`. We treat each session_id as
    one conversation and preserve the raw chronological order within it.
    """
    path = Path(history_path)
    by_session: dict[str, list[dict]] = defaultdict(list)

    with open(path, encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                continue
            session_id = str(row.get("session_id") or "").strip()
            text = row.get("text")
            if not session_id or not isinstance(text, str):
                continue
            by_session[session_id].append(row)

    def _sort_key(item: tuple[str, list[dict]]) -> tuple[int, str]:
        session_id, entries = item
        first_ts = next((r.get("ts") for r in entries if r.get("ts") is not None), 0)
        return int(first_ts), session_id

    for session_id, entries in sorted(by_session.items(), key=_sort_key):
        # Physical per-session ordinals are stable under append even when a new
        # row's timestamp/text makes it sort before an older row. The Codex
        # adapter uses this private marker to select only appended rows for a
        # known session; default parser callers retain the legacy output shape.
        source_rows: dict[int, tuple[int, str]] = {}
        for row in entries:
            text = _scrub((row.get("text") or "").strip())
            if text and text not in {"exit", "quit"}:
                source_rows[id(row)] = (len(source_rows), text)

        entries = sorted(entries, key=lambda r: (r.get("ts") or 0, r.get("text") or ""))
        started_at = _ts(entries[0].get("ts"))
        ended_at = _ts(entries[-1].get("ts"))
        conv_id = f"codex:{session_id}"
        conv_row = {
            "conv_id": conv_id,
            "platform": "codex",
            "title": _title_from_entries(entries),
            "started_at": started_at,
            "ended_at": ended_at,
            "msg_count": len(entries),
            "model": "",
        }

        msgs = []
        for seq, row in enumerate(entries):
            source_row = source_rows.get(id(row))
            if source_row is None:
                continue
            source_ordinal, text = source_row
            ts = _ts(row.get("ts"))
            msg = {
                "conv_id": conv_id,
                "msg_id": f"{session_id}:{seq}",
                "role": "user",
                "content": text,
                "content_type": "text",
                "ts": ts,
                "seq": seq,
            }
            if include_source_ordinal:
                msg["_source_ordinal"] = source_ordinal
            msgs.append(msg)

        if msgs:
            conv_row["msg_count"] = len(msgs)
            yield conv_row, msgs


if __name__ == "__main__":
    import sys

    total_conv = total_msg = 0
    for conv, msgs in parse_history_file(sys.argv[1]):
        total_conv += 1
        total_msg += len(msgs)
    print(f"sessions: {total_conv}, messages: {total_msg}")
