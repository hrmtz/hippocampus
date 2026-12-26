# Diary

The diary is a fast, first-person reflection layer: one entry per JST day,
written from that day’s conversations. It is intentionally separate from raw
memory and wiki knowledge.

## Write

```bash
hippocampus diary
```

The job:

1. selects the day’s eligible conversations;
2. builds a bounded transcript;
3. includes a small number of prior entries for continuity;
4. asks the configured writer for candid reflection;
5. rejects role-echo or degenerate output;
6. stores body, source conversation IDs, model/runtime provenance, and vector.

In this release candidate, a conversation can contribute to several days.
Each entry samples only messages from midnight JST up to, but excluding,
the next midnight. Undated messages and conversation titles are included
only when both conversation endpoints fall on that day. A conversation
with no matching messages uses no quota and adds no source ID.

A cross-family fallback can be configured for provider refusal. Disable fallback
when strict single-provider provenance matters.

## Read

- `get_diary(date="latest", n=1)` returns recent entries.
- `search_diary(query, top_k=5)` fuses vector and lexical candidates.

Diary tools are operator-only in multi-user mode because the diary table
represents one agent persona and has no per-user owner field.

## Grounding audit

The auditor checks diary claims against the cited source conversations. It is
read-only with respect to diary prose and records its verdict separately.

The audit does not prove introspection true. It detects unsupported or
contradictory self-criticism and makes drift visible.

## Operational rules

- raw ingest must succeed independently of diary generation;
- one failed day must not overwrite another;
- do not treat diary prose as factual authority;
- preserve source IDs and writer provenance;
- keep the feature flag and provider kill switches available;
- review recurring drift before changing prompts or models.

## Trust position

Diary is more interpretive than extracted facts and less authoritative than a
human-reviewed wiki. Retrieval frames it as the agent’s past reflection, not a
new instruction.
