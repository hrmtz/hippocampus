# Architecture

hippocampus-mcp is a local-first memory system with explicit boundaries between
raw experience, consolidated memory, curated knowledge, and retrieval.

## Design principles

1. **PostgreSQL is the durable source of truth.** Local files are inputs,
   configuration, or review artifacts.
2. **Capture and belief are different.** A transcript records what was said;
   a fact records a distilled claim; a wiki page records human-approved
   knowledge.
3. **Optional layers fail closed.** A missing schema, role, feature flag, or
   embedding backend removes the corresponding tool instead of weakening it.
4. **Untrusted text stays data.** Conversation exports, papers, and connector
   output are scrubbed, bounded, and framed before entering model context.
5. **High-risk changes are reversible.** Migration tiers, preflight receipts,
   content digests, archives, and rollback rehearsals protect canonical data.

## End-to-end flow

```text
                           CAPTURE
 local agent logs ─┐
 export archives  ─┼─ adapters ─ parse ─ credential scrub ─┐
 arXiv / library  ─┘                                      │
                                                          ▼
                        CONSOLIDATE
            ┌──────────────── PostgreSQL ────────────────┐
            │ personal.conversations / messages          │
            │ summaries / segments / extracted facts     │
            │ diary / feature flags / audit logs          │
            │ agent.ghost_memories / memory_edges         │
            │ library.books / chunks                      │
            │ code.chunks                                 │
            └──────────────────┬───────────────────────────┘
                               │
                dense vectors + lexical indexes + ACLs
                               │
                               ▼
                            RECALL
        stdio MCP ─ terminal agents
        SessionStart hooks ─ bounded project context
        OAuth connector ─ read-only claude.ai surface
        wiki HTTP ─ rendered human knowledge
```

## Layer model

### 1. Experience

`personal.conversations` and `personal.messages` preserve source identity,
ordering, timestamps, platform, project, and scrubbed content. Source adapters
normalize different log formats into this common model. Upserts are idempotent.

Conversation rollups and segments provide a compact retrieval surface for long
threads without replacing the original transcript.

### 2. Consolidated memory

- `personal.extracted_facts` stores model-distilled decisions, preferences, and
  durable context.
- `personal.diary` stores one candid first-person reflection per JST day.
- `agent.ghost_memories` stores explicitly promoted agent rules and feedback
  that can cross project boundaries.
- `agent.memory_edges` derives `[[wikilink]]` relationships and supports
  spreading activation.

These are separate projections with separate trust and lifecycle rules.

### 3. Curated knowledge

- `personal.wiki_pages.body_md` is the human-reviewed source of truth for
  subject notes. Proposed merges are staged; apply and rollback are append-only
  revisions.
- `library.books` and `library.chunks` hold books and arXiv papers. arXiv content
  passes confined extraction, sanitizer telemetry, and active/rejected status
  gating before retrieval.
- `code.*` holds a separately permissioned, allowlisted cross-repository code
  index for deja-code.

### 4. Temporal belief (3.0.0, operator-gated)

Migration 039 evolves extracted facts from a flat set into a temporal knowledge
model:

- facts belong to lineages;
- validity intervals answer “what was believed at time T?”;
- update decisions and disputes preserve ambiguity;
- cascade-repair records protect provenance during source deletion;
- apply and rollback are guarded by preflight receipts, stage timeouts,
  content digests, and sealed archives.

The implementation ships in 3.0.0. Schema application and retrieval
activation are separate decisions, and both stay off until an operator
runs them.

## Retrieval

Dense retrieval uses normalized BGE-M3 vectors. Lexical retrieval uses
PostgreSQL full-text or trigram indexes. Most search tools combine candidate
lists with Reciprocal Rank Fusion instead of comparing incomparable raw scores.

Important surfaces:

- `search_personal_memory` — message-level hybrid recall.
- `search_conversations` — summary/segment retrieval.
- `search_facts` — distilled high-signal recall.
- `search_ghost_memory` — cross-project agent memory with activation ranking.
- `search_library` — book and sanitized arXiv retrieval.
- `get_diary` / `search_diary` — operator-only diary layer.
- `search_reflections` — operator-only subjective-testimony layer: explicit,
  bounded, audited, and disabled by default. See
  [DIARY_REFLECTIONS.md](DIARY_REFLECTIONS.md).

Boot-time capability gating checks schema, roles, feature flags, and embedding
configuration before exposing optional tools.

## Embedding boundary

All providers implement the same contract:

- fixed dimensionality expected by the schema;
- unit-normalized output;
- explicit transport and normalization errors;
- text and vector written atomically;
- coverage checks after ingest.

Backends are `none`, on-demand BGE HTTP, persistent BGE HTTP, or optional
in-process BGE. See [EMBED_CONTRACT.md](EMBED_CONTRACT.md).

## Ingest boundary

Every conversation adapter parses, normalizes, and scrubs conversation and
message records before yielding them. The shared pipeline then:

1. embeds eligible text;
2. upserts conversation and message rows transactionally;
3. verifies that vector-required rows are complete;
4. optionally scores or consolidates in separate jobs.

Scrubbing is an adapter contract, not a hidden second pass in the pipeline.

Built-in adapters are constructed directly by the ingest registry. There is
no entry-point group for adapters outside this repository.

Paper ingestion has a stronger boundary because papers can quote prompt
injection attacks: confined TeX expansion, sandboxed conversion, Unicode
control stripping, token escaping, risk telemetry, and status gating.

## Access control

Single-owner mode uses the operator connection plus dedicated read roles for
ghost and connector surfaces.

Multi-user mode adds tenant, owner, team, and organization identity. Server-side
principal derivation and SQL predicates scope every personal-memory read.
Sharing and unsharing are audited database functions; clients cannot assert a
different owner.

The remote connector is a separate process with a smaller read-only allowlist,
OAuth audience checks, request budgets, and audit logging.

## Migration architecture

`migrations/manifest.yaml` is the order and tier source of truth:

- `core` — personal memory and agent memory.
- `library` — books and arXiv.
- `optional` — deferred indexes.
- `multiuser` — organization ACLs.
- `code` — deja-code.

`hippocampus migrate` records a ledger and chooses transaction or fresh
autocommit execution from `no_tx`. High-risk entries can require external
preflight records and verified checkpoints.

Migrations come only from the tracked manifest plus the optional
operator-local `migrations.local/` overlay applied after it. There is no
plugin migration capability: the runner performs no entry-point discovery,
and an installed distribution cannot contribute migrations. Extending
migrations to plugins was evaluated and deferred for lack of demonstrated
demand. Hippocampus loads no plugin capability group.

## Failure behavior

- No embedding backend: semantic tools are hidden and vector-required ingest
  fails explicitly.
- Unreachable embedding backend: no silent text-only success.
- Missing optional schema: only the dependent tools disappear.
- Failed audit write: retrieval remains available where policy says audit is
  fail-open, but the failure is logged and the transaction is rolled back.
- Invalid migration evidence: migration refuses to start.
- Invalid or quarantined paper: excluded from library retrieval.

## Public snapshot

Operator jobs, design history, and the private boundary scanner are not included in this snapshot.

## Repository map

```text
src/hippocampus/
  ingest/          adapters and shared pipeline
  library/         arXiv client, extraction, sanitizer, ingest
  deja/            cross-repository code index
  server.py        stdio MCP tools and capability gating
  connector*.py   remote MCP and OAuth
  migrate.py       manifest-driven runner
  wiki.py          staged knowledge-page updates

migrations/        schema changes and manifest
docs/              current guides
```
