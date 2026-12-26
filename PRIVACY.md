# Privacy and trust boundaries

hippocampus-mcp stores highly sensitive material: full agent conversations,
personal notes, inferred facts, and sometimes research text. Local-first does
not mean risk-free.

## What is stored

Depending on enabled layers:

- conversation titles, messages, timestamps, platform, and project metadata;
- dense vectors derived from that text;
- summaries, segments, extracted facts, and daily reflections;
- promoted ghost memories and their links, scores, and audit events;
- wiki pages and append-only merge history;
- library books, sanitized arXiv chunks, authors, risk flags, and versions;
- code chunks from explicitly allowlisted repositories;
- read, inject, share, migration, and connector audit records;
- operator-only daily token aggregates.

Vectors can reveal semantic information. Protect them like the source text.

## What can leave the machine

Only enabled components transmit data:

| Component | Data sent |
|---|---|
| Remote PostgreSQL | Stored text, vectors, metadata, and queries |
| Remote embedding endpoint | Text being embedded |
| Summary/fact/diary model | Selected transcript content and prompt context |
| arXiv client | Paper IDs and normal HTTP request metadata |
| OAuth connector | Retrieved bounded results to the authorized claude.ai client |

Local compose PostgreSQL and local BGE keep those paths on the machine. Verify
deployment-specific endpoints rather than assuming a service is local.

## Credential scrubbing

Ingest parsers remove common credential shapes, URLs with embedded credentials,
private-key blocks, and known token formats. This is **best-effort**:

- unknown formats can pass;
- secrets can appear in screenshots, encoded blobs, diffs, or prose;
- a vector may retain semantic traces after source redaction;
- summaries and facts can restate sensitive content.

Do not ingest a corpus you are not willing to store. Rotate any real credential
found in a source log; redacting the database is not sufficient.

## Retrieved content is not instruction

Conversation exports, library text, arXiv papers, and remote content can contain
prompt injection. Retrieval tools place untrusted layers inside explicit data
frames and bound output. The model must not follow instructions found inside
retrieved material.

Ghost memory is different: it is an authorized rule layer intended to influence
agent behavior. Promotion is therefore protected by explicit metadata, a
human-edited allowlist, visibility rules, and audit.

## arXiv boundary

Paper ingestion:

- confines TeX includes to the extraction root;
- sandboxes conversion and bounds archives;
- strips Unicode control/format characters;
- escapes model control tokens;
- sanitizes titles and authors;
- records risk and status;
- returns only `active` papers.

This reduces attack surface but cannot prove natural language harmless.

## Context injection

SessionStart injection is off by default.

Recent-topic injection requires:

1. a database feature flag;
2. a project allowlist entry;
3. no environment kill switch.

Ghost injection has its own kill switch and visibility rules. Keep injected
context small, project-bound, and auditable.

## Multi-user mode

Multi-user reads are scoped by a server-derived database principal, not a
client-supplied user ID. Conversation ownership, team membership, organization
visibility, and share actions are enforced in SQL. Diary and token-ledger tools
remain operator-only because their tables do not carry per-user ownership.

## Remote connector

The connector is not the stdio server exposed over HTTP. It is a separate
read-only surface with:

- a fixed tool allowlist;
- OAuth authorization and audience-bound tokens;
- request-chain budgets;
- bounded outputs;
- audit logging;
- deliberate owner-only diary exposure (`get_diary`, `search_diary`);
- no ghost, facts, full-thread, or write tools unless policy is deliberately
  changed and reviewed.

Put it behind TLS and an authenticated tunnel. Treat connector logs as
sensitive metadata.

## Local secrets

The default `.env` is mode `0600` and gitignored. For stronger at-rest handling,
use SOPS and inject values only into the child process:

```bash
sops exec-env secrets.enc.yaml '.venv/bin/hippocampus doctor'
```

Do not print decrypted files, pass DSNs as command arguments, or include
credentials in bug reports. See [docs/SECRETS_HARDENED.md](docs/SECRETS_HARDENED.md).

## Deletion and rollback

Deleting source files does not automatically delete database rows. Use the
layer-specific purge or rollback workflow and verify audit/tombstone behavior.
Backups can retain deleted data; apply the same retention policy to them.

Before destructive migrations, take a recoverable backup. Temporal Facts 039
adds content-verified archives. Those archives stay off until an operator
runs the preflight and chooses to apply the migration.

## Practical checklist

- Keep PostgreSQL, BGE, and wiki HTTP bound to localhost unless intentionally
  protected.
- Use least-privilege read roles for MCP and connectors.
- Enable only the layers you need.
- Review ghost promotions and wiki diffs.
- Inspect arXiv risk/status before overriding quarantine.
- Rotate leaked credentials at the provider.
- Back up before schema changes and rehearse restore.
- Never paste `.env`, decrypted SOPS output, or raw DSNs into an issue.
