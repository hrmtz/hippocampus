"""deja-code same-repo local mode.

Searches only inside the git root of an edited file, on this machine. Nothing
here may touch the network: imports are stdlib + chunker/policy only, and the
index stores no function bodies and no embeddings (paths, symbol names, line
numbers, content_sha and hashed token 3-grams).

  python -m hippocampus.deja.local refresh <git-root>   # background builder
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass

from hippocampus.deja.chunker import EXT_LANG, chunk_source
from hippocampus.deja.policy import MAX_FILE_BYTES, content_is_secret, path_allowed

MIN_GRAMS = 30            # smaller chunks (class headers, one-liners) are noise
SYMBOL_CAP = 200
STALE_SECONDS = 15 * 60   # hook kicks a background refresh past this age
BUILD_SECONDS = 300       # one builder run's time cap; next run resumes
GC_SECONDS = 30 * 86400   # unused indexes older than this are removed
BUSY_MS = 500
_TOKEN = re.compile(r"[^\W\d]\w*|\$\w*|\d+|[^\w\s]")


@dataclass(frozen=True)
class LocalHit:
    proposed_index: int
    chunk_id: int
    path: str
    symbol: str
    start_line: int
    similarity: float


class LocalUnavailable(RuntimeError):
    """Expected fail-open condition, exposed only as a reason code."""


# The repo is untrusted input: never let its config run programs (fsmonitor,
# hooks) when we only read from it.
_GIT = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
_GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}


def _git(args: list[str], *, timeout: float, text: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run([*_GIT, *args], capture_output=True, text=text, timeout=timeout,
                          check=False, env={**os.environ, **_GIT_ENV})


def cache_root() -> str:
    return os.environ.get("HIPPOCAMPUS_DEJA_LOCAL_DIR") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "deja_code")


def git_root(path: str, *, timeout: float = 2.0) -> str | None:
    """Real path of the git toplevel containing ``path`` (file or dir)."""
    directory = path if os.path.isdir(path) else os.path.dirname(path)
    while directory and not os.path.isdir(directory):  # a not-yet-created parent
        parent = os.path.dirname(directory)
        directory = "" if parent == directory else parent
    if not directory:
        return None
    try:
        proc = _git(["-C", directory, "rev-parse", "--show-toplevel"],
                    timeout=timeout, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode or not proc.stdout.strip():
        return None
    return os.path.realpath(proc.stdout.strip())


def index_dir(root: str) -> str:
    key = hashlib.sha256(os.path.realpath(root).encode()).hexdigest()[:20]
    return os.path.join(cache_root(), key)


def sketch(text: str) -> list[int]:
    """Hashed token 3-grams; empty below MIN_GRAMS. Chunks are <= 6000 chars
    (chunker CHAR_CAP), so the full set is kept and Jaccard is exact."""
    tokens = _TOKEN.findall(text)
    grams = {
        int.from_bytes(hashlib.blake2b("\x1f".join(tokens[i:i + 3]).encode(),
                                       digest_size=8).digest(), "big", signed=True)
        for i in range(max(0, len(tokens) - 2))
    }
    return sorted(grams) if len(grams) >= MIN_GRAMS else []


def _private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def _connect(directory: str) -> sqlite3.Connection:
    db = os.path.join(directory, "index.sqlite")
    fd = os.open(db, os.O_RDWR | os.O_CREAT, 0o600)
    os.close(fd)
    conn = sqlite3.connect(db, timeout=BUSY_MS / 1000, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout={BUSY_MS}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, mtime_ns INT, size INT);
        CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, path TEXT NOT NULL,
            symbol TEXT, kind TEXT, start_line INT, end_line INT, content_sha TEXT, n INT);
        CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
        CREATE TABLE IF NOT EXISTS postings(h INTEGER, chunk_id INTEGER,
            PRIMARY KEY (h, chunk_id)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS postings_chunk ON postings(chunk_id);
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
    """)
    for suffix in ("-wal", "-shm"):
        try:
            os.chmod(db + suffix, 0o600)
        except OSError:
            pass
    return conn


def _touch_meta(directory: str, root: str) -> None:
    path = os.path.join(directory, "meta.json")
    try:
        with open(path, encoding="utf-8") as handle:
            meta = json.load(handle)
    except (OSError, ValueError):
        meta = {"root": root, "created": time.time()}
    meta["last_used"] = time.time()
    tmp = f"{path}.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(meta, handle)
    os.replace(tmp, path)


def _rows(rel: str, data: bytes) -> list[tuple[tuple, list[int]]]:
    """Chunk outside any transaction; secret-guarded, no bodies kept."""
    rows = []
    if content_is_secret(rel):
        return rows
    for chunk in chunk_source(data, rel.rsplit(".", 1)[-1].lower()):
        if content_is_secret(chunk.content) or content_is_secret(chunk.symbol):
            continue
        grams = sketch(chunk.content)
        if grams:
            rows.append(((rel, chunk.symbol[:SYMBOL_CAP], chunk.kind, chunk.start_line,
                          chunk.end_line, chunk.content_sha, len(grams)), grams))
    return rows


def _replace_file(conn: sqlite3.Connection, root: str, rel: str,
                  got: tuple[bytes, int, int] | None,
                  seen: tuple[int, int] | None = None) -> None:
    """Replace one file's rows in its own transaction (``got=None`` deletes).

    The file is re-stat'ed inside the transaction against what the caller saw
    (``got``'s stat, or ``seen`` for a delete): if it changed meanwhile, nothing
    is written, so a slow builder cannot overwrite or delete a newer hook
    upsert (the next refresh sees the new mtime).
    """
    rows = _rows(rel, got[0]) if got else []
    expected = got[1:] if got else seen
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _stat(os.path.join(root, rel)) != expected:
            conn.execute("ROLLBACK")
            return
        ids = [row[0] for row in conn.execute("SELECT id FROM chunks WHERE path=?", (rel,))]
        conn.executemany("DELETE FROM postings WHERE chunk_id=?", [(i,) for i in ids])
        conn.execute("DELETE FROM chunks WHERE path=?", (rel,))
        conn.execute("DELETE FROM files WHERE path=?", (rel,))
        if got:
            for values, grams in rows:
                cur = conn.execute(
                    "INSERT INTO chunks(path, symbol, kind, start_line, end_line, content_sha, n)"
                    " VALUES (?,?,?,?,?,?,?)", values)
                conn.executemany("INSERT OR IGNORE INTO postings VALUES (?,?)",
                                 [(h, cur.lastrowid) for h in grams])
            conn.execute("INSERT INTO files VALUES (?,?,?)", (rel, got[1], got[2]))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _eligible(rel: str) -> bool:
    return path_allowed(rel) and rel.rsplit(".", 1)[-1].lower() in EXT_LANG


def _ignored(root: str, rel: str, timeout: float = 2.0) -> bool:
    try:
        proc = _git(["-C", root, "check-ignore", "-q", "--", rel], timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return True
    return proc.returncode != 1  # 0 = ignored, 128 = error: refuse either way


def _stat(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _inside(root: str, path: str) -> bool:
    """Regular non-symlink file whose real path stays inside ``root`` (index.py rule)."""
    if os.path.islink(path) or not os.path.isfile(path):
        return False
    return (os.path.realpath(path) + os.sep).startswith(os.path.realpath(root) + os.sep)


def _read(root: str, path: str) -> tuple[bytes, int, int] | None:
    stat = _stat(path)
    if stat is None or stat[1] > MAX_FILE_BYTES or not _inside(root, path):
        return None
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except OSError:
        return None
    return data, stat[0], stat[1]


def has_index(root: str) -> bool:
    return os.path.exists(os.path.join(index_dir(root), "index.sqlite"))


def query(root: str, items: list[tuple[str, object]], *, deadline: float,
          top_k: int = 3, live_symbols: dict[str, set[str]] | None = None) -> list[LocalHit]:
    """Search the local index of ``root`` for each (abs_path, Chunk) item.

    The index still holds the pre-edit state of the edited file, so its own old
    version is excluded: same path and either the same symbol or a symbol that
    no longer exists in that file (renamed, moved or rewritten).
    ``live_symbols`` maps abs_path to the symbols now in that file.

    Kicks a background refresh when the index is missing or stale; a missing
    index is a fail-open ``local_index_building``.
    """
    directory = index_dir(root)
    if not os.path.exists(os.path.join(directory, "index.sqlite")):
        spawn_refresh(root)
        raise LocalUnavailable("local_index_building")
    conn = _connect(directory)
    try:
        row = conn.execute("SELECT v FROM meta WHERE k='refreshed_at'").fetchone()
        if not row or time.time() - float(row[0]) > STALE_SECONDS:
            spawn_refresh(root)
        hits: list[LocalHit] = []
        for index, (path, chunk) in enumerate(items):
            if time.monotonic() >= deadline:
                break
            grams = sketch(chunk.content)
            if not grams:
                continue
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            live = (live_symbols or {}).get(path, set())
            marks = ",".join("?" * len(grams))
            rows = conn.execute(
                f"""SELECT c.id, c.path, c.symbol, c.start_line, c.end_line, c.n, m.inter
                    FROM (SELECT chunk_id, COUNT(*) AS inter FROM postings
                          WHERE h IN ({marks}) GROUP BY chunk_id) m
                    JOIN chunks c ON c.id = m.chunk_id""", grams).fetchall()
            scored = []
            for cid, hpath, symbol, start, end, n, inter in rows:
                if hpath == rel and (symbol == chunk.symbol[:SYMBOL_CAP]
                                     or symbol not in live):
                    continue  # the pre-edit version of what is being written
                scored.append((inter / (len(grams) + n - inter), cid, hpath, symbol, start))
            scored.sort(reverse=True)
            hits.extend(LocalHit(index, cid, hpath, symbol, start, sim)
                        for sim, cid, hpath, symbol, start in scored[:top_k])
        _touch_meta(directory, root)
        return hits
    finally:
        conn.close()


def upsert(root: str, paths: list[str], *, deadline: float) -> None:
    """Index the files just written (after the query). Best-effort."""
    directory = index_dir(root)
    if not has_index(root):
        return
    conn = _connect(directory)
    try:
        for path in paths:
            remaining = deadline - time.monotonic()
            if remaining < 0.5:
                return
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            if not _eligible(rel) or _ignored(root, rel, timeout=min(2.0, remaining / 2)):
                continue
            got = _read(root, path)
            try:
                _replace_file(conn, root, rel, got, None if got else _stat(path))
            except sqlite3.OperationalError:
                return  # busy: the next builder run picks it up
    finally:
        conn.close()


def spawn_refresh(root: str) -> None:
    """Start a detached builder; never waits on it."""
    src = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = [src] + [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    try:
        # -P and a fixed cwd: the edited repo's cwd must not shadow our package
        subprocess.Popen(
            [sys.executable, "-P", "-m", "hippocampus.deja.local", "refresh", root],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True, cwd="/",
            env={**os.environ, "PYTHONPATH": os.pathsep.join(path)},
        )
    except OSError:
        pass


def refresh(root: str, *, time_cap: float = BUILD_SECONDS) -> str:
    root = os.path.realpath(root)
    if git_root(root) != root:
        return "not_git_root"
    directory = index_dir(root)
    os.makedirs(cache_root(), mode=0o700, exist_ok=True)  # never chmod a shared dir
    _private_dir(directory)
    lock_fd = os.open(os.path.join(directory, "builder.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        _touch_meta(directory, root)  # before gc, so a long-unused index is not swept mid-build
        started = time.monotonic()
        gc()
        proc = _git(["-C", root, "ls-files", "-z"], timeout=30)
        if proc.returncode:
            return "git_error"
        tracked = [p for p in proc.stdout.decode("utf-8", "replace").split("\0")
                   if p and _eligible(p)]
        conn = _connect(directory)
        try:
            known = {p: (m, s) for p, m, s in conn.execute("SELECT * FROM files")}
            # untracked files indexed by the hook stay while they exist and are not ignored
            keep = set(tracked)
            done = True
            for rel in sorted(set(known) - keep):
                if time.monotonic() - started > time_cap:
                    done = False
                    break
                path = os.path.join(root, rel)
                if _inside(root, path) and not _ignored(root, rel):
                    keep.add(rel)
                else:
                    _replace_file(conn, root, rel, None, _stat(path))
            for rel in sorted(keep) if done else ():
                if time.monotonic() - started > time_cap:
                    done = False
                    break
                path = os.path.join(root, rel)
                stat = _stat(path)
                if stat is not None and known.get(rel) == stat:
                    continue  # unchanged: stat only, so a resumed run skips ahead fast
                got = _read(root, path)
                if got is None and rel not in known:
                    continue
                _replace_file(conn, root, rel, got, None if got else stat)
            if done:
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('refreshed_at', ?)",
                             (str(time.time()),))
        finally:
            conn.close()
        _touch_meta(directory, root)
        return "done" if done else "partial"
    finally:
        os.close(lock_fd)


def gc(now: float | None = None) -> list[str]:
    """Remove indexes whose checkout is gone or that went unused for 30 days.

    Only touches entries that look like ours (20-hex name holding index.sqlite
    and meta.json whose root hashes back to that name) and whose builder lock
    is free, so a mis-set cache dir or a running builder is left alone.
    """
    now = time.time() if now is None else now
    removed = []
    base = cache_root()
    try:
        entries = os.listdir(base)
    except OSError:
        return removed
    for name in entries:
        directory = os.path.join(base, name)
        if not re.fullmatch(r"[0-9a-f]{20}", name) or os.path.islink(directory) \
                or not os.path.isfile(os.path.join(directory, "index.sqlite")):
            continue
        try:
            with open(os.path.join(directory, "meta.json"), encoding="utf-8") as handle:
                meta = json.load(handle)
            root = meta["root"]
            stale = now - float(meta.get("last_used", 0)) > GC_SECONDS
        except (OSError, ValueError, KeyError, TypeError):
            continue  # mid-creation or foreign: leave it
        if index_dir(root) != directory:
            continue
        # .git (dir for a clone, file for a worktree) at the root: no git call,
        # so a slow or failing git never reads as "checkout gone"
        if not stale and os.path.lexists(os.path.join(root, ".git")):
            continue
        try:
            lock_fd = os.open(os.path.join(directory, "builder.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        except OSError:
            continue
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock_fd)
            continue
        shutil.rmtree(directory, ignore_errors=True)
        os.close(lock_fd)
        removed.append(directory)
    return removed


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "refresh":
        try:
            refresh(argv[1])
        except Exception:
            return 1
        return 0
    print("usage: python -m hippocampus.deja.local refresh <git-root>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
