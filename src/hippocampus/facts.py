"""Temporal-facts archive and rollback operator commands."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import math
from pathlib import Path
from typing import Any

import psycopg2
from psycopg2.extensions import parse_dsn

DIGEST_ALGO = "chunkfold-md5-v4"
VERIFIER_IDENTITY = "temporal-facts-digest-manifest-v2"
PACKAGE_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = PACKAGE_DIR / "digest_manifest.json"
DOWN_PATH = PACKAGE_DIR / "migrations/039_temporal_facts_down.sql"
TABLES = (
    "personal.extracted_facts",
    "personal.fact_update_decisions",
    "personal.fact_extraction_state",
    "personal.fact_disputes",
    "personal.fact_cascade_repairs",
    "personal.fact_run_progress",
)

RECEIPT_DDL = """
CREATE TABLE IF NOT EXISTS personal.fact_archive_receipts (
    id BIGSERIAL PRIMARY KEY,
    purpose TEXT NOT NULL,
    archive_path TEXT NOT NULL,
    facts_rows BIGINT NOT NULL,
    decisions_rows BIGINT NOT NULL,
    extraction_state_rows BIGINT NOT NULL,
    disputes_rows BIGINT NOT NULL,
    cascade_repairs_rows BIGINT NOT NULL,
    run_progress_rows BIGINT NOT NULL,
    facts_digest TEXT NOT NULL,
    decisions_digest TEXT NOT NULL,
    extraction_state_digest TEXT NOT NULL,
    disputes_digest TEXT NOT NULL,
    cascade_repairs_digest TEXT NOT NULL,
    digest_algo TEXT NOT NULL,
    chunk_rows INT NOT NULL,
    verify_seconds_measured NUMERIC NOT NULL,
    verify_peak_rss_bytes BIGINT NOT NULL,
    verify_temp_bytes BIGINT NOT NULL,
    verify_timeout_ms INT NOT NULL,
    lock_timeout_ms INT NOT NULL,
    verify_work_mem TEXT NOT NULL,
    verify_temp_file_limit TEXT NOT NULL,
    recovery_window_seconds INT NOT NULL,
    archive_sha256 TEXT NOT NULL,
    archive_generation TEXT NOT NULL,
    verifier_identity TEXT NOT NULL,
    digest_manifest_sha256 TEXT NOT NULL,
    verified BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def _dsn(value: str | None) -> str:
    dsn = value or os.environ.get("PG_URL")
    if not dsn:
        raise ValueError("--db-url or PG_URL is required")
    return dsn


def _manifest_sha() -> str:
    return hashlib.sha256(MANIFEST_PATH.read_bytes()).hexdigest()


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pg_env(dsn: str) -> dict[str, str]:
    parsed = parse_dsn(dsn)
    env = os.environ.copy()
    mapping = {
        "host": "PGHOST",
        "port": "PGPORT",
        "dbname": "PGDATABASE",
        "user": "PGUSER",
        "password": "PGPASSWORD",
        "sslmode": "PGSSLMODE",
    }
    for key, env_key in mapping.items():
        if key in parsed:
            env[env_key] = parsed[key]
    return env


def _load_verifier() -> Any:
    from . import digest_manifest

    return digest_manifest


def _create_sealed_memfd(path: Path) -> int:
    if not hasattr(os, "memfd_create"):
        raise RuntimeError("sealed rollback requires Linux memfd_create")
    fd = os.memfd_create("temporal-facts-039-archive", os.MFD_ALLOW_SEALING)
    try:
        with path.open("rb") as source, os.fdopen(os.dup(fd), "wb") as target:
            shutil.copyfileobj(source, target, length=1024 * 1024)
            target.flush()
            os.fsync(target.fileno())
        seals = (
            fcntl.F_SEAL_WRITE
            | fcntl.F_SEAL_SHRINK
            | fcntl.F_SEAL_GROW
            | fcntl.F_SEAL_SEAL
        )
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, seals)
        return fd
    except Exception:
        os.close(fd)
        raise


def _hash_fd(fd: int) -> str:
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    os.lseek(fd, 0, os.SEEK_SET)
    return digest.hexdigest()


def _durable_recovery_path(archive_path: Path, expected_sha: str) -> Path:
    """Return the content-addressed recovery artifact independent of the source."""
    # archive_path is the immutable file inside archive's chmod-0555 sealed
    # generation directory. The recovery generation must be its sibling:
    # placing it inside that directory is both the same protection domain and
    # impossible without relaxing the source directory's write protection.
    store_parent = archive_path.parent.parent
    return (
        store_parent
        / f".temporal-facts-recovery-{expected_sha}"
        / f"{expected_sha}.dump"
    )


def _publish_generation_from_fd(
    sealed_fd: int, recovery_dir: Path, recovery_path: Path, expected_sha: str
) -> None:
    """Write, verify, and atomically publish the sealed bytes into the directory.

    On any failure the directory is left carrying no generation: the pending
    temp file and an already-replaced target are both removed before the error
    escapes, so a caller can never mistake a partial write for a usable
    artifact. The caller owns the directory itself.
    """
    temp_fd, raw_temp = tempfile.mkstemp(prefix=".pending-", dir=recovery_dir)
    temp_path: Path | None = Path(raw_temp)
    published = False
    try:
        os.lseek(sealed_fd, 0, os.SEEK_SET)
        with os.fdopen(temp_fd, "wb") as target:
            while True:
                chunk = os.read(sealed_fd, 1024 * 1024)
                if not chunk:
                    break
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        os.lseek(sealed_fd, 0, os.SEEK_SET)
        if _hash_file(temp_path) != expected_sha:
            raise RuntimeError("durable recovery copy failed verification")
        os.chmod(temp_path, 0o444)
        os.replace(temp_path, recovery_path)
        temp_path = None
        published = True
        dir_fd = os.open(recovery_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        os.chmod(recovery_dir, 0o555)
        parent_fd = os.open(recovery_dir.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    except Exception:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        if published:
            try:
                os.chmod(recovery_dir, 0o700)
            except OSError:
                pass
            recovery_path.unlink(missing_ok=True)
        raise


def _republish_sealed_recovery(
    sealed_fd: int, recovery_path: Path, expected_sha: str
) -> None:
    """Restore the durable generation from the still-sealed bytes.

    Only reachable after the destructive COMMIT, where refusing is not an
    option: the rollback already happened and this artifact is the sole path
    back. The memfd is sealed F_SEAL_WRITE, so it remains authoritative even
    when the published copy has been tampered with.
    """
    recovery_dir = recovery_path.parent
    if recovery_dir.is_symlink():
        raise RuntimeError("durable recovery directory must not be a symlink")
    os.chmod(recovery_dir, 0o700)
    try:
        recovery_path.unlink(missing_ok=True)
        _publish_generation_from_fd(
            sealed_fd, recovery_dir, recovery_path, expected_sha
        )
    except Exception:
        try:
            os.chmod(recovery_dir, 0o555)
        except OSError:
            pass
        raise
    if _hash_file(recovery_path) != expected_sha:
        raise RuntimeError("republished durable recovery failed verification")


def _persist_sealed_recovery(
    sealed_fd: int, archive_path: Path, expected_sha: str
) -> Path:
    """Durably materialize verified memfd bytes before destructive SQL.

    The generation is content-addressed, atomically published, fsync'd, and
    write-protected in a directory distinct from the receipt's archive_path.
    An existing generation is accepted only if its bytes and protection match.
    """
    recovery_path = _durable_recovery_path(archive_path, expected_sha)
    recovery_dir = recovery_path.parent
    if recovery_dir.is_symlink():
        raise RuntimeError("durable recovery directory must not be a symlink")
    if recovery_path.exists():
        file_mode = stat.S_IMODE(recovery_path.lstat().st_mode)
        dir_mode = stat.S_IMODE(recovery_dir.lstat().st_mode)
        if (
            not recovery_path.is_file()
            or recovery_path.is_symlink()
            or file_mode != 0o444
            or dir_mode != 0o555
            or _hash_file(recovery_path) != expected_sha
        ):
            raise RuntimeError("existing durable recovery generation is invalid")
        return recovery_path
    if recovery_dir.exists():
        raise RuntimeError(
            "durable recovery directory exists without its valid generation"
        )

    created_dir = False
    try:
        recovery_dir.mkdir(mode=0o700)
        created_dir = True
        _publish_generation_from_fd(
            sealed_fd, recovery_dir, recovery_path, expected_sha
        )
    except Exception:
        try:
            if created_dir:
                recovery_dir.rmdir()
        except OSError:
            pass
        raise
    if _hash_file(recovery_path) != expected_sha:
        raise RuntimeError("durable recovery generation changed after publication")
    return recovery_path


def archive(args: argparse.Namespace) -> int:
    if args.chunk_rows <= 0:
        raise ValueError("chunk_rows must be a positive integer")
    dsn = _dsn(args.db_url)
    output = (
        args.output
        if args.output is not None
        else Path.cwd()
        / "artifacts"
        / "temporal_facts"
        / f"039-down-{int(time.time())}.dump"
    ).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError(f"refusing to overwrite archive: {output}")
    verifier = _load_verifier()
    manifest = verifier.load_manifest(MANIFEST_PATH)
    conn = psycopg2.connect(dsn, connect_timeout=10)
    temp_path: Path | None = None
    try:
        conn.set_session(isolation_level="REPEATABLE READ", readonly=False)
        with conn:
            with conn.cursor() as cur:
                cur.execute(RECEIPT_DDL)
                verifier.verify_database(conn, manifest, MANIFEST_PATH)
                verifier.verify_mutation_vectors(manifest)
                cur.execute("SELECT pg_export_snapshot()")
                snapshot = cur.fetchone()[0]
                fd, raw_temp = tempfile.mkstemp(
                    prefix=".temporal-facts-", suffix=".dump", dir=output.parent
                )
                os.close(fd)
                temp_path = Path(raw_temp)
                cmd = [
                    "pg_dump",
                    "--format=custom",
                    "--data-only",
                    f"--snapshot={snapshot}",
                    f"--file={temp_path}",
                ]
                for table in TABLES:
                    cmd.append(f"--table={table}")
                subprocess.run(cmd, env=_pg_env(dsn), check=True)
                archive_sha = _hash_file(temp_path)
                sealed_dir = output.parent / (
                    f".{output.name}.sealed-{archive_sha}"
                )
                sealed_dir.mkdir(mode=0o700)
                sealed_path = sealed_dir / f"{archive_sha}.dump"
                os.chmod(temp_path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
                os.replace(temp_path, sealed_path)
                temp_path = None
                os.chmod(sealed_dir, 0o555)
                output.symlink_to(sealed_path)
                generation = (
                    f"content-sha256:{archive_sha}:dir=0555:file=0444"
                )
                deadline = None
                verify_started = time.monotonic()
                cur.execute(
                    """
                    SELECT
                      (SELECT count(*) FROM personal.extracted_facts),
                      (SELECT count(*) FROM personal.fact_update_decisions),
                      (SELECT count(*) FROM personal.fact_extraction_state),
                      (SELECT count(*) FROM personal.fact_disputes),
                      (SELECT count(*) FROM personal.fact_cascade_repairs),
                      (SELECT count(*) FROM personal.fact_run_progress),
                      personal.fact_digest_facts(%s,%s),
                      personal.fact_digest_decisions(%s,%s),
                      personal.fact_digest_extraction_state(%s,%s),
                      personal.fact_digest_disputes(%s,%s),
                      personal.fact_digest_cascade_repairs(%s,%s)
                    """,
                    (args.chunk_rows, deadline) * 5,
                )
                values = cur.fetchone()
                verify_elapsed = max(time.monotonic() - verify_started, 0.001)
                if (
                    args.lock_timeout_ms / 1000
                    + verify_elapsed * 3
                    + 1
                    > args.recovery_window_seconds
                ):
                    raise RuntimeError(
                        "measured rollback verification does not fit the "
                        "declared recovery window"
                    )
                verify_timeout_ms = max(
                    args.verify_timeout_ms, math.ceil(verify_elapsed * 3000)
                )
                # The verifier and archive bytes are both checked before the
                # receipt is eligible. Re-read after rename to catch truncation.
                verified = _hash_file(sealed_path) == archive_sha
                if not verified:
                    raise RuntimeError("archive hash changed after final rename")
                verifier_pass = (
                    f"{VERIFIER_IDENTITY}:{DIGEST_ALGO}:{_manifest_sha()}"
                )
                # A newly verified archive supersedes older eligible receipts.
                # Stage 0 deliberately refuses ambiguity, so the producer makes
                # the normal refresh path atomic instead of requiring a manual
                # invalidation race between archive and rollback.
                cur.execute(
                    """
                    UPDATE personal.fact_archive_receipts
                       SET verified=FALSE
                     WHERE purpose='039_down' AND verified=TRUE
                    """
                )
                cur.execute(
                    """
                    INSERT INTO personal.fact_archive_receipts (
                      purpose, archive_path, facts_rows, decisions_rows,
                      extraction_state_rows, disputes_rows, cascade_repairs_rows,
                      run_progress_rows, facts_digest, decisions_digest,
                      extraction_state_digest, disputes_digest,
                      cascade_repairs_digest, digest_algo, chunk_rows,
                      verify_seconds_measured, verify_peak_rss_bytes,
                      verify_temp_bytes, verify_timeout_ms, lock_timeout_ms,
                      verify_work_mem, verify_temp_file_limit,
                      recovery_window_seconds, archive_sha256,
                      archive_generation, verifier_identity,
                      digest_manifest_sha256, verified
                    ) VALUES (
                      '039_down',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                      %s,%s,%s,0,0,%s,%s,%s,%s,%s,%s,%s,%s,%s,TRUE
                    ) RETURNING id
                    """,
                    (
                        str(sealed_path),
                        *values,
                        DIGEST_ALGO,
                        args.chunk_rows,
                        verify_elapsed,
                        verify_timeout_ms,
                        args.lock_timeout_ms,
                        args.verify_work_mem,
                        args.verify_temp_file_limit,
                        args.recovery_window_seconds,
                        archive_sha,
                        generation,
                        verifier_pass,
                        _manifest_sha(),
                    ),
                )
                receipt_id = cur.fetchone()[0]
        print(
            json.dumps(
                {
                    "receipt_id": receipt_id,
                    "archive": str(sealed_path),
                    "archive_alias": str(output),
                    "archive_sha256": archive_sha,
                    "archive_generation": generation,
                    "verifier_identity": verifier_pass,
                },
                sort_keys=True,
            )
        )
        return 0
    finally:
        conn.close()
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def rollback(args: argparse.Namespace) -> int:
    dsn = _dsn(args.db_url)
    conn = psycopg2.connect(dsn, connect_timeout=10)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT archive_path, archive_sha256, archive_generation,
                       verifier_identity, digest_manifest_sha256
                  FROM personal.fact_archive_receipts
                 WHERE id=%s AND purpose='039_down' AND verified=TRUE
                   AND created_at > now() - interval '6 hours'
                """,
                (args.receipt_id,),
            )
            rows = cur.fetchall()
        if len(rows) != 1:
            raise RuntimeError(
                f"rollback requires exactly one fresh verified receipt, got {len(rows)}"
            )
        path_s, expected_sha, generation, verifier_id, manifest_sha = rows[0]
    finally:
        conn.close()
    expected_verifier = f"{VERIFIER_IDENTITY}:{DIGEST_ALGO}:{_manifest_sha()}"
    if verifier_id != expected_verifier or manifest_sha != _manifest_sha():
        raise RuntimeError("receipt verifier identity is absent or stale")
    if generation != (
        f"content-sha256:{expected_sha}:dir=0555:file=0444"
    ):
        raise RuntimeError("receipt archive_generation is not sealed-sha identity")
    path = Path(path_s)
    if _hash_file(path) != expected_sha:
        raise RuntimeError("archive bytes do not match receipt before sealing")
    sealed_fd = _create_sealed_memfd(path)
    recovery_path: Path | None = None
    republished = False
    try:
        # The sealed bytes, not the mutable source path, are the authority.
        if _hash_fd(sealed_fd) != expected_sha:
            raise RuntimeError("sealed archive changed before rollback")
        # The destructive transaction is not opened until the correct bytes
        # exist as a verified, fsync'd, separately protected generation.
        recovery_path = _persist_sealed_recovery(sealed_fd, path, expected_sha)
        if _hash_file(recovery_path) != expected_sha:
            raise RuntimeError("durable recovery generation failed preflight")
        down_sql = DOWN_PATH.read_text(encoding="utf-8")
        boundary = "-- ── 1. drop constraints FIRST"
        if boundary not in down_sql:
            raise RuntimeError("down-file pre-DROP boundary marker is missing")
        pre_drop, destructive = down_sql.split(boundary, 1)
        rollback_conn = psycopg2.connect(dsn, connect_timeout=10)
        try:
            with rollback_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT set_config(
                      'hippocampus.rollback_receipt_id',%s,false
                    )
                    """,
                    (str(args.receipt_id),),
                )
                cur.execute(pre_drop)
                # pre_drop ends by taking ACCESS EXCLUSIVE on every archived
                # table, so live schema can no longer drift. Re-run the same
                # gate archive used: the dump only carries the columns that
                # existed when it was taken, so a column added afterwards would
                # be dropped with the table and be absent from the recovery
                # artifact. Archive-time verification cannot cover that window.
                verifier = _load_verifier()
                verifier.verify_database(
                    rollback_conn,
                    verifier.load_manifest(MANIFEST_PATH),
                    MANIFEST_PATH,
                )
                # This is the final pre-DROP boundary: all dry/locked database
                # verification has completed in this exact transaction.
                if _hash_fd(sealed_fd) != expected_sha:
                    raise RuntimeError(
                        "sealed archive changed at final pre-DROP boundary"
                    )
                if _hash_file(recovery_path) != expected_sha:
                    raise RuntimeError(
                        "durable recovery changed at final pre-DROP boundary"
                    )
                # The down file COMMITs inside this statement, so everything
                # after it is post-destruction: refusing is no longer available
                # and the recovery artifact is the only way back.
                cur.execute(boundary + destructive)
        except Exception:
            rollback_conn.rollback()
            raise
        finally:
            rollback_conn.close()
        # Close the final-hash-to-COMMIT window. The sealed fd is still open and
        # F_SEAL_WRITE, so it outranks the published copy: if the durable
        # generation was replaced while the destructive statement ran, restore
        # it from the fd rather than reporting success over a bad artifact.
        if _hash_fd(sealed_fd) != expected_sha:
            raise RuntimeError("sealed archive changed during the destructive commit")
        try:
            intact = _hash_file(recovery_path) == expected_sha
        except OSError:
            # Unlinked or unreadable is the same class of loss as rewritten, and
            # is reachable: the window is wide enough to delete the generation.
            intact = False
        if not intact:
            try:
                _republish_sealed_recovery(sealed_fd, recovery_path, expected_sha)
            except Exception as exc:
                raise RuntimeError(
                    "ROLLBACK COMMITTED but the durable recovery artifact is "
                    f"invalid and could not be republished to {recovery_path}: "
                    f"{exc}. The schema change is already applied; restore from "
                    "the archive generation referenced by the receipt."
                ) from exc
            republished = True
    finally:
        os.close(sealed_fd)
    print(
        "rollback complete with durable recovery "
        f"{recovery_path} sha256:{expected_sha}"
        + (" (republished after post-commit tampering)" if republished else "")
    )
    return 0


def _validate_live_replay_shard(
    *,
    shard_count: int | None,
    shard_index: int | None,
    group_id: str | None,
    conv_id: str | None,
) -> bool:
    from .ingest.extract_facts import validate_temporal_shard

    validate_temporal_shard(shard_count, shard_index)
    sharded = shard_count is not None
    if sharded and shard_count != 4:
        raise ValueError("reviewed sharded replay requires --shard-count 4")
    if sharded and not group_id:
        raise ValueError("--group-id is required for sharded replay")
    if not sharded and group_id:
        raise ValueError("--group-id requires sharded replay")
    if sharded and conv_id:
        raise ValueError("--conv-id is not supported by sharded replay")
    if sharded and os.environ.get(
        "HIPPOCAMPUS_TEMPORAL_REPLAY_GROUP_ID"
    ) != group_id:
        raise ValueError("sharded replay must be launched by the group driver")
    return sharded


def replay(args: argparse.Namespace) -> int:
    """Replay legacy fact-bearing conversations through the temporal applier."""
    from .ingest.db import get_conn, resolve_anthropic_key
    from .ingest.extract_facts import (
        FACTS_MODEL,
        run_temporal_pipeline,
        temporal_replay_conversations,
    )

    platforms = tuple(
        value.strip() for value in args.platforms.split(",") if value.strip()
    )
    if not platforms:
        raise ValueError("--platforms must name at least one platform")
    sharded = _validate_live_replay_shard(
        shard_count=args.shard_count,
        shard_index=args.shard_index,
        group_id=args.group_id,
        conv_id=args.conv_id,
    )
    if args.limit is not None and args.limit > 100 and not args.allow_large_slice:
        raise ValueError(
            "--limit above 100 requires --allow-large-slice after staged review"
        )
    conn = get_conn()
    try:
        if args.conv_id:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                          FROM personal.conversations c
                         WHERE c.conv_id=%s
                           AND c.msg_count>1
                           AND EXISTS (
                               SELECT 1 FROM personal.extracted_facts f
                                WHERE f.conv_id=c.conv_id
                           )
                    ),
                    EXISTS (
                        SELECT 1 FROM personal.fact_extraction_state
                         WHERE conv_id=%s AND model_version=%s
                    )
                    """,
                    (args.conv_id, args.conv_id, FACTS_MODEL),
                )
                eligible, already_processed = cur.fetchone()
            conn.commit()
            if not eligible:
                raise ValueError(
                    "--conv-id is absent, ineligible, or has no legacy facts"
                )
            if already_processed and not args.force:
                print(
                    json.dumps(
                        {
                            "conv_id": args.conv_id,
                            "model_version": FACTS_MODEL,
                            "status": "already_processed",
                            "selected": 0,
                        },
                        sort_keys=True,
                    )
                )
                return 0
            conv_ids = [args.conv_id]
        else:
            conv_ids = temporal_replay_conversations(
                conn,
                platforms,
                args.limit,
                shard_count=args.shard_count,
                shard_index=args.shard_index,
            )
        report = {
            "model_version": FACTS_MODEL,
            "selected": len(conv_ids),
            "first_conv_id": conv_ids[0] if conv_ids else None,
            "last_conv_id": conv_ids[-1] if conv_ids else None,
            "max_classifier_calls": args.max_classifier_calls,
            "max_runtime_seconds": args.max_runtime_seconds,
        }
        if args.dry_run or (not conv_ids and not sharded):
            print(json.dumps(report, sort_keys=True))
            return 0
        with conn.cursor() as cur:
            if sharded:
                cur.execute(
                    """
                    SELECT pg_try_advisory_lock_shared(
                        hashtextextended('hippocampus:temporal-replay-slice',0)
                    )
                    """
                )
                if not bool(cur.fetchone()[0]):
                    raise RuntimeError(
                        "an unsharded temporal replay slice is already running"
                    )
                lane_lock = (
                    "hippocampus:temporal-replay-slice:"
                    f"{args.shard_index}/{args.shard_count}"
                )
                cur.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
                    (lane_lock,),
                )
                if not bool(cur.fetchone()[0]):
                    raise RuntimeError(
                        "another temporal replay worker owns this shard"
                    )
            else:
                cur.execute(
                    """
                    SELECT pg_try_advisory_lock(
                        hashtextextended('hippocampus:temporal-replay-slice',0)
                    )
                    """
                )
                if not bool(cur.fetchone()[0]):
                    raise RuntimeError(
                        "another temporal replay slice is already running"
                    )
        conn.commit()
        if args.max_classifier_calls is None:
            raise ValueError("--max-classifier-calls is required for live replay")
        api_key = resolve_anthropic_key()
        if not api_key:
            raise ValueError(
                "ANTHROPIC_API_KEY_INGEST / CF_ANTHROPIC_API_KEY is required"
            )
        import anthropic

        client = anthropic.Anthropic(
            api_key=api_key,
            timeout=min(120.0, max(1.0, args.max_runtime_seconds / 2)),
        )
        try:
            result = run_temporal_pipeline(
                client,
                conn,
                platforms=platforms,
                limit=len(conv_ids),
                max_classifier_calls=max(0, args.max_classifier_calls),
                max_runtime_seconds=max(1, args.max_runtime_seconds),
                claim_ttl_seconds=max(1, args.claim_ttl_seconds),
                conv_ids_override=conv_ids,
                shard_count=args.shard_count,
                shard_index=args.shard_index,
                progress_detail=(
                    {
                        "group_id": args.group_id,
                        "shard_count": args.shard_count,
                        "shard_index": args.shard_index,
                    }
                    if sharded
                    else None
                ),
            )
        except Exception:
            run_id = os.environ.get("HIPPOCAMPUS_FACT_RUN_ID")
            if run_id:
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE personal.fact_run_progress
                           SET stage='failed',status='failed',
                               last_progress_at=now()
                         WHERE run_id=%s AND status='running'
                        """,
                        (run_id,),
                    )
                conn.commit()
            raise
        print(json.dumps({**report, **result}, sort_keys=True))
        return 0 if result["status"] == "done" else 1
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hippocampus facts")
    sub = parser.add_subparsers(dest="command", required=True)
    archive_parser = sub.add_parser("archive")
    archive_parser.add_argument("--for-down", action="store_true", required=True)
    archive_parser.add_argument("--db-url")
    archive_parser.add_argument("--output", type=Path)
    archive_parser.add_argument("--chunk-rows", type=int, default=50_000)
    archive_parser.add_argument("--verify-timeout-ms", type=int, default=120_000)
    archive_parser.add_argument("--lock-timeout-ms", type=int, default=5_000)
    archive_parser.add_argument("--verify-work-mem", default="64MB")
    archive_parser.add_argument("--verify-temp-file-limit", default="1GB")
    archive_parser.add_argument("--recovery-window-seconds", type=int, required=True)
    rollback_parser = sub.add_parser("rollback")
    rollback_parser.add_argument("--db-url")
    rollback_parser.add_argument("--receipt-id", type=int, required=True)
    replay_parser = sub.add_parser("replay")
    replay_parser.add_argument(
        "--platforms",
        default="claude_code,chatgpt,claude_ai,codex",
    )
    replay_parser.add_argument("--limit", type=int, default=100)
    replay_parser.add_argument("--conv-id")
    replay_parser.add_argument("--force", action="store_true")
    replay_parser.add_argument("--allow-large-slice", action="store_true")
    replay_parser.add_argument("--dry-run", action="store_true")
    replay_parser.add_argument("--max-classifier-calls", type=int)
    replay_parser.add_argument("--max-runtime-seconds", type=int, default=3600)
    replay_parser.add_argument("--claim-ttl-seconds", type=int, default=900)
    replay_parser.add_argument("--shard-count", type=int)
    replay_parser.add_argument("--shard-index", type=int)
    replay_parser.add_argument("--group-id")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "archive":
            return archive(args)
        if args.command == "replay":
            return replay(args)
        return rollback(args)
    except (ValueError, FileExistsError, RuntimeError, OSError, psycopg2.Error,
            subprocess.CalledProcessError) as exc:
        print(f"facts {args.command} failed: {exc}", file=sys.stderr)
        return 1
