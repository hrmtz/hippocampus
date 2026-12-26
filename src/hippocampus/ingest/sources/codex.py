"""Codex adapter for local history and staged backup rollouts.

Incremental contract: compare each parsed session's message count with the
stored conversation count. New sessions and known sessions with appended
history rows are ingested; unchanged sessions are skipped (gh #45).

project_slug: history.jsonl carries no cwd; it is resolved from the
matching ~/.codex/sessions/**/rollout-*.jsonl session_meta line, then
normalized SQL-side via personal.canonical_project_slug() (SoT).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Iterator

from ...parsers._cwd_fields import collect_cwds
from ...parsers.codex_history_parser import (
    index_rollouts, local_session_id, parse_history_file, parse_rollout_file,
)
from ..base import (
    PROJECT_SLUG_UPDATE,
    EmbedParams, IngestContext, ProjectSlugResolverMixin, SourceItem, backup_host, session_conv_id,
)

CONV_UPSERT_SQL = f"""
    INSERT INTO personal.conversations
        (conv_id, platform, title, started_at, ended_at, msg_count, model,
         project_slug, source_host)
    VALUES (%(conv_id)s, %(platform)s, %(title)s, %(started_at)s,
            %(ended_at)s, %(msg_count)s, %(model)s,
            COALESCE(%(project_slug)s, personal.canonical_project_slug(NULL, %(cwd)s)), %(source_host)s)
    ON CONFLICT (conv_id) DO UPDATE SET
        msg_count = EXCLUDED.msg_count,
        ended_at  = EXCLUDED.ended_at,
        project_slug = {PROJECT_SLUG_UPDATE},
        source_host = COALESCE(personal.conversations.source_host, EXCLUDED.source_host)
"""


class CodexAdapter(ProjectSlugResolverMixin):
    name = "codex"
    platform = "codex"
    embed_params = EmbedParams(batch_size=64, max_length=512)
    scores = True
    conv_upsert_sql = CONV_UPSERT_SQL

    def __init__(self) -> None:
        self._cwd_map: dict[str, str] = {}
        self._rollouts: dict[str, list[Path]] = {}
        self._known_state: dict[str, tuple[int, int]] = {}

    def discover(self, ctx: IngestContext) -> Iterable[SourceItem]:
        host = backup_host()
        if not host:
            history_file = Path(os.environ.get(
                "CODEX_HISTORY_FILE", os.path.expanduser("~/.codex/history.jsonl")))
            if not history_file.exists():
                print(f"history file not found: {history_file}", flush=True)
                return
            self.index_sessions()
            print(f"codex session cwd map: {len(self._cwd_map)} sessions", flush=True)
        cur = ctx.conn.cursor()
        cur.execute("""
            SELECT c.conv_id, count(m.id),
                   coalesce(max(m.seq), -1)
            FROM personal.conversations c
            LEFT JOIN personal.messages m ON m.conv_id = c.conv_id
            WHERE c.platform = 'codex' AND starts_with(c.conv_id, %s)
            GROUP BY c.conv_id
        """, (f"fleet1:{host}:codex:" if host else "codex:",))
        self._known_state = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
        ctx.known = {
            conv_id: msg_count
            for conv_id, (msg_count, _max_seq) in self._known_state.items()
        }
        print(f"known codex conv_ids: {len(ctx.known)}", flush=True)
        if host:
            for path in sorted(Path(os.environ["CODEX_SESSIONS_DIR"]).rglob("rollout-*.jsonl")):
                yield SourceItem(path=path, meta={"rollout": True})
        else:
            yield SourceItem(path=history_file)

    def index_sessions(self) -> None:
        """Map each local session to its first cwd (slug) and its rollout files (exclusion)."""
        self._cwd_map, self._rollouts = index_rollouts(Path(os.environ.get(
            "CODEX_SESSIONS_DIR", os.path.expanduser("~/.codex/sessions"))))

    def exclusion_paths(self, session_id: str) -> list[str]:
        """Every cwd the session's rollouts record: session_meta and each later turn.

        history.jsonl has no cwd. [] (no rollout, or none with a cwd) means the
        session cannot be placed.
        """
        return [cwd for path in self._rollouts.get(session_id, ()) for cwd in collect_cwds(path)]

    def parse(self, item: SourceItem) -> Iterator[tuple[dict, list[dict]]]:
        sessions = (parse_rollout_file(item.path) if item.meta.get("rollout")
                    else parse_history_file(item.path, include_source_ordinal=True))
        for conv, msgs in sessions:
            session_id = local_session_id(conv["conv_id"])
            if item.meta.get("rollout"):
                conv["_exclusion_paths"] = collect_cwds(item.path)
            else:
                conv["cwd"] = self._cwd_map.get(session_id)
            previous_state = self._known_state.get(session_conv_id(conv["conv_id"]))
            if previous_state is not None and not item.meta.get("rollout"):
                previous_count, max_seq = previous_state
                appended = []
                for msg in msgs:
                    source_ordinal = msg.pop("_source_ordinal")
                    if source_ordinal < previous_count:
                        continue
                    # Legacy IDs may have gaps because exit/quit rows consumed
                    # their sorted raw-row index before being filtered. Start
                    # strictly after the stored max sequence to avoid conflict.
                    append_offset = source_ordinal - previous_count
                    next_seq = max_seq + 1 + append_offset
                    msg["msg_id"] = f"{session_id}:{next_seq}"
                    msg["seq"] = next_seq
                    appended.append(msg)
                msgs = appended
            else:
                for msg in msgs:
                    msg.pop("_source_ordinal")
            if not item.meta.get("rollout") and (previous_state is None or msgs):
                # Only for sessions the pipeline may ingest: this reads the rollouts.
                conv["_exclusion_paths"] = self.exclusion_paths(session_id)
            yield conv, msgs

    def enrich(self, conv: dict, cur) -> dict:
        # The exclusion check for both paths is the pipeline's, on conv["cwd"],
        # before this is called (#316).
        conv["project_slug"] = self._resolve_slug(cur, conv["cwd"]) if backup_host() else None
        return conv

    def should_ingest(self, conv: dict, ctx: IngestContext) -> bool:
        known = ctx.known or {}
        previous_count = known.get(conv["conv_id"])
        return previous_count is None or conv["msg_count"] > previous_count
