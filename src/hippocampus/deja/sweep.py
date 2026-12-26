"""`hippocampus deja sweep` — batch cross-repo duplication audit.


Where the Stop/PreTool advisor answers "am I about to reinvent this ONE function
right now?", `sweep` answers the OTHER question — "the index is built, show me
ALL cross-repo duplication as a ranked cleanup report."

Precision rail (#89 core): EXACT content-sha cross-repo copies (literal
copy-paste, safe to consolidate) are kept in a SEPARATE bucket from
semantic-only near-matches (which may be independent standard-algorithm
implementations — WAV encoder / boto3 client / polite crawler — that MUST be
grep-verified before acting). Each hit carries `kind`, `sim`, and
`occurrences_in_repos` (how many repos actually contain a def of that symbol),
so the consumer never treats a coincidental near-match as a confirmed copy.

This module is read-only over `code.chunks` (via `PG_URL_CODE_READ`) and pure
otherwise; the exact/semantic maths carries no side effects. DB access is
funnelled through `fetch_chunks`, which the CLI layer (and tests) can substitute
so the aggregation runs with no PG at all.
"""
from __future__ import annotations

import os
from collections import defaultdict
from typing import Callable, Sequence

import numpy as np

from .search import SearchUnavailable

# Blocked matmul stride — caps the transient (B, n) similarity SLAB (the float
# buffer) so the full n×n float matrix is never materialised. Note: the result
# collections (sem_pairs / file_pairs / clusters) are still O(#pairs); a
# pathologically self-similar corpus can grow those. The slab is the bounded
# part, not the whole sweep.
_BLOCK = 512

# Degenerate-sha guard for the EXACT path. A single content_sha shared by k
# chunks emits k(k-1)/2 pairs; a hot boilerplate sha (empty __init__, a common
# `if __name__=='__main__'` chunk, a vendored file indexed in many repos) could
# blow that up. Cap per-sha cross-repo enumeration and flag truncation, mirroring
# the bounded-memory intent of _BLOCK on the semantic side.
_MAX_EXACT_PAIRS_PER_SHA = 2000

# Default cosine threshold for a semantic-near cross-repo pair. 0.80 matches the
# #89 CLI contract (the reference script's 0.70 was a docstring/impl mismatch).
DEFAULT_THRESHOLD = 0.80


def _parse_vec(dense_text: str) -> np.ndarray:
    """Parse a pgvector/halfvec ``::text`` form ("[v1,v2,...]") to float32.

    Replaces the reference's ``np.fromstring(..., sep=",")`` — the string-`sep`
    mode of ``np.fromstring`` is deprecated and slated for removal, so it is
    swapped for an explicit split that has no deprecation exposure.
    """
    body = dense_text.strip().strip("[]").strip()
    if not body:
        return np.zeros(0, dtype=np.float32)
    return np.asarray(body.split(","), dtype=np.float32)


def fetch_chunks(
    pg_url: str | None = None,
    *,
    connect: Callable | None = None,
) -> list[tuple]:
    """Read every embedded chunk (+ dense::text) from the code index.

    Rows: ``(chunk_id, repo, path, symbol, kind, start_line, end_line,
    content_sha, dense_text)``. Env resolution + fail-open mirror
    ``search.query_cross_repo``: a missing read-role DSN raises
    ``SearchUnavailable`` rather than leaking a bare KeyError.
    """
    pg_url = pg_url or os.environ.get("PG_URL_CODE_READ", "")
    if not pg_url:
        raise SearchUnavailable("missing_pg_url")
    if connect is None:
        import psycopg2
        connect = psycopg2.connect
    conn = connect(pg_url, connect_timeout=10)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT c.id, f.repo_id, f.path, c.symbol, c.kind,
                   c.start_line, c.end_line, c.content_sha, c.dense::text
            FROM code.chunks c
            JOIN code.files f ON f.file_id = c.file_id
            WHERE c.dense IS NOT NULL
            """
        )
        return cur.fetchall()
    finally:
        conn.close()


def _line_span(start_line, end_line) -> int:
    """Inclusive line count. ``start_line`` is 1-indexed and NOT NULL per
    migration 034, but guard ``None`` explicitly so a 0/None never silently
    zeroes the span (the reference's ``if el and sl`` dropped ``start_line==0``).
    """
    if start_line is None or end_line is None:
        return 0
    return max(0, end_line - start_line + 1)


def run(
    threshold: float = DEFAULT_THRESHOLD,
    *,
    pg_url: str | None = None,
    connect: Callable | None = None,
    rows: Sequence[tuple] | None = None,
) -> dict:
    """Compute the cross-repo duplication report.

    Pass ``rows`` to run entirely in-memory (tests, replay); otherwise chunks
    are read via :func:`fetch_chunks`. Returns a dict with EXACT and SEMANTIC
    hit buckets kept strictly separate (#89 precision rail), plus file-pair and
    union-find cluster views.
    """
    if rows is None:
        rows = fetch_chunks(pg_url, connect=connect)
    rows = list(rows)
    n = len(rows)

    if n == 0:
        return {
            "threshold": threshold, "n_chunks": 0,
            "exact": {"pair_count": 0, "hits": [], "truncated": False},
            "semantic": {"pair_count": 0, "hits": []},
            "file_pairs": [], "clusters": [],
        }

    meta: list[dict] = []
    parsed: list[np.ndarray] = []
    for cid, repo, path, symbol, kind, sl, el, sha, dense in rows:
        meta.append(dict(
            chunk_id=cid, repo=repo, path=path, symbol=symbol, kind=kind,
            start=sl, end=el, sha=sha, lines=_line_span(sl, el),
        ))
        parsed.append(_parse_vec(dense))

    dim = max(len(v) for v in parsed)
    vecs = np.zeros((n, dim), dtype=np.float32)
    for i, v in enumerate(parsed):
        if v.size:
            vecs[i, : v.size] = v
    # Release the raw rows (multi-KB dense::text strings) and the per-chunk
    # parsed arrays now that they are copied into `vecs` — otherwise all three
    # are held at once, ~2-3× the matrix footprint on a large index.
    del rows, parsed

    # L2-normalise so the matmul is cosine. BGE-M3 output is already unit-norm
    # (halfvec_ip_ops), but a zero-norm row would otherwise NaN the block.
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    vecs /= norms

    repos = [m["repo"] for m in meta]

    # symbol def presence across repos — occurrences_in_repos for each hit.
    symbol_repos: dict[str, set] = defaultdict(set)
    for m in meta:
        symbol_repos[m["symbol"]].add(m["repo"])

    def _occurrences(a: dict, b: dict) -> int:
        # For a SEMANTIC hit: distinct repos where either paired symbol name is
        # defined. A high count on a generic name ("main", "fetch") is itself a
        # signal that the near-match may be coincidental, not a real copy.
        # (EXACT hits use exact_repo_count instead — precise sha-group repos.)
        return len(symbol_repos[a["symbol"]] | symbol_repos[b["symbol"]])

    # --- EXACT: identical content_sha spanning >1 repo (literal copy-paste) ---
    # Caveat: content_sha is sha256 of the chunk text AFTER the chunker's
    # CHAR_CAP truncation, so two >CHAR_CAP bodies that agree on their first
    # CHAR_CAP chars collide. For normal-sized functions this is byte-identity;
    # for very large bodies "exact" means "identical up to the cap".
    sha_map: dict[str, list[int]] = defaultdict(list)
    for i, m in enumerate(meta):
        sha_map[m["sha"]].append(i)
    exact_pairs: set[tuple[int, int]] = set()
    exact_truncated = False
    # Precise occurrences for an exact hit = repos actually sharing that sha
    # (not the symbol-name union, which mis-counts renamed copies).
    exact_repo_count: dict[tuple[int, int], int] = {}
    for idxs in sha_map.values():
        group_repos = {meta[i]["repo"] for i in idxs}
        if len(group_repos) < 2:
            continue
        emitted = 0
        capped = False
        for pos_a in range(len(idxs)):
            if capped:
                break
            for pos_b in range(pos_a + 1, len(idxs)):
                a, b = idxs[pos_a], idxs[pos_b]
                if a > b:
                    a, b = b, a
                if meta[a]["repo"] == meta[b]["repo"]:
                    continue
                exact_pairs.add((a, b))
                exact_repo_count[(a, b)] = len(group_repos)
                emitted += 1
                if emitted >= _MAX_EXACT_PAIRS_PER_SHA:
                    exact_truncated = True
                    capped = True
                    break

    # --- SEMANTIC: cosine >= threshold, cross-repo, EXCLUDING exact copies. ---
    # Exact copies reuse the byte-identical dense vector (index.py content_sha
    # embed-reuse), so cosine==1.0 and they would ALSO land here — double
    # counting the same pair in the file-pair aggregation below.
    # Exclude by SHA EQUALITY, not by membership in exact_pairs: the
    # _MAX_EXACT_PAIRS_PER_SHA cap can leave same-sha pairs OUT of exact_pairs,
    # and an `in exact_pairs` test would then misfile those capped copies as
    # semantic-near — violating the disjointness rail AND re-inflating memory
    # the cap was meant to bound (codex cross-family catch).
    sem_pairs: dict[tuple[int, int], float] = {}
    for s in range(0, n, _BLOCK):
        block = vecs[s:s + _BLOCK] @ vecs.T  # (B, n) — full matrix never held
        bi, bj = np.where(block >= threshold)
        for x, j in zip(bi.tolist(), bj.tolist()):
            i = s + x
            if i >= j:
                continue
            if repos[i] == repos[j]:
                continue
            if meta[i]["sha"] == meta[j]["sha"]:  # exact copy → EXACT bucket only
                continue
            sem_pairs[(i, j)] = float(block[x, j])

    # --- per-hit detail, EXACT and SEMANTIC kept in separate lists ---
    exact_hits = []
    for i, j in exact_pairs:
        a, b = meta[i], meta[j]
        exact_hits.append({
            "kind": "exact-copy", "sim": 1.0,
            # repos sharing this content_sha — precise for a literal copy.
            "occurrences_in_repos": exact_repo_count[(i, j)],
            "lines": a["lines"],
            "repo_a": a["repo"], "path_a": a["path"], "symbol_a": a["symbol"],
            "repo_b": b["repo"], "path_b": b["path"], "symbol_b": b["symbol"],
        })
    exact_hits.sort(key=lambda h: -h["lines"])

    semantic_hits = []
    for (i, j), sim in sem_pairs.items():
        a, b = meta[i], meta[j]
        semantic_hits.append({
            "kind": "semantic-near", "sim": round(sim, 4),
            "occurrences_in_repos": _occurrences(a, b),
            "lines": min(a["lines"], b["lines"]),
            "repo_a": a["repo"], "path_a": a["path"], "symbol_a": a["symbol"],
            "repo_b": b["repo"], "path_b": b["path"], "symbol_b": b["symbol"],
        })
    semantic_hits.sort(key=lambda h: -h["sim"])

    # --- file-pair aggregation (copied-module view). Each pair now contributes
    # exactly once: semantic loop OR exact loop, never both. ---
    fp: dict[tuple, dict] = defaultdict(
        lambda: dict(pairs=0, lines=0, best=0.0, exact=0, syms=[]))
    for (i, j), sim in sem_pairs.items():
        a, b = meta[i], meta[j]
        key = tuple(sorted([f"{a['repo']}:{a['path']}", f"{b['repo']}:{b['path']}"]))
        d = fp[key]
        d["pairs"] += 1
        d["lines"] += min(a["lines"], b["lines"])
        d["best"] = max(d["best"], sim)
        if len(d["syms"]) < 6:
            d["syms"].append(f"{a['symbol']}~{b['symbol']}({sim:.2f})")
    for i, j in exact_pairs:
        a, b = meta[i], meta[j]
        key = tuple(sorted([f"{a['repo']}:{a['path']}", f"{b['repo']}:{b['path']}"]))
        d = fp[key]
        d["pairs"] += 1
        d["exact"] += 1
        d["lines"] += a["lines"]
        d["best"] = 1.0
        if len(d["syms"]) < 6:
            d["syms"].append(f"{a['symbol']}=EXACT={b['symbol']}")
    file_pairs = [dict(files=list(k), **v) for k, v in fp.items()]
    file_pairs.sort(key=lambda d: -d["lines"])

    # --- union-find over exact+semantic pairs → cross-repo clusters ---
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for a, b in set(sem_pairs) | exact_pairs:
        union(a, b)

    members_by_root: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        members_by_root[find(i)].append(i)

    # Bucket pair stats by cluster root in a SINGLE pass (was: rescan all
    # sem_pairs + exact_pairs once per cluster → O(clusters × pairs) on exactly
    # the large self-similar corpus this audit targets).
    sims_by_root: dict[int, list[float]] = defaultdict(list)
    for (a, _b), s in sem_pairs.items():
        sims_by_root[find(a)].append(s)
    exact_ct_by_root: dict[int, int] = defaultdict(int)
    for a, _b in exact_pairs:
        exact_ct_by_root[find(a)] += 1

    clusters = []
    for root, members in members_by_root.items():
        if len(members) < 2:
            continue
        cluster_repos = {meta[i]["repo"] for i in members}
        if len(cluster_repos) < 2:
            continue
        pair_sims = sims_by_root.get(root, [])
        exact_ct = exact_ct_by_root.get(root, 0)
        clusters.append(dict(
            repos=sorted(cluster_repos), size=len(members),
            max_sim=round(max(pair_sims), 4) if pair_sims else 1.0,
            exact_copies=exact_ct,
            total_lines=sum(meta[i]["lines"] for i in members),
            members=[dict(repo=meta[i]["repo"], path=meta[i]["path"],
                          symbol=meta[i]["symbol"], kind=meta[i]["kind"],
                          lines=meta[i]["lines"]) for i in members],
        ))
    clusters.sort(key=lambda c: (-c["exact_copies"], -c["total_lines"]))

    return {
        "threshold": threshold, "n_chunks": n,
        "exact": {"pair_count": len(exact_pairs), "hits": exact_hits,
                  "truncated": exact_truncated},
        "semantic": {"pair_count": len(sem_pairs), "hits": semantic_hits},
        "file_pairs": file_pairs, "clusters": clusters,
    }
