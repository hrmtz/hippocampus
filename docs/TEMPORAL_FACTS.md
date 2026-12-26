# Temporal Facts migration 039

Temporal Facts changes extracted facts from a flat list of statements into a
knowledge-update model that can preserve history, uncertainty, and provenance.

## Status

- Design revision 9 completed cross-family review and moved remaining work into
  executable gates.
- The final reviewed implementation ships in 3.0.0.
- Progressive retrieval and sharded replay ship in 3.1.0. They
  are flag-gated and change nothing until an operator enables them.
- The runner covers scratch apply, down, re-apply, rollback, timeout, digest,
  lock, and race rehearsals. Nothing changes until an operator runs them.
- The migration stays off by default. Retrieval stays disabled until an
  operator passes its gates and enables it.

Do not run migration 039 from a copied SQL command. Use the manifest runner and
its preflight artifact only with explicit operator authorization.

## Why it exists

The current facts layer answers “which distilled statements were extracted?”
It cannot represent:

- a preference that changed;
- a fact that became valid later;
- two incompatible claims that remain unresolved;
- why a successor replaced a predecessor;
- what the system believed at an earlier time.

Deleting or overwriting the old row would make the current answer simple but
destroy the audit trail. Temporal Facts keeps the lineage.

## Model

Each fact belongs to a lineage and carries a validity interval. Update logic
classifies a new observation as an append, prepend, middle insertion, boundary
case, or dispute. The retrieval model can then select lineages and return the
members believed at a requested time.

Supporting records preserve:

- update decisions and their source facts;
- unresolved disputes and members;
- extraction-run state and progress;
- cascade repairs when source conversations are deleted;
- snapshots needed to retain decision provenance.

The design deliberately preserves ambiguity instead of forcing a false winner.

## Migration safety

039 rewrites a large table, backfills temporal metadata, and builds a GiST
constraint in one transaction. The safety envelope therefore includes:

1. **Preflight receipt** — database identity, schema shape, disk/WAL/temp/backup
   headroom, lock state, measured stage durations, and recovery window.
2. **Pinned receipt** — migration 039 binds one exact fresh receipt inside its
   transaction.
3. **Independent limits** — lock wait, table rewrite, and GiST build use
   separate measured bounds.
4. **Out-of-band progress** — a watcher reads stage and receipt fingerprint
   from `application_name`; it never mutates the migration.
5. **Single transaction** — late failure rolls the entire change back.

## Rollback safety

Rollback is content-verified rather than count-only.

- All affected tables are archived from one exported snapshot.
- A versioned column manifest defines exactly which persisted values enter each
  digest.
- Keyset pagination keeps verification memory bounded.
- The archive is stored under a content-addressed read-only path.
- Rollback copies it into a sealed Linux memfd and re-hashes at the final
  pre-drop boundary.
- The down migration accepts exactly one fresh verified receipt.
- Restore is followed by row-count and content-digest checks.

This prevents same-row-count mutations, stale archives, path substitution, and
archive modification during rollback.

## Operator sequence

The implementation and operator tooling ship in 3.0.0, but execution remains
operator-gated. The intended sequence is:

```text
inventory and preflight
  → review preflight.json and measured recovery window
  → take canonical backup
  → create verified 039-down archive
  → start read-only apply watcher
  → hippocampus migrate with the temporal-facts preflight
  → run G1–G11 post-apply gates
  → keep feature flag off until retrieval verification
```

Rollback is a separate explicit command and requires the verified receipt ID.

## Feature activation

Schema application and retrieval activation are separate decisions. Migration
039 seeds `temporal_facts_retrieval = FALSE`. The operator enables it only after
post-apply invariants, retrieval behavior, monitoring, and recovery evidence are
accepted. Until `temporal_facts_retrieval` or
`temporal_facts_progressive_retrieval` is enabled, `search_facts` raises
`temporal facts retrieval is off`.

```bash
psql "$PG_URL" -c "UPDATE personal.feature_flags SET enabled=TRUE WHERE flag_name='temporal_facts_retrieval'"
psql "$PG_URL" -c "UPDATE personal.feature_flags SET enabled=TRUE WHERE flag_name='temporal_facts_progressive_retrieval'"
```

The reader loads `enabled` for those two `flag_name` values and treats a
missing row as false. Migration 039 inserts only `temporal_facts_retrieval`,
so the progressive `UPDATE` changes an existing row and does not create one.
When both are true, retrieval is `full`.

## Retrieval modes

Retrieval resolves two feature flags into one of three modes:

| Mode | When | Behaviour |
| --- | --- | --- |
| `off` | neither flag enabled, or the kill switch | `search_facts` raises `temporal facts retrieval is off`. No compatibility query. |
| `full` | `temporal_facts_retrieval` enabled | temporal lineage query over the whole table |
| `progressive` | only `temporal_facts_progressive_retrieval` enabled | exact ranking over a checkpoint-bounded ready set |

`full` wins when both flags are on, so enabling progressive never downgrades a
database that already serves full retrieval.

Two gates sit ahead of the flags:

- **Kill switch.** `HIPPOCAMPUS_TEMPORAL_FACTS_DISABLE` forces `off` before any
  database read. It fails closed — an unrecognised value is treated as disabled
  rather than ignored.
- **Schema capability.** A probe confirms the migration-039 columns and the
  decisions table. A database without them makes `search_facts` raise
  `search_facts requires migration 039` before any retrieval SQL, no matter
  which flag an operator has flipped.

## Progressive retrieval

Progressive retrieval exists so temporal answers can start being served before
the whole corpus has been re-extracted. Rather than approximating across
everything, it ranks **exactly** over the subset that already has a completed
extraction checkpoint: facts whose conversation carries an extraction-state row
for the current model version with an outcome of `facts`, `no_facts`, or
`no_transcript`.

Exact ranking over a growing set is expensive, so the path is bounded rather
than best-effort:

- **Single-flight.** One advisory lock (`hippocampus:temporal-progressive-read`)
  admits a single progressive ranking transaction at a time.
- **Resource caps.** Statement timeout 5s, `work_mem` 64MB, temp-file limit
  64MB, all set locally to that transaction.
- **Visible contention.** When the lock is unavailable the attempt is recorded
  and the query raises `progressive temporal retrieval busy; retry shortly`.
  It does not silently fall back to a cheaper answer, because a silent
  downgrade would be indistinguishable from a correct result.

## Sharded replay

A replay can be split across deterministic lanes with `--shard-count` and
`--shard-index`, which select conversations by md5-modulo on `conv_id`.

- Both flags must be given together; `--shard-count` is 2..16 and
  `--shard-index` is 0..count-1. Violations raise before any work starts.
- Stale-claim reset and pending-decision selection take the same coordinates,
  so two lanes cannot reclaim or apply each other's decisions.
- Each lane records its shard in the run's progress detail, so a stalled lane
  is identifiable without reading its logs.

## Pointers

- Existing facts guide: [EXTRACTED_FACTS.md](EXTRACTED_FACTS.md)
