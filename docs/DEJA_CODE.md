# deja-code

deja-code answers “have we already written this in another repository?” It is a
separate, allowlisted code-memory layer.

## Enable

```bash
hippocampus migrate --with-code
hippocampus deja doctor
```

Nothing is indexed until a repository appears in the operator allowlist.
Use a dedicated `PG_URL_CODE_READ` for advisor hooks.

## Commands

```bash
hippocampus deja index
hippocampus deja search "idempotent migration runner" -k 5
hippocampus deja stats
hippocampus deja doctor
hippocampus deja sweep
hippocampus deja adoption
hippocampus deja adoption --record-outcomes
```

- `index` incrementally chunks and embeds tracked files in allowlisted
  repositories.
- `search` is the pull-before-write prior-art check.
- `sweep` audits cross-repository exact and semantic duplication.
- `adoption` joins offline evidence about whether a suggestion was reused.
- `adoption --record-outcomes` explicitly materializes only definitive E1/E2
  and accepted/ignored operator decisions into the append-only, mode-0600
  `adoption_outcomes.jsonl`. The advisory source logs remain read-only; plain
  `adoption` never creates the outcome file.
- `adoption --tally <identity> <accepted|ignored|na>` accepts either the legacy
  worksheet `record_id` or the collision-safe `sha256:...` advisory id shown in
  the JSON report. Use the advisory id when a legacy id is ambiguous.

### Advisory identity contract

Advisory identity version 2 hashes a pinned field set: `surface`, hook `source`,
`tool_name`, full `session_id`, `invocation_id`, `cwd_repo`, `new_path`,
`new_symbol`, `new_content_sha`, `hit_content_sha`, `hit_chunk_id`, `hit_repo`,
`hit_path`, `hit_symbol`, and normalized `fire_time`. Missing fields are
explicit nulls. Adding fields outside this set does not change the logical
advisory ID; changing an identity field does.

Version-1 IDs remain read aliases. Existing exact-ID tallies
and append-only outcome rows join to the version-2 identity without rewriting
either file. New outcome rows use schema version 2 and retain the version-1 ID
in `advisory_id_aliases`. Legacy worksheet `record_id` tallies remain accepted
only when that truncated ID maps to exactly one version-2 advisory; collisions
never fan out.
- `doctor` preserves the hook-health canary and also lists allowlisted,
  non-ignored source files that are still `UNLANDED / not indexed`. This is a
  visibility warning only: doctor never reads their contents or adds them to
  the tracked-only index. Known source extensions are reported directly;
  extensionless executables are reported only after metadata-only regular-file,
  size, execute-bit, and repository-boundary checks.

## Advisor hook

The optional hook captures a completed edit and, at Stop, suggests similar code
from another repository. It is advisory and fail-open:

- never blocks;
- never edits;
- excludes the current repository;
- bounds candidates and runtime;
- uses a read-only role;
- can be disabled with `HIPPOCAMPUS_DEJA_DISABLE=1`.

Hook configuration loads at session start, so restart the client after changes.

## Interpretation

Similarity is a lead, not proof of duplication. The agent must inspect:

- behavioral contract;
- license/ownership;
- dependency direction;
- security context;
- whether reuse is simpler than another abstraction.

Record pull-search outcomes in the configured tally so precision and adoption
can be evaluated instead of assumed.

## Boundary

The code tier is independent from conversation, library, and multi-user tiers.
Do not index unowned repositories, secret files, generated artifacts, or
credential-bearing configuration.
