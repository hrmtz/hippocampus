# Ghost memory

Ghost memory is the agent’s cross-project rule and feedback layer. It is for
lessons such as “this failure recurs unless we verify X,” not a second copy of
conversation search.

## Trust model

Promotion requires two independent signals:

1. memory frontmatter declares `scope: shared`;
2. a human-edited allowlist contains `<source_project>/<memory_slug>`.

The promotion job also scans content. Missing or contradictory evidence means
no promotion. Private memory remains project-local.

`shared-restricted` is reserved but not promotable today: discovery omits it and
the dub synchronizer rejects it because restricted-allowlist synchronization is
not implemented. Keep those memories project-local. `current_project` is
caller-attested and is not a substitute for hostile multi-tenant
authentication. Remote connector transports do not expose ghost search. The
legacy authenticated SSE transport may search shared ghost memory, but rejects
`include_restricted=true` before any embedding or database access because it
has no server-verified project identity. Local stdio keeps the same-user,
caller-attested compatibility behavior.

## Setup

```bash
hippocampus init --ghost
hippocampus ghost status
hippocampus ghost promote
```

`ghost promote` edits the human allowlist; it does not write PostgreSQL rows.
After approving candidates, run the dub synchronizer first as a dry run, then
for real:

The operator script shown here is not included in this public snapshot.


The injected environment must include `PG_URL_AGENT_DUB`; BGE must be healthy,
and the current host must be in the synchronizer’s allowed-host set. Provision
`PG_URL_AGENT_READ_MCP` separately for the MCP server. Confirm the resulting
run/audit rows before scheduling future synchronization.

## States (release candidate)

A ghost memory is awake, dormant, or withdrawn. Nothing is deleted. The file
and the row stay, and putting the file back restores the row.

Awake is the default: the session-start hook injects it, and search returns
it. Dormant is not injected, except a memory of the project being opened.
Search still returns a dormant memory and marks it `[dormant]`. Withdrawn is
neither injected nor returned. The nightly dub withdraws a row when its file
is `scope: private` or `shared-restricted`, and when the file is missing on
two runs. A file that is not on the allowlist is skipped and the existing
row is left as it is. A project that produced no file in a run is not
counted. A purge tombstone is never restored.

A project memory sleeps when session start has not opened that project for
`HIPPOCAMPUS_GHOST_SLEEP_PROJECT_DAYS` days (default 30). Any other memory
sleeps only when nothing has served it for
`HIPPOCAMPUS_GHOST_SLEEP_UNSERVED_DAYS` days (default 90) and no session
start has opened its own project in that same window. An awake memory is
served by any read that returns it. A dormant memory is served only by
session start. A session start in the memory's own project keeps every
memory of that project awake, and wakes a dormant one, even when the id
was not returned. A search, a list, or a neighbour expansion does not open
the project and does not wake a dormant memory. A memory first stored or
changed inside that window stays awake. The dub's project name
and the hook's project name are compared through
`personal.canonical_project_slug`, so an SSH remote, an HTTPS remote, and a
checkout with no remote are one project. A CLAUDE.md title that is not the
directory name is left as stored. On the first successful run of a calendar month the dub
posts how many memories went dormant in the previous month, with at most 40
titles.

## Search

```text
search_ghost_memory(
  query="migration rollback lesson",
  current_project="my-repo",
  n_results=10
)
```

An empty query lists the highest-ranked vault entries. A dormant hit is marked
`[dormant]`. Ranking combines
activation, incident-prevention value, endorsement/correction feedback,
recency, and optional semantic similarity. Returned memories receive an
activation bump.

When enabled, one-hop `[[wikilink]]` neighbors are expanded under the same
visibility rules.

## Rate a memory

Ranking has three judgement terms that only you can supply:

```text
record_ghost_signal(
  slug="backup-before-destructive-ops",
  kind="prevention",
  note="the checkpoint taken before the rewrite is what made the rollback possible"
)
```

`kind` is `endorsement` (+0.3), `correction` (−0.4), or `prevention` (+0.5) —
larger than an activation bump (+0.2 each), so a signal moves a memory
noticeably and a correction outweighs many retrievals.

Record one only when the user actually said the memory helped, misled, or
prevented something. Agreement is not endorsement: "that's right" about the
answer says nothing about whether the stored rule was correct. Inferring these
from the shape of a conversation is what the layer's design forbids, and it is
also self-defeating — a ranking fed by the agent's own impressions stops being
feedback.

`note` is required. It is stored as evidence, so a signal can be re-examined
later; a signal nobody can explain is indistinguishable from an invented one.
Pass `source_project` only when the same slug exists in more than one project —
otherwise nothing is written and the candidates are listed.

Rating a memory does not bump activation or refresh recency: judging it is not
the same event as using it.

Only `shared` memories can be rated. `shared-restricted` ones are deliberately
out of reach: this resolves a slug against the whole table, so accepting them
without the allowlist check that search applies would answer "does this exist"
for precisely the memories the allowlist is there to fence off.

If a slug is ambiguous even within one project — the same note dubbed by two
chassis — the listing carries a `memory_id`, which you can pass instead.

Before migration 043 these three terms had no writer, so ranking used
activation alone. `prediction_error_ewma` has no writer in this tree and stays 0.

## SessionStart injection

Search and automatic injection are separate. Injection should remain small and
project-bound. It is disabled with:

```bash
HIPPOCAMPUS_GHOST_DISABLE=1 <client>
```

Recent conversation-topic injection has a separate triple gate and kill switch;
it is not ghost memory.

## Audit and correction

Search and expansion write read-audit rows. Promotion records source identity
and action. Corrections should update the source memory and run the normal dub
path rather than editing ranked database rows directly.

## Remove a memory

There is currently no supported `hippocampus ghost purge` command. Removal is
a manual database incident operation, not a routine CLI workflow. With explicit
operator approval, use the review checklist in the rollback playbook:

1. stop the promotion schedule;
2. inspect the exact project/slug;
3. soft-delete and add a tombstone;
4. verify it is absent from the visible view and search;
5. hard-delete only when retention requirements demand it.

does not present these steps as a ready-to-run command. Resolve the exact target,
backup, SQL role, and retention decision before executing manual SQL.

## What ghost is not

- not verified external knowledge;
- not a place for credentials;
- not an unrestricted project-data sharing channel;
- not a replacement for source conversation evidence;
- not enabled merely because a memory file exists.
