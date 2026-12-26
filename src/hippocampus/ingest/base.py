"""SourceAdapter protocol + shared records (plan §3.4, v3).

Per-adapter incremental contracts (documented here on purpose — ordinary
eligibility remains ADAPTER-OWNED, r3-pipeline-5; the shared pipeline only
verifies that a bytes/message truncation probe recovered additional messages):

- claude-code / antigravity / grok: shared item-level diff in discover()
  against the DB (last_file_size / msg_count) — re-yields KNOWN sessions that
  have grown, look truncated (>50KB/msg), or predate last_file_size recording.
- antigravity parses grown files from the saved safe JSONL byte offset.
- kimi: the same file-growth diff, but without bytes/message truncation
  inference because wire.jsonl includes tool payloads that msg_count omits.
  Grown files resume from the saved safe JSONL byte offset; incomplete
  streaming responses retain their first-part offset until step.end.
  Message dedupe relies on ON CONFLICT (conv_id, msg_id) DO NOTHING.
- chatgpt / claude-ai: one-shot ZIP set-diff — should_ingest() drops
  conversations whose conv_id is already known.
- codex: conversation-level message-count diff after parsing the shared
  history stream. New sessions and known sessions with appended messages are
  ingested; unchanged sessions are skipped. Message dedupe relies on
  ON CONFLICT (conv_id, msg_id) DO NOTHING.

Embed params are SOURCE-OWNED: max_length changes truncation and therefore
the vectors themselves; they must never be silently unified (r1-pipeline-9).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Protocol

from ..excluded_paths import cwd_excluded

GIT_TIMEOUT = 1.5
DEFAULT_TRUNCATION_BYTES_PER_MESSAGE = 50_000
BACKUP_TARGET = "HIPPOCAMPUS_BACKUP_TARGET"
BACKUP_POLICY = "HIPPOCAMPUS_BACKUP_POLICY"
BACKUP_CONV = "HIPPOCAMPUS_BACKUP_CONV"
BACKUP_REV = "HIPPOCAMPUS_BACKUP_SCRUBBER"
BACKUP_GUARD_FAILED = 78
BACKUP_RECONCILE = 79


def mac_import_scope() -> dict[str, str] | None:
    """Return approved revisions, {} for explicit withdrawal, or None for a broken decision."""
    path = Path.home() / ".config/hippocampus/import-decision"
    try:
        st = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size > 256 or st.st_nlink != 1):
            return None
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            decision = stream.read(257)
            if (len(decision) != st.st_size or not os.path.samestat(st, os.fstat(stream.fileno()))
                    or path.lstat().st_ctime_ns != st.st_ctime_ns):
                return None
    except OSError:
        return None
    ack = rb" lead-ack=req-(?:[a-f0-9]{32}|\d+-\d+-\d+)\n?"
    if re.fullmatch(rb"import-decision withdrawn" + ack, decision):
        return {}
    approval = re.fullmatch(
        rb"import-decision merged active ([a-z0-9-]+)=([a-f0-9]{40}) ([a-z0-9-]+)=([a-f0-9]{40})"
        + ack, decision)
    if not approval or approval[1] == approval[3]:
        return None
    return {approval[i].decode(): approval[i + 1].decode() for i in (1, 3)}


def database_target(cur) -> str:
    """Bind a backup run to the actual server and database, independent of the DSN."""
    cur.execute("""
        SELECT system_identifier::text, d.oid, d.datname
        FROM pg_catalog.pg_control_system(), pg_catalog.pg_database d
        WHERE d.datname = current_database()
    """)
    cluster, oid, database = cur.fetchone()
    if not (cluster and oid and database):
        raise ValueError("missing database identity")
    return json.dumps([cluster, oid, database])


def backup_host() -> str | None:
    """Only an explicit backup import changes IDs. Local labels stay compatible."""
    if os.environ.get("HIPPOCAMPUS_INGEST_FROM_BACKUP") != "1":
        return None
    host = os.environ.get("HIPPOCAMPUS_SOURCE_HOST", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", host):
        raise ValueError("invalid backup host")
    return host


def session_conv_id(local_id: str) -> str:
    """Use the same key for discovery, resume offsets, and writes."""
    host = backup_host()
    if not host:
        return local_id
    if not re.fullmatch(
        r"(?:(?:claude_code|codex|grok|antigravity):|kimi:session_)"
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", local_id
    ):
        raise ValueError("invalid backup session ID")
    return f"fleet1:{host}:{local_id}"


@dataclass(frozen=True)
class EmbedParams:
    batch_size: int
    max_length: int


@dataclass
class SourceItem:
    """One unit of discovered work (a session file, a ZIP, a history file)."""
    path: Path | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class IngestContext:
    settings: Any            # hippocampus.config.Settings
    conn: Any                # psycopg2 connection (pipeline-owned)
    args: list[str]          # source-specific CLI args (e.g. ZIP path)
    known: dict | set | None = None   # adapter-populated incremental state


def source_item_file_size(item: SourceItem) -> int:
    """Return a cached file size, filling it for direct parse() callers."""
    cached = item.meta.get("file_size")
    if cached is not None:
        return int(cached)
    if item.path is None:
        raise ValueError("file-backed source item requires a path")
    size = item.path.stat().st_size
    item.meta["file_size"] = size
    return size


def incremental_file_parse_has_changes(
    item: SourceItem,
    parsed_msg_count: int,
) -> bool:
    """Return whether a classified file parse found ingestible changes.

    The bytes/message truncation heuristic is deliberately only a probe.  An
    unchanged, legitimately tool-heavy file can trip it forever, so a
    ``truncated`` candidate proceeds only when the fresh parse recovers more
    messages than the database recorded.  New, grown, and legacy files retain
    their existing behavior.
    """
    meta = getattr(item, "meta", {})
    if meta.get("incremental_kind") != "truncated":
        return True
    stored_msg_count = int(meta.get("stored_msg_count") or 0)
    return int(parsed_msg_count) > stored_msg_count


@dataclass
class IncrementalFileBuckets:
    """Classify file-backed session items and retain their one size stat."""

    new: list[SourceItem] = field(default_factory=list)
    grown: list[SourceItem] = field(default_factory=list)
    truncated: list[SourceItem] = field(default_factory=list)
    legacy: list[SourceItem] = field(default_factory=list)

    def add(
        self,
        item: SourceItem,
        conv_id: str,
        known: dict[str, tuple[int, int]],
        *,
        truncation_bytes_per_message: int | None = (
            DEFAULT_TRUNCATION_BYTES_PER_MESSAGE
        ),
    ) -> None:
        conv_id = session_conv_id(conv_id)
        item.meta["conv_id"] = conv_id  # the pipeline's early exclusion skip needs it
        current_size = source_item_file_size(item)
        if conv_id not in known:
            item.meta.update(
                stored_file_size=0,
                stored_msg_count=0,
                incremental_kind="new",
            )
            self.new.append(item)
            return

        stored_size, msg_count = known[conv_id]
        item.meta.update(
            stored_file_size=stored_size,
            stored_msg_count=msg_count,
        )
        if backup_host():
            # A same-width scrub or a rewrite plus append can change an old message.
            # Reparse the entire staged body for comparison on the writing connection.
            item.meta["incremental_kind"] = "staged"
            self.legacy.append(item)
        elif stored_size == 0:
            item.meta["incremental_kind"] = "legacy"
            self.legacy.append(item)
        elif current_size > stored_size:
            item.meta["incremental_kind"] = "grown"
            self.grown.append(item)
        elif (
            truncation_bytes_per_message is not None
            and msg_count > 0
            and stored_size / msg_count > truncation_bytes_per_message
        ):
            item.meta["incremental_kind"] = "truncated"
            self.truncated.append(item)

    def ordered(self) -> Iterator[SourceItem]:
        yield from self.new
        yield from self.grown
        yield from self.truncated
        yield from self.legacy

    def summary(self) -> str:
        return (
            f"new: {len(self.new)} grown: {len(self.grown)} "
            f"truncated?: {len(self.truncated)} legacy: {len(self.legacy)}"
        )


def load_excluded_prefixes(cur, *, require_mac: bool) -> tuple[str, ...]:
    """Check the same prefixes used for slug resolution, including on a fresh ingest connection."""
    cur.execute("SELECT path_prefix FROM personal.conversation_inject_excluded_paths")
    prefixes = tuple(row[0] for row in cur.fetchall())
    if require_mac:
        mirrors = {p.replace("/home/", "/Users/", 1) for p in prefixes if p.startswith("/home/")}
        if not mirrors or not mirrors.issubset(prefixes):
            raise ValueError("incomplete Mac exclusion prefixes")
    return prefixes


def backup_policy(prefixes: tuple[str, ...]) -> str:
    return hashlib.sha256(json.dumps(sorted(prefixes)).encode()).hexdigest()


def mac_excluded(cwd: str, prefixes: tuple[str, ...]) -> bool:
    """Staged (backup) policy on top of the shared rule: unknown is excluded.

    A relative path, or one outside the home of a user named in the table, is
    excluded as well. The folder comparison itself is cwd_excluded().
    """
    def normalized(path):
        absolute = "/" + path.lstrip("/")
        return unicodedata.normalize("NFC", os.path.normpath(absolute).casefold()).rstrip("/") + "/"

    homes = tuple(normalized("/Users/" + home[1]) for p in prefixes
                  if (home := re.match(r"/home/([^/.][^/]*)/", p)))
    path = normalized(cwd)
    return (not cwd.startswith("/") or not path.startswith(homes)
            or cwd_excluded(path, prefixes))


class ProjectSlugResolverMixin:
    """Shared cwd exclusion, git remote, and canonical project-slug lookup."""

    def _slug_state(
        self,
    ) -> tuple[
        dict[str, str | None],
        dict[tuple[str | None, str], str],
    ]:
        if not hasattr(self, "_git_cache"):
            self._git_cache: dict[str, str | None] = {}
            self._slug_cache: dict[tuple[str | None, str], str] = {}
            self._excluded_prefixes: tuple[str, ...] | None = None
        return self._git_cache, self._slug_cache

    def _is_excluded(self, cur, cwd: str | None) -> bool:
        if not cwd:
            return False
        self._slug_state()
        staged = bool(backup_host())
        if self._excluded_prefixes is None:
            # No fallback to an empty list: pipeline.run() already refused the
            # run if this table cannot be read, and a failure here fails the
            # conversation instead of storing it unchecked.
            self._excluded_prefixes = load_excluded_prefixes(cur, require_mac=staged)
        if staged:
            return mac_excluded(cwd, self._excluded_prefixes)
        return cwd_excluded(cwd, self._excluded_prefixes)

    def _git_remote_url(self, cwd: str) -> str | None:
        git_cache, _ = self._slug_state()
        if cwd in git_cache:
            return git_cache[cwd]
        result: str | None = None
        try:
            completed = subprocess.run(
                ["git", "-C", cwd, "config", "--get", "remote.origin.url"],
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT,
            )
            if completed.returncode == 0 and completed.stdout.strip():
                result = completed.stdout.strip()
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            pass
        git_cache[cwd] = result
        return result

    def _resolve_slug(self, cur, cwd: str | None) -> str:
        _, slug_cache = self._slug_state()
        if not cwd:
            return "__unresolved__"
        if self._is_excluded(cur, cwd):
            # Second net only: the pipeline skips an excluded session before
            # enrich(). Reached by an adapter that hides its cwd from the
            # pipeline (no conv["_cwd"] / conv["cwd"]).
            return "__excluded__"
        # A path supplied by another machine must never drive local git -C.
        remote_url = None if backup_host() else self._git_remote_url(cwd)
        basename = Path(cwd).name
        key = (remote_url, basename)
        if key not in slug_cache:
            try:
                cur.execute(
                    "SELECT personal.canonical_project_slug(%s, %s)",
                    (remote_url, basename),
                )
                slug_cache[key] = cur.fetchone()[0]
            except Exception:
                slug_cache[key] = "__unresolved__"
        return slug_cache[key]


# Local slugs keep their original precedence. A staged exclusion is sticky in both directions.
PROJECT_SLUG_UPDATE = """
    CASE WHEN starts_with(EXCLUDED.conv_id, 'fleet1:')
              AND personal.conversations.project_slug IS DISTINCT FROM '__excluded__'
         THEN EXCLUDED.project_slug
         ELSE COALESCE(personal.conversations.project_slug, EXCLUDED.project_slug) END
"""


# Standard message insert shared by every source (column set is identical).
MSG_INSERT_SQL = """
    INSERT INTO personal.messages
        (conv_id, msg_id, role, content, content_type, ts, seq, dense)
    VALUES %s
    ON CONFLICT (conv_id, msg_id) DO NOTHING
"""

# Multi-user (Slice 2): messages carry the owning identity so the read-side
# owner-only predicate can scope the trgm-only branch without a conversation
# join. Two extra trailing values per row (tenant_id, owner_user_id).
MSG_INSERT_SQL_MULTIUSER = """
    INSERT INTO personal.messages
        (conv_id, msg_id, role, content, content_type, ts, seq, dense,
         tenant_id, owner_user_id)
    VALUES %s
    ON CONFLICT (conv_id, msg_id) DO NOTHING
"""

# Identity columns stamped on every conversation INSERT in multi-user mode.
# Order is the splice order for both the column list and the VALUES list.
MULTIUSER_CONV_COLS = (
    "tenant_id", "owner_user_id", "visibility",
    "source_conv_id", "source_platform", "source_adapter", "source_identity_hash",
)


def source_identity_hash(tenant_id: str, owner_user_id: str,
                         source_platform: str, source_conv_id: str) -> str:
    """Python side of the shared digest contract (migration 031 §5).

    Must byte-match personal.multiuser_source_identity_hash():
    sha256(tenant \\x00 owner \\x00 platform \\x00 source_conv_id) as lowercase hex.
    """
    payload = b"\x00".join(
        s.encode("utf-8")
        for s in (tenant_id, owner_user_id, source_platform, source_conv_id)
    )
    return hashlib.sha256(payload).hexdigest()


def splice_multiuser_conv_cols(sql: str) -> str:
    """Add the MULTIUSER_CONV_COLS to a conversation upsert's column + VALUES lists.

    Works on both canonical shapes (DEFAULT_CONV_UPSERT_SQL and the adapters'
    CONV_UPSERT_SQL) by anchoring on the fixed keywords VALUES and ON CONFLICT,
    so the `%(name)s` parens in the VALUES tuple don't confuse the match. The
    ON CONFLICT clause is left untouched: identity columns are immutable per the
    write-identity trigger, so they only need stamping on INSERT.
    """
    cols = ", ".join(MULTIUSER_CONV_COLS)
    vals = ", ".join(f"%({c})s" for c in MULTIUSER_CONV_COLS)
    sql, n1 = re.subn(r"(INSERT INTO personal\.conversations\s*\(.*?)(\)\s*VALUES)",
                      rf"\1, {cols}\2", sql, count=1, flags=re.DOTALL)
    sql, n2 = re.subn(r"(VALUES\s*\(.*?)(\)\s*ON CONFLICT)",
                      rf"\1, {vals}\2", sql, count=1, flags=re.DOTALL)
    if n1 != 1 or n2 != 1:
        raise ValueError("conv upsert SQL shape not spliceable for multi-user")
    return sql


def flagged_conv_upsert(sql: str, *, rewrite_title: bool = False) -> str:
    """Add security_topic to one conversation upsert. No extra statement.

    The caller puts the classification of the fields it already has in
    %(security_topic)s. On conflict the stored flag is OR-ed with that
    value, so a partial row cannot turn a true flag false. rewrite_title
    is the backup host path, which also replaces the title.
    """
    sql, n1 = re.subn(
        r"(INSERT INTO personal\.conversations\s*\(.*?)(\)\s*VALUES)",
        r"\1, security_topic\2", sql, count=1, flags=re.DOTALL)
    sql, n2 = re.subn(
        r"(VALUES\s*\(.*?)(\)\s*ON CONFLICT)",
        r"\1, %(security_topic)s\2", sql, count=1, flags=re.DOTALL)
    if n1 != 1 or n2 != 1:
        raise ValueError("conv upsert SQL shape not spliceable for the security flag")
    assign = ("security_topic = personal.conversations.security_topic "
              "OR EXCLUDED.security_topic")
    if rewrite_title:
        assign = "title = EXCLUDED.title, " + assign
    sql += ", " + assign
    if rewrite_title:
        sql += " WHERE personal.conversations.source_host = EXCLUDED.source_host"
    return sql


def execute_conv_upsert(cur, sql: str, conv: dict, *,
                        rewrite_title: bool = False) -> None:
    """Upsert one conversation, writing the flag in that same statement.

    Migration 048 is required. A missing column is the database error.
    There is no second statement.
    """
    from ..security_topic import conversation_is_security

    conv["security_topic"] = conversation_is_security(
        conv.get("title") or "",
        conv.get("summary_text") or "",
        conv.get("dominant_topic") or "",
    )
    cur.execute(flagged_conv_upsert(sql, rewrite_title=rewrite_title), conv)

# Baseline conversation upsert (chatgpt / claude-ai). Adapters with extra
# columns (claude-code: last_file_size + project_slug; codex: SQL-side slug
# resolution) declare their own conv_upsert_sql — the pipeline executes
# whatever the adapter declares with the conv dict as parameters.
DEFAULT_CONV_UPSERT_SQL = """
    INSERT INTO personal.conversations
        (conv_id, platform, title, started_at, ended_at, msg_count, model, source_host)
    VALUES (%(conv_id)s, %(platform)s, %(title)s, %(started_at)s,
            %(ended_at)s, %(msg_count)s, %(model)s, %(source_host)s)
    ON CONFLICT (conv_id) DO UPDATE SET
        msg_count = EXCLUDED.msg_count,
        ended_at  = EXCLUDED.ended_at,
        source_host = COALESCE(personal.conversations.source_host, EXCLUDED.source_host)
"""


class SourceAdapter(Protocol):
    name: str                 # CLI name: "claude-code", "chatgpt", ...
    platform: str             # personal.conversations.platform value
    embed_params: EmbedParams
    scores: bool              # True → pipeline runs the Haiku scoring stage
    conv_upsert_sql: str

    def discover(self, ctx: IngestContext) -> Iterable[SourceItem]:
        """Yield work units. DB reads via ctx.conn are allowed (and expected
        for incremental sources); writes are not."""
        ...

    def parse(self, item: SourceItem) -> Iterator[tuple[dict, list[dict]]]:
        """Yield (conv, msgs). The pipeline also scrubs content before embedding and insertion.

        A session's working directory goes in conv["_cwd"] (or conv["cwd"]):
        the pipeline reads it there to skip excluded folders (#316). The key
        being present with no usable value means "this session's folder could
        not be determined" and the session is skipped while exclusions exist;
        only a source format that never records a working directory leaves
        both keys out. conv["_exclusion_paths"] (a list) replaces the single
        cwd for that check when a session names several directories.

        A one-session-per-item adapter may also define item_cwd(item) so the
        pipeline can skip an excluded session without parsing the file. Only
        EXCLUDED is acted on there; everything else is decided after parse().
        """
        ...

    def enrich(self, conv: dict, cur) -> dict:
        """Per-conversation DB-read enrichment (slug resolution etc.)."""
        return conv

    def should_ingest(self, conv: dict, ctx: IngestContext) -> bool:
        """Adapter-owned conversation-level skip (see module docstring)."""
        return True
