"""claude-code adapter — ported from scripts/ingest_new_sessions.py.

Incremental contract: item-level diff against the DB in discover()
(new / grown / possibly-truncated / legacy-no-size classification).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Iterator

from ...parsers._cwd_fields import collect_cwds
from ...parsers.claude_session_parser import _parse_session, extract_cwd_from_jsonl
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
        -- LEAST ignores NULLs, so a re-parse can only pull the start earlier.
        -- Without this the first ingest froze started_at, and a row that was
        -- born inverted stayed inverted however often the file was re-read.
        started_at     = LEAST(personal.conversations.started_at,
                               EXCLUDED.started_at),
        ended_at       = EXCLUDED.ended_at,
        last_file_size = EXCLUDED.last_file_size,
        project_slug   = {PROJECT_SLUG_UPDATE},
        source_host    = COALESCE(personal.conversations.source_host,
                                  EXCLUDED.source_host)
"""


class ClaudeCodeAdapter(ProjectSlugResolverMixin):
    name = "claude-code"
    platform = "claude_code"
    embed_params = EmbedParams(batch_size=64, max_length=512)
    scores = True
    conv_upsert_sql = CONV_UPSERT_SQL

    # ── discover ─────────────────────────────────────────────────────────
    def discover(self, ctx: IngestContext) -> Iterable[SourceItem]:
        cur = ctx.conn.cursor()
        cur.execute("""
            SELECT conv_id, coalesce(last_file_size, 0), coalesce(msg_count, 0)
            FROM personal.conversations WHERE platform='claude_code'
        """)
        known = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
        ctx.known = known
        print(f"known conv_ids: {len(known)}", flush=True)

        buckets = IncrementalFileBuckets()
        for conv_id, item in self.session_items():
            buckets.add(item, conv_id, known)
        print(buckets.summary(), flush=True)
        yield from buckets.ordered()

    def session_items(self) -> Iterator[tuple[str, SourceItem]]:
        """Every local session file, without the database (also scripts/count_exclusion_classes.py)."""
        claude_dir = Path(os.environ.get(
            "CLAUDE_DIR", os.path.expanduser("~/.claude/projects")))
        for p in sorted(claude_dir.rglob("*.jsonl")):
            if "subagents" not in p.parts:
                yield f"claude_code:{p.stem}", SourceItem(path=p)

    def exclusion_paths(self, item: SourceItem) -> list[str]:
        """Every distinct cwd of the session's entries: it may have moved folders."""
        return collect_cwds(item.path)

    # ── parse ────────────────────────────────────────────────────────────
    def parse(self, item: SourceItem) -> Iterator[tuple[dict, list[dict]]]:
        conv, msgs = _parse_session(item.path)
        if not msgs:
            return
        conv["last_file_size"] = source_item_file_size(item)
        # Not in the header is not "no cwd": look through the whole file.
        conv["_cwd"] = self.item_cwd(item) or extract_cwd_from_jsonl(item.path, capped=False)
        conv["_exclusion_paths"] = self.exclusion_paths(item)
        yield conv, msgs

    def item_cwd(self, item: SourceItem) -> str | None:
        """Header scan only (50 lines / 256 KiB cap), not a parse of the session.

        None means "not found in the header": parse() then reads the whole file.
        """
        return extract_cwd_from_jsonl(item.path)

    # ── enrich (slug resolution; DB reads only) ──────────────────────────
    def enrich(self, conv: dict, cur) -> dict:
        conv["project_slug"] = self._resolve_slug(cur, conv.pop("_cwd", None))
        return conv

    def should_ingest(self, conv: dict, ctx: IngestContext) -> bool:
        return True  # discover() already diffed; re-yields are intentional
