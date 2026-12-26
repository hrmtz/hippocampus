"""Common ingest pipeline: embed → upsert → score → verify (plan §3.4 v3).

Transaction contract (pinned to the legacy scripts' semantics — this is what
makes mid-run death safe):
- exclusion (#316) is decided BEFORE anything leaves the process: a session
  whose working directory is in personal.conversation_inject_excluded_paths,
  or cannot be determined while that table has rows, is not embedded, not
  scored and not stored; it is only counted
- embed strictly BEFORE any DB write (no zombie conversation rows with NULL
  dense); DB *reads* (known-set, exclusion prefixes, slug resolution) may
  happen earlier
- per-conversation commit; rollback-and-continue on error
- scoring is BOUNDED: only conversations ingested by THIS run, only for
  adapters that score (claude-code / codex — chatgpt / claude-ai have never
  scored). A bare `scored_at IS NULL` backlog sweep is forbidden
  (r3-pipeline-2); `--score-backlog` is the explicit opt-in.
- unscoreable conversations get a terminal marker (scored_at set, NULL
  scores) so they are attempted once, not retried forever
- verify: dense-NULL post-check over this run's conversations — the known
  silent-failure class (embed server down → unsearchable rows) exits loudly
"""
from __future__ import annotations

import json
import os
import socket
import time

from psycopg2.extras import execute_values

from ..embed.client import EmbedClient
from ..excluded_paths import EXCLUDED, NOT_EXCLUDED, UNDETERMINED, classify_cwd, classify_cwds
from ..maintenance import assert_not_frozen
from ..security_topic import conversation_is_security_at, store_dominant_topic
from ..parsers._scrub import scrub_text
from ..parsers.codex_history_parser import UnsupportedRollout
from .prose import extract_prose
from .base import (
    BACKUP_CONV,
    BACKUP_GUARD_FAILED,
    BACKUP_POLICY,
    BACKUP_RECONCILE,
    BACKUP_REV,
    BACKUP_TARGET,
    MSG_INSERT_SQL,
    MSG_INSERT_SQL_MULTIUSER,
    IngestContext,
    SourceAdapter,
    backup_host,
    backup_policy,
    database_target,
    execute_conv_upsert,
    incremental_file_parse_has_changes,
    load_excluded_prefixes,
    mac_import_scope,
    session_conv_id,
    source_identity_hash,
    splice_multiuser_conv_cols,
)

SCORE_MODEL = "claude-haiku-4-5-20251001"
SCORE_MAX_TOKENS = 150
MAX_TRANSCRIPT_MSGS = 60
MIN_PROSE_LEN = 20

SCORE_PROMPT = """以下はユーザーとAIの会話の抜粋です。

この会話をスコアリングしてください:
1. 感情強度 (1-10): 会話全体の熱量・没入感
2. AI引っかかり度 (1-10): AIの応答が密度が上がっているか

JSON形式のみで返してください:
{{"intensity": <1-10>, "ai_engagement": <1-10>, "topic": "<一言>"}}

会話:
---
{transcript}
---"""


def _log(msg: str) -> None:
    print(msg, flush=True)


def mark_stored_excluded(conn, conv_id: str, host: str | None = None) -> None:
    """Give an already stored conversation the slug sentinel, and nothing else.

    For a session found excluded after an earlier run stored part of it (it
    moved into the folder, or the folder was excluded later). The sentinel
    keeps the stored part out of injection; no content is added or removed.
    A conversation that is not stored is not created.
    """
    conn.cursor().execute(
        "UPDATE personal.conversations SET project_slug = '__excluded__' "
        "WHERE conv_id = %s AND project_slug IS DISTINCT FROM '__excluded__'"
        + (" AND source_host = %s" if host else ""),
        (conv_id, host) if host else (conv_id,))
    conn.commit()


def run(adapter: SourceAdapter, ctx: IngestContext) -> int:
    """Run the full pipeline for one source. Returns process exit code."""
    assert_not_frozen(ctx.conn)
    host = backup_host()
    if host:
        expected = os.environ.get(BACKUP_CONV, "")
        active = (mac_import_scope() or {}).get(host)
        if (not active or active != os.environ.get(BACKUP_REV)
                or not expected.startswith(f"fleet1:{host}:{adapter.platform}:")):
            return BACKUP_GUARD_FAILED
        try:
            cur = ctx.conn.cursor()
            if (database_target(cur) != os.environ.get(BACKUP_TARGET)
                    or backup_policy(load_excluded_prefixes(cur, require_mac=True))
                    != os.environ.get(BACKUP_POLICY)):
                return BACKUP_GUARD_FAILED
        except Exception:
            return BACKUP_GUARD_FAILED
    conn = ctx.conn
    # The one place that decides what an unreadable exclusion list means: the
    # run stops before any session is read (fail closed). Ingesting unchecked
    # would store exactly what the owner excluded, and a database that cannot
    # answer this SELECT cannot take the INSERTs either, so nothing is lost.
    try:
        cur = conn.cursor()
        prefixes = load_excluded_prefixes(cur, require_mac=bool(host))
    except Exception as ex:  # noqa: BLE001 — any failure means "unknown list"
        conn.rollback()
        _log(f"ingest refused: source={adapter.name} exclusion list unreadable "
             f"({type(ex).__name__}); nothing read, nothing stored")
        return BACKUP_GUARD_FAILED if host else 1

    def skip_excluded(conv_id) -> None:
        # Both exclusion branches end here. A conversation stored by an earlier
        # run (before the session entered the folder, or before the folder was
        # excluded) gets the sentinel; the new part is not embedded or stored.
        if conv_id and conv_id in (ctx.known or ()):
            mark_stored_excluded(conn, conv_id, host)

    item_cwd = getattr(adapter, "item_cwd", None)
    client = EmbedClient(max_length=adapter.embed_params.max_length)
    ingested: list[str] = []
    ok = fail = skipped = excluded = undetermined = 0

    # Slice 2: in multi-user mode every write carries the caller identity so the
    # write-identity trigger accepts it and the read predicate can scope it.
    # SQL shape is constant per run, so resolve it once here.
    mu = ctx.settings.multiuser
    conv_upsert_sql = (splice_multiuser_conv_cols(adapter.conv_upsert_sql)
                       if mu else adapter.conv_upsert_sql)
    msg_insert_sql = MSG_INSERT_SQL_MULTIUSER if mu else MSG_INSERT_SQL

    for item in adapter.discover(ctx):
        # Cheap skip for one-session-per-item sources, on EXCLUDED only: the
        # header or sidecar already names an excluded folder, so the transcript
        # is never parsed. Any other answer from the header decides nothing:
        # the session is parsed and every directory it records is collected
        # before the verdict (below), so later evidence can still exclude it
        # and mark a stored row. A staged session only takes that second path.
        if item_cwd and not host:
            try:
                early = classify_cwd(item_cwd(item), prefixes)
            except Exception:  # noqa: BLE001 — unreadable header: let parse decide
                early = UNDETERMINED
            if early == EXCLUDED:
                try:
                    skip_excluded(item.meta.get("conv_id"))
                except Exception as ex:  # noqa: BLE001 — the skip stands either way
                    conn.rollback()
                    fail += 1
                    _log(f"  FAIL marking a stored excluded session: {type(ex).__name__}")
                excluded += 1
                continue
        # parse() is a generator; a single corrupt/disappeared source file
        # must not abort the whole run (legacy scripts caught per-item and
        # continued). Drive it through an iterator so a raise inside the
        # generator is caught here, not at the for-loop header.
        parsed = adapter.parse(item)
        while True:
            try:
                conv, msgs = next(parsed)
                if host:
                    conv["conv_id"] = session_conv_id(conv["conv_id"])
                    if conv["conv_id"] != expected:
                        return BACKUP_GUARD_FAILED
                    for msg in msgs:
                        msg["conv_id"] = conv["conv_id"]
            except StopIteration:
                break
            except UnsupportedRollout:
                return 65
            except Exception as ex:  # noqa: BLE001 — one bad file, keep going
                fail += 1
                _log(f"  FAIL parsing {getattr(item, 'path', item)}: {ex}")
                break
            progress_only = (
                not msgs
                and getattr(adapter, "progresses_without_messages", False)
            )
            if host and not msgs and expected not in ctx.known:
                # An empty transcript may still yield a conversation header.
                continue
            if not host:
                if not msgs and not progress_only:
                    continue
                if (not incremental_file_parse_has_changes(item, conv.get("msg_count", len(msgs)))
                        or not adapter.should_ingest(conv, ctx)):
                    skipped += 1
                    continue
            try:
                cur = conn.cursor()
                for message in msgs:
                    message["content"] = scrub_text(message["content"])
                if host and expected in ctx.known:
                    # Compare before embedding, including retries after commit but before checkpoint.
                    cur.execute("""
                        SELECT msg_id, role, content FROM personal.messages
                        WHERE conv_id = %s ORDER BY seq, id
                    """, (expected,))
                    previous = cur.fetchall()
                    if previous != [(m["msg_id"], m["role"], m["content"]) for m in msgs[:len(previous)]]:
                        return BACKUP_RECONCILE
                    msgs = msgs[len(previous):]
                # Every source passes here before enrich, embed, upsert and
                # scoring (Codex history carries many sessions per item, so
                # this is its only check). Export sources have no cwd.
                # A source format with no working directory leaves all three
                # keys out and is ingested. A key that is present but empty,
                # relative or malformed is a folder nobody can vouch for: with
                # rows in the table the session is skipped, never ingested.
                if "_exclusion_paths" in conv:
                    verdict = classify_cwds(conv.pop("_exclusion_paths") or (), prefixes)
                elif "_cwd" in conv or "cwd" in conv:
                    verdict = classify_cwd(conv.get("_cwd") or conv.get("cwd"), prefixes)
                else:
                    verdict = NOT_EXCLUDED
                if verdict == UNDETERMINED:
                    undetermined += 1
                    continue
                if verdict == EXCLUDED:
                    skip_excluded(conv["conv_id"])
                    excluded += 1
                    continue
                conv = adapter.enrich(conv, cur)
                if "title" in conv:
                    conv["title"] = scrub_text(conv["title"])
                if host and not msgs:
                    flag = conversation_is_security_at(
                        cur, conv["conv_id"], title=conv.get("title") or "")
                    cur.execute("""
                        UPDATE personal.conversations
                        SET title = %s,
                            project_slug = CASE WHEN project_slug = '__excluded__'
                                                THEN project_slug ELSE %s END,
                            security_topic = %s
                        WHERE conv_id = %s AND source_host = %s
                    """, (conv["title"], conv["project_slug"], flag,
                          conv["conv_id"], host))
                    if cur.rowcount != 1:
                        raise ValueError("backup source host conflict")
                    conn.commit()
                    skipped += 1
                    continue
                # 1. embed (before any write)
                vecs = []
                if msgs:
                    texts = [m["content"] or "" for m in msgs]
                    vecs = client.encode_batch(
                        texts,
                        where=f"ingest.{adapter.name}",
                        batch_size=adapter.embed_params.batch_size,
                        max_length=adapter.embed_params.max_length,
                    )
                    if len(vecs) != len(msgs) or any(v is None for v in vecs):
                        raise ValueError("incomplete embedding batch")
                # Preserve the physical/container origin when multiple agent
                # installations write into one hippocampus. An explicit label
                # is useful for containers whose kernel hostname is ephemeral.
                conv["source_host"] = (os.environ.get("HIPPOCAMPUS_SOURCE_HOST")
                                       or socket.gethostname())
                if mu:
                    conv["tenant_id"] = ctx.settings.tenant_id
                    conv["owner_user_id"] = ctx.settings.user_id
                    # ingest only ever stamps private; sharing is an explicit,
                    # separate action (write-identity trigger enforces this).
                    conv["visibility"] = "private"
                    conv["source_conv_id"] = conv["conv_id"]
                    conv["source_platform"] = conv["platform"]
                    conv["source_adapter"] = adapter.name
                    conv["source_identity_hash"] = source_identity_hash(
                        conv["tenant_id"], conv["owner_user_id"],
                        conv["source_platform"], conv["source_conv_id"])
                # 2. upsert (one tx, per-conversation commit). The flag is a
                # column of this statement, classified from fields already
                # on conv. No read of the stored row.
                execute_conv_upsert(
                    cur, conv_upsert_sql, conv, rewrite_title=bool(host))
                if host and cur.rowcount != 1:
                    raise ValueError("backup source host conflict")
                mu_tail = ((conv["tenant_id"], conv["owner_user_id"]) if mu else ())
                rows = [(m["conv_id"], m["msg_id"], m["role"], m["content"],
                         m.get("content_type", "text"), m.get("ts"), m.get("seq"), v)
                        + mu_tail
                        for m, v in zip(msgs, vecs)]
                if rows:
                    execute_values(cur, msg_insert_sql, rows)
                conn.commit()
                if msgs:
                    ingested.append(conv["conv_id"])
                ok += 1
            except Exception as ex:  # noqa: BLE001 — rollback-and-continue contract
                conn.rollback()
                fail += 1
                _log(f"  FAIL {conv.get('conv_id', '?')}: {ex}")
            if (ok + fail) % 20 == 0 and (ok + fail) > 0:
                _log(f"  {ok + fail} processed (ok={ok} fail={fail})")

    if host and not (ok or skipped or fail or excluded or undetermined) and expected in ctx.known:
        # A valid empty file is a no-op only for an ID absent from the database.
        return BACKUP_RECONCILE
    _log(f"ingest done: source={adapter.name} ok={ok} fail={fail} skipped={skipped}")
    # Counts only: never the path, the title or the session id.
    _log(f"excluded sessions skipped: source={adapter.name} count={excluded}")
    _log(f"{undetermined} sessions skipped: working directory could not be determined "
         f"(source={adapter.name})")

    # 3. score (bounded; optional)
    if adapter.scores and ingested:
        score_run(conn, ctx, ingested)

    # 4. verify (dense-NULL post-check on this run's conversations)
    rc = 0
    if ingested:
        cur = conn.cursor()
        cur.execute("""
            SELECT count(*) FROM personal.messages
            WHERE conv_id = ANY(%s) AND dense IS NULL
        """, (ingested,))
        nulls = cur.fetchone()[0]
        if nulls:
            _log(f"VERIFY FAIL: {nulls} dense-NULL messages in this run's "
                 f"conversations — embed coverage is broken")
            rc = 1
        else:
            _log(f"verify: dense coverage complete for {len(ingested)} conversations")
    # The fetcher advances a staged session only on a clean exit.
    return 1 if fail and (host or not ok) else rc


# ── scoring stage (ported from ingest_new_sessions.py, behavior-identical
#    except: terminal marker for unscoreable convs instead of retry-forever) ─

def score_run(conn, ctx: IngestContext, conv_ids: list[str]) -> None:
    import os

    api_key = (os.environ.get("CF_ANTHROPIC_API_KEY")
               or os.environ.get("ANTHROPIC_API_KEY"))
    if not api_key:
        _log("scoring skipped: no API key (CF_ANTHROPIC_API_KEY / ANTHROPIC_API_KEY)")
        return
    import anthropic
    client = anthropic.Anthropic(api_key=api_key)
    _log(f"scoring {len(conv_ids)} new conversations...")
    cur = conn.cursor()
    for conv_id in conv_ids:
        score_conv(client, conn, cur, conv_id)
        time.sleep(0.3)
    _log("scoring done.")


def score_conv(client, conn, cur, conv_id: str) -> None:
    transcript = build_transcript(cur, conv_id)
    try:
        if not transcript:
            # Terminal marker: attempted once, nothing scoreable. NULL scores +
            # scored_at set, so no future selection ever retries it.
            cur.execute("""
                UPDATE personal.conversations SET scored_at = NOW()
                WHERE conv_id = %s AND scored_at IS NULL
            """, (conv_id,))
            conn.commit()
            return
        msg = client.messages.create(
            model=SCORE_MODEL, max_tokens=SCORE_MAX_TOKENS,
            messages=[{"role": "user",
                       "content": SCORE_PROMPT.format(transcript=transcript)}],
        )
        score = parse_score(msg.content[0].text.strip())
        store_dominant_topic(
            cur, conv_id, intensity=score["intensity"],
            ai_engagement=score["ai_engagement"], topic=score.get("topic", ""))
        conn.commit()
    except Exception as ex:  # noqa: BLE001
        conn.rollback()
        _log(f"  score error {conv_id}: {ex}")


def format_transcript(rows) -> str:
    parts = []
    for role, content in rows:
        if not content or content.strip().startswith("[tool_result"):
            continue
        prose = extract_prose(content, max_chars=400, skip_diff=True)
        if len(prose) < MIN_PROSE_LEN:
            continue
        parts.append(f"[{'USER' if role == 'user' else 'AI'}] {prose}")
    return "\n\n".join(parts).strip()


def build_transcript(cur, conv_id: str) -> str:
    cur.execute("""
        SELECT role, content FROM personal.messages
        WHERE conv_id = %s ORDER BY seq LIMIT %s
    """, (conv_id, MAX_TRANSCRIPT_MSGS))
    return format_transcript(cur.fetchall())


def parse_score(text: str) -> dict:
    s, e = text.find("{"), text.rfind("}") + 1
    if s < 0 or e <= s:
        raise ValueError(f"no JSON object in: {text!r}")
    return json.loads(text[s:e])
