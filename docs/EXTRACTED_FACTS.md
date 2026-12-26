# Extracted Facts

Extracted Facts is the high-signal layer between raw conversation recall and
human-curated wiki knowledge.

## Current layer

Migration 023 creates `personal.extracted_facts`. Each row records:

- source conversation;
- distilled fact text;
- extraction timestamp;
- dense vector and lexical index.

Generate facts separately from ingest:

```bash
hippocampus extract-facts --limit 100
```

The job selects unprocessed conversations, builds a bounded transcript, asks the
configured model for durable facts, embeds accepted output, and marks extraction
state. Raw conversations remain authoritative.

## Retrieval

`search_facts(query, top_k)` fuses dense and lexical candidates through RRF and
returns the source conversation with every fact.

Use it for decisions, preferences, constraints, and durable context. Use
`search_personal_memory` when exact wording or surrounding discussion matters.

Facts are model-generated claims, not verified truth. They remain subordinate to
their source transcript and should not silently overwrite human-curated wiki
knowledge.

## Multi-user behavior

Facts have no independent owner field. Accessibility is derived from the parent
conversation, so both dense and lexical candidate queries join the conversation
ACL before ranking.

## Temporal Facts migration 039

The 3.0.0 facts model adds:

- lineage and validity intervals;
- update decisions and supersession provenance;
- explicit disputes instead of forced resolution;
- point-in-time belief retrieval;
- extraction progress and cascade-repair records;
- preflight- and digest-gated migration/rollback.

Migration 039 ships in 3.0.0 and stays off until an operator passes its
gate and applies it. See [TEMPORAL_FACTS.md](TEMPORAL_FACTS.md).

## Operations

- Run extraction after raw ingest, not inside it.
- Keep model/API failure separate from capture failure.
- Inspect source conversations for surprising facts.
- Re-run coverage and retrieval tests after model changes.
- Keep temporal retrieval disabled until migration 039 post-apply gates pass.
