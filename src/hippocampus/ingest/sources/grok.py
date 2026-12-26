"""Grok CLI adapter — incremental ingest from ~/.grok sessions.

Incremental contract: item-level diff against the DB in discover()
(new / grown / possibly-truncated / legacy-no-size classification).
"""
from __future__ import annotations

import json
import os
from urllib.parse import unquote
from pathlib import Path
from typing import Iterable, Iterator

from ...parsers._cwd_fields import collect_cwds
from ...parsers.grok_session_parser import CHAT_HISTORY, parse_session_dir
from ..base import (
    PROJECT_SLUG_UPDATE,
    EmbedParams,
    IncrementalFileBuckets,
    IngestContext,
    ProjectSlugResolverMixin,
    SourceItem,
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
        ended_at       = EXCLUDED.ended_at,
        last_file_size = EXCLUDED.last_file_size,
        project_slug   = {PROJECT_SLUG_UPDATE},
        source_host    = COALESCE(personal.conversations.source_host,
                                  EXCLUDED.source_host)
"""


class GrokAdapter(ProjectSlugResolverMixin):
    name = "grok"
    platform = "grok"
    embed_params = EmbedParams(batch_size=64, max_length=512)
    scores = True
    conv_upsert_sql = CONV_UPSERT_SQL

    def discover(self, ctx: IngestContext) -> Iterable[SourceItem]:
        sessions_root = self._sessions_root()
        if not sessions_root.exists():
            print(f"sessions dir not found: {sessions_root}", flush=True)
            return

        cur = ctx.conn.cursor()
        cur.execute("""
            SELECT conv_id, coalesce(last_file_size, 0), coalesce(msg_count, 0)
            FROM personal.conversations WHERE platform='grok'
        """)
        known = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
        ctx.known = known
        print(f"known conv_ids: {len(known)}", flush=True)

        buckets = IncrementalFileBuckets()
        for conv_id, item in self.session_items():
            buckets.add(item, conv_id, known)

        print(buckets.summary(), flush=True)
        yield from buckets.ordered()

    @staticmethod
    def _sessions_root() -> Path:
        return Path(os.environ.get("GROK_DIR", os.path.expanduser("~/.grok"))) / "sessions"

    def session_items(self) -> Iterator[tuple[str, SourceItem]]:
        """Every local chat history, without the database (also scripts/count_exclusion_classes.py)."""
        for chat_path in sorted(self._sessions_root().rglob(CHAT_HISTORY)):
            session_dir = chat_path.parent
            yield f"grok:{session_dir.name}", SourceItem(
                path=chat_path,
                meta={"session_dir": session_dir},
            )

    def exclusion_paths(self, item: SourceItem) -> list:
        """summary.json's cwd (None if it has none), the URL-encoded cwd in the
        folder name, and what the chat history records.

        Without the summary's cwd the session cannot be cleared, but the rest
        is still read: it can exclude the session and mark a row stored earlier.
        """
        folder = unquote(item.meta["session_dir"].parent.name)
        return [self.item_cwd(item) or None, *([folder] if folder.startswith("/") else []),
                *collect_cwds(item.path)]

    def parse(self, item: SourceItem) -> Iterator[tuple[dict, list[dict]]]:
        session_dir = item.meta.get("session_dir")
        if not session_dir:
            return
        for conv, msgs in parse_session_dir(session_dir):
            if not msgs:
                return
            conv["last_file_size"] = source_item_file_size(item)
            conv["_cwd"] = self.item_cwd(item)
            conv["_exclusion_paths"] = self.exclusion_paths(item)
            yield conv, msgs

    def item_cwd(self, item: SourceItem) -> str | None:
        """info.cwd from the session's summary.json: one small file, no transcript read."""
        session_dir = item.meta.get("session_dir")
        return self._cwd_from_summary(session_dir) if session_dir else None

    def enrich(self, conv: dict, cur) -> dict:
        conv["project_slug"] = self._resolve_slug(cur, conv.pop("_cwd", None))
        return conv

    def should_ingest(self, conv: dict, ctx: IngestContext) -> bool:
        return True

    @staticmethod
    def _cwd_from_summary(session_dir: Path) -> str | None:
        summary_path = session_dir / "summary.json"
        if not summary_path.exists():
            return None
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            info = summary.get("info") or {}
            cwd = info.get("cwd")
            return cwd if isinstance(cwd, str) and cwd else None
        except Exception:
            return None
