"""Dependency-light constants shared by temporal fact writers and readers."""

FACTS_MODEL = "claude-haiku-4-5-20251001"
PROGRESSIVE_RETRIEVAL_FLAG = "temporal_facts_progressive_retrieval"
PROGRESSIVE_MONITOR_READY_FLAG = "temporal_facts_progressive_monitor_ready"
FULL_RETRIEVAL_FLAG = "temporal_facts_retrieval"
PROGRESSIVE_QUERY_LOCK = "hippocampus:temporal-progressive-read"
PROGRESSIVE_STATEMENT_TIMEOUT_MS = 5_000
PROGRESSIVE_WORK_MEM = "64MB"
PROGRESSIVE_TEMP_FILE_LIMIT = "64MB"
READY_CHECKPOINT_OUTCOMES = ("facts", "no_facts", "no_transcript")

# HNSW recall for dense retrieval.
#
# pgvector's `hnsw.ef_search` default of 40 is too small for this workload.
# Measured on a production corpus:
#
# 1. RECALL. A low ef_search misses true nearest neighbours. The miss is a
#    cliff, not a slope: the returned set can be disjoint from the true one.
# 2. UNDERFILL. An HNSW scan can return fewer rows than `LIMIT k` when
#    k > ef_search. The shortfall depends on the graph traversal, not on a
#    hard cap. An underfilled dense leg is then fused by RRF against a
#    full-length FTS leg, so `ef_search >= LIMIT` is the defensive invariant
#    the floor below exists to guarantee.
#
# Exact search grows linearly with the corpus. ANN with a sane ef_search is
# the option that stays bounded, so the floor is set where the cliff ends.
#
# The ceiling is NOT pgvector's 1000. pgvector scales the HNSW index scan's
# estimated startup cost with ef_search, so past a point the planner drops
# the index for a sequential scan. Results stay correct (a seq scan is exact)
# but cost grows with the corpus, and plan choice is not monotonic in
# ef_search. 400 is the highest value at which the lanes this arming targets
# stay index-served, measured on a production corpus. The floor is 200
# because that is the largest candidate_k any call site asks for.
#
# Deliberately NOT derived from a per-lane recall target. Recall varies by
# probe, so it does not yield one safe global value. Both bounds come from
# the plan shape and from candidate_k.
DENSE_EF_SEARCH_PER_CANDIDATE = 10
DENSE_EF_SEARCH_MIN = 200
DENSE_EF_SEARCH_MAX = 400


def dense_ef_search(candidate_k: int) -> int:
    """ef_search for a candidate pool of `candidate_k` rows.

    Never returns less than `candidate_k` (up to the pgvector ceiling): the
    truncation defect above makes `ef_search >= LIMIT` a correctness invariant,
    not a tuning preference.
    """
    k = max(0, int(candidate_k))
    scaled = max(DENSE_EF_SEARCH_MIN, k * DENSE_EF_SEARCH_PER_CANDIDATE)
    return min(DENSE_EF_SEARCH_MAX, max(scaled, min(k, DENSE_EF_SEARCH_MAX)))


def dense_recall_prefix(candidate_k: int) -> str:
    """`SET LOCAL` prefix to prepend to a dense retrieval statement.

    Prefixing costs zero extra round trips — the setting rides along with the
    query it applies to. #201 shipped a three-statement preamble (force the
    vector library to load, probe pg_settings, then set) which added a round
    trip larger than the query itself. The preamble was
    unnecessary: PostgreSQL accepts `SET` for a dotted name whose extension is
    not yet loaded as a placeholder and applies it when the library loads.
    Verified live on a virgin connection: pg_settings reports the GUC absent,
    `SET LOCAL hnsw.ef_search = 321` is still accepted, and after a halfvec
    cast `SHOW hnsw.ef_search` returns 321.

    The value is formatted from an int, never interpolated from caller input.
    """
    return f"SET LOCAL hnsw.ef_search = {dense_ef_search(candidate_k)};\n"


def apply_dense_recall_floor(cur) -> int:
    """Set the session-wide recall floor on a freshly opened connection.

    A per-call-site prefix cannot cover a call site nobody remembered, and #201
    demonstrated the failure mode: it shipped, was reviewed, and still left
    every other dense lane on the default. Setting the floor once per
    connection covers every lane in the process — including the ingest lineage
    matcher, whose neighbour set decides fact supersession and is therefore the
    one consumer whose recall loss becomes durable state.

    Session-scoped (not `SET LOCAL`) so it survives each transaction on this
    connection, and one round trip amortised against connection setup. Call
    sites that need more than the floor still prefix `dense_recall_prefix`.
    """
    cur.execute(f"SET hnsw.ef_search = {DENSE_EF_SEARCH_MIN}")
    return DENSE_EF_SEARCH_MIN
