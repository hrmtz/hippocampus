"""Kimi Code CLI adapter — incremental ingest from ~/.kimi-code sessions.

Incremental contract: item-level diff against the DB in discover().
We use session_index.jsonl as the authoritative session list and track the
wire.jsonl file size for growth detection.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable, Iterator

from ...parsers._cwd_fields import collect_cwds
from ...parsers.kimi_session_parser import (
    WIRE_PATH,
    parse_session_dir,
    parse_session_tail,
)
from ..base import (
    PROJECT_SLUG_UPDATE,
    EmbedParams,
    IncrementalFileBuckets,
    IngestContext,
    ProjectSlugResolverMixin,
    SourceItem,
    backup_host,
    source_item_file_size,
)

CONV_UPSERT_SQL = f"""
    INSERT INTO personal.conversations
        (conv_id, platform, title, started_at, ended_at, msg_count, model,
         last_file_size, project_slug, source_host)
    VALUES (%(conv_id)s, %(platform)s, %(title)s, %(started_at)s,
            %(ended_at)s, %(msg_count)s, %(model)s, %(last_file_size)s,
            %(project_slug)s, %(source_host)s)
    ON CONFLICT (conv_id) DO UPDATE SET
        msg_count      = EXCLUDED.msg_count,
        ended_at       = COALESCE(EXCLUDED.ended_at,
                                  personal.conversations.ended_at),
        last_file_size = EXCLUDED.last_file_size,
        project_slug   = {PROJECT_SLUG_UPDATE},
        source_host    = COALESCE(personal.conversations.source_host,
                                  EXCLUDED.source_host)
"""


class KimiAdapter(ProjectSlugResolverMixin):
    name = "kimi"
    platform = "kimi"
    embed_params = EmbedParams(batch_size=64, max_length=512)
    scores = True
    progresses_without_messages = True
    conv_upsert_sql = CONV_UPSERT_SQL

    # ── discover ─────────────────────────────────────────────────────────
    def discover(self, ctx: IngestContext) -> Iterable[SourceItem]:
        cur = ctx.conn.cursor()
        cur.execute("""
            SELECT conv_id, coalesce(last_file_size, 0), coalesce(msg_count, 0)
            FROM personal.conversations WHERE platform='kimi'
        """)
        known = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
        ctx.known = known
        print(f"known conv_ids: {len(known)}", flush=True)

        buckets = IncrementalFileBuckets()
        for conv_id, item in self.session_items():
            # wire.jsonl includes tool payloads that are intentionally absent
            # from msg_count, so bytes/message is not a valid truncation signal.
            buckets.add(
                item,
                conv_id,
                known,
                truncation_bytes_per_message=None,
            )

        print(buckets.summary(), flush=True)
        yield from buckets.ordered()

    def session_items(self) -> Iterator[tuple[str, SourceItem]]:
        """Every session with a wire file, without the database (also scripts/count_exclusion_classes.py)."""
        kimi_dir = Path(os.environ.get(
            "KIMI_DIR", os.path.expanduser("~/.kimi-code")))
        index_path = kimi_dir / "session_index.jsonl"
        for session_id, session_dir, work_dir in self._discover_sessions(kimi_dir, index_path):
            wire_path = session_dir / WIRE_PATH
            if not wire_path.exists() or not session_id:
                continue
            yield f"kimi:{session_id}", SourceItem(
                path=wire_path,
                meta={
                    "session_id": session_id,
                    "session_dir": session_dir,
                    "work_dir": work_dir,
                },
            )

    def exclusion_paths(self, item: SourceItem) -> list:
        """The index's workDir (None if it has none), plus what the wire file records.

        Without a workDir the session cannot be cleared, but the wire is still
        read: it can exclude the session and mark a row stored earlier.
        """
        return [self.item_cwd(item) or None, *collect_cwds(item.path)]

    @staticmethod
    def _discover_sessions(kimi_dir: Path, index_path: Path):
        """Yield (session_id, session_dir, work_dir) triples.

        Prefers session_index.jsonl; falls back to scanning sessions/ when
        the index is missing or absent (work_dir is unresolvable there, so
        project_slug will fall back to __unresolved__).
        """
        staged = backup_host()
        work_dirs = {}
        if index_path.exists():
            with open(index_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if staged:
                        # A backed-up absolute sessionDir is never a local path.
                        work_dirs[entry.get("sessionId")] = entry.get("workDir")
                        continue
                    yield (
                        entry.get("sessionId", ""),
                        Path(entry.get("sessionDir", "")),
                        entry.get("workDir"),
                    )
            if not staged:
                return

        sessions_root = kimi_dir / "sessions"
        if not sessions_root.exists():
            return
        for wire_path in sorted(sessions_root.rglob(WIRE_PATH)):
            if "subagents" in wire_path.parts:
                continue
            session_dir = wire_path.parent.parent.parent
            yield session_dir.name, session_dir, work_dirs.get(session_dir.name)

    # ── parse ────────────────────────────────────────────────────────────
    def parse(self, item: SourceItem) -> Iterator[tuple[dict, list[dict]]]:
        session_dir = item.meta.get("session_dir")
        if not session_dir:
            return
        if item.meta.get("incremental_kind") == "grown":
            parsed = parse_session_tail(
                session_dir,
                int(item.meta["stored_file_size"]),
                int(item.meta["stored_msg_count"]),
            )
        else:
            parsed = parse_session_dir(session_dir)
        for conv, msgs in parsed:
            conv["last_file_size"] = conv.pop(
                "_resume_offset", source_item_file_size(item)
            )
            conv["_cwd"] = self.item_cwd(item)
            conv["_exclusion_paths"] = self.exclusion_paths(item)
            yield conv, msgs

    def item_cwd(self, item: SourceItem) -> str | None:
        """workDir from session_index.jsonl, already read by discover()."""
        return item.meta.get("work_dir")

    # ── enrich (slug resolution; DB reads only) ──────────────────────────
    def enrich(self, conv: dict, cur) -> dict:
        conv["project_slug"] = self._resolve_slug(cur, conv.pop("_cwd", None))
        return conv

    def should_ingest(self, conv: dict, ctx: IngestContext) -> bool:
        return True  # discover() already diffed
