"""antigravity adapter.

Incremental contract: item-level diff against the DB in discover()
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Iterator

from ...parsers.antigravity_session_parser import (
    _parse_session, extract_all_paths, extract_cwd_from_jsonl,
)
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
        ended_at       = COALESCE(EXCLUDED.ended_at,
                                  personal.conversations.ended_at),
        last_file_size = EXCLUDED.last_file_size,
        project_slug   = {PROJECT_SLUG_UPDATE},
        source_host    = COALESCE(personal.conversations.source_host,
                                  EXCLUDED.source_host)
"""


class AntigravityAdapter(ProjectSlugResolverMixin):
    name = "antigravity"
    platform = "antigravity"
    embed_params = EmbedParams(batch_size=64, max_length=512)
    scores = True
    progresses_without_messages = True
    conv_upsert_sql = CONV_UPSERT_SQL

    def discover(self, ctx: IngestContext) -> Iterable[SourceItem]:
        cur = ctx.conn.cursor()
        cur.execute("""
            SELECT conv_id, coalesce(last_file_size, 0), coalesce(msg_count, 0)
            FROM personal.conversations WHERE platform='antigravity'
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
        """Every local transcript, without the database (also scripts/count_exclusion_classes.py)."""
        brain_dir = Path(os.environ.get(
            "ANTIGRAVITY_BRAIN_DIR", os.path.expanduser("~/.gemini/antigravity-cli/brain")))
        # Find transcript.jsonl under ~/.gemini/antigravity-cli/brain/*/
        for p in sorted(brain_dir.rglob("transcript.jsonl")):
            if "subagents" in p.parts:
                continue
            session_id = p.parts[-4] if len(p.parts) >= 4 else p.parent.parent.name
            yield f"antigravity:{session_id}", SourceItem(path=p)

    def exclusion_paths(self, item: SourceItem) -> list[str]:
        """Every path-bearing tool-call argument of the transcript, from its first byte."""
        return extract_all_paths(item.path)

    def parse(self, item: SourceItem) -> Iterator[tuple[dict, list[dict]]]:
        incremental = item.meta.get("incremental_kind") == "grown"
        conv, msgs = _parse_session(
            item.path,
            start_offset=(
                int(item.meta["stored_file_size"]) if incremental else 0
            ),
            stored_msg_count=(
                int(item.meta["stored_msg_count"]) if incremental else 0
            ),
            incremental=incremental,
        )
        conv["last_file_size"] = conv.pop(
            "_resume_offset", source_item_file_size(item)
        )
        conv["_cwd"] = self.item_cwd(item)  # first-path guess: project slug only
        # The exclusion check gets every path the transcript names, from its
        # first byte, also when this parse resumed from a saved offset.
        conv["_exclusion_paths"] = self.exclusion_paths(item)
        yield conv, msgs

    def item_cwd(self, item: SourceItem) -> str | None:
        """Header scan only: the first path-bearing tool call (50 lines / 256 KiB cap).

        Enough to skip an excluded transcript without parsing it; not enough to
        clear one.
        """
        return extract_cwd_from_jsonl(item.path)

    def enrich(self, conv: dict, cur) -> dict:
        conv["project_slug"] = self._resolve_slug(cur, conv.pop("_cwd", None))
        return conv

    def should_ingest(self, conv: dict, ctx: IngestContext) -> bool:
        return True
