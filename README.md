**English** · [日本語](README.ja.md)

# hippocampus-mcp

Long-term memory and knowledge infrastructure for AI agents.

hippocampus-mcp turns local agent sessions, exported chats, curated notes, and
research papers into a PostgreSQL + pgvector memory that any MCP client can
search. It is designed for people who use several agents and want decisions,
lessons, and knowledge to survive beyond one context window.

The system has four jobs:

1. **Capture** — ingest conversations from Claude Code, Codex, Kimi, Grok,
   ChatGPT, claude.ai, and Antigravity.
2. **Consolidate** — build searchable messages, summaries, extracted facts,
   daily reflections, and cross-project agent memories.
3. **Evolve** — maintain human-gated wiki knowledge, detect reused code, and
   safely admit new research from arXiv.
4. **Recall** — expose bounded, capability-gated MCP tools to terminal agents
   and an optional OAuth-protected claude.ai connector.

Your database remains the source of truth. External model calls, remote
embedding, context injection, sharing, and continuous research discovery are
all explicit opt-ins.

## System map

```text
local sessions / exports / papers
                │
                ▼
       parse → scrub → sanitize
                │
                ▼
      PostgreSQL + pgvector
       ├─ experience   conversations, messages, summaries
       ├─ memory       facts, diary, ghost memories, links
       ├─ knowledge    wiki pages, library, arXiv papers
       └─ reuse        cross-repository code index
                │
                ▼
     MCP search / SessionStart inject / web connector
```

## What is available

| Layer | Purpose | Default |
|---|---|---|
| Conversation memory | Hybrid search over ingested sessions and exports | Core |
| Summaries and segments | Compact recall for long conversations | Opt-in job |
| Extracted facts | High-signal decisions and preferences | Opt-in job |
| Ghost memory | Cross-project agent rules and feedback | Default-deny promotion |
| Diary | One first-person reflection per day with grounding audit | Opt-in job |
| Wiki | Human-reviewed, append-only knowledge-page evolution | Feature-flagged |
| Library and arXiv | Sanitized books and research-paper retrieval | Library tier |
| deja-code | Cross-repository prior-art and duplication search | Code tier |
| Multi-user sharing | Tenant, owner, team, and organization ACLs | Multi-user tier |
| Remote connector | Read-only OAuth surface for claude.ai | Separate service |

Version 3.0.0 introduces two major, independently gated additions:

- **Temporal Facts migration 039** adds validity intervals, lineages, disputes,
  update provenance, preflight gates, and content-verified rollback. The
  implementation ships in 3.0.0. It stays off until an operator
  runs its preflight and chooses to apply it.
- **arXiv Grinder Phase 0S** adds a rate-limited, evidence-gated discovery loop.
  Its reviewed metadata-only implementation ships in 3.0.0, but
  formal evidence collection, automatic ingest, cron, paid-model calls, and
  deployment stay off until an operator authorizes them.

See [docs/README.md](docs/README.md) for the documentation map and feature
status.

## Quick start

Requirements:

- Python 3.11+
- `psql` on `PATH`
- Docker, or an existing PostgreSQL with pgvector

```bash
git clone https://github.com/hrmtz/hippocampus.git
cd hippocampus
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/pip install -e packages/mafutsu-embed

# Interactive setup: database, embedding backend, optional ghost reader.
.venv/bin/hippocampus init

# Diagnose configuration without printing secrets.
.venv/bin/hippocampus doctor

# Ingest one local source.
.venv/bin/hippocampus ingest claude-code
```

For a non-interactive install without semantic search:

```bash
.venv/bin/hippocampus init --yes --embed none
```

`none` exposes only tools that do not require vectors. There is no silent model
download and no silent vector backfill.

## Register the MCP server

Use the snippet printed by `hippocampus init`, or configure your client with:

```json
{
  "mcpServers": {
    "hippocampus": {
      "command": "/bin/sh",
      "args": [
        "-c",
        "cd /absolute/path/to/hippocampus && exec .venv/bin/hippocampus-mcp"
      ]
    }
  }
}
```

The working-directory wrapper ensures the server loads this checkout’s `.env`
when the client is started from another project.

Start a fresh client session, then try:

```text
search_personal_memory("the postgres deadlock we debugged")
list_recent_conversations(days=7)
search_facts("deployment preference")
search_ghost_memory(current_project="my-repo")
search_library("long-term agent memory", work="arxiv")
```

Tools appear only when their backing schema and configuration are available.
Missing optional layers do not produce a half-working tool surface.

## Ingest and consolidate

```bash
# List built-in sources.
.venv/bin/hippocampus ingest --list

# Incremental local sources.
.venv/bin/hippocampus ingest claude-code
.venv/bin/hippocampus ingest codex
.venv/bin/hippocampus ingest kimi
.venv/bin/hippocampus ingest grok
.venv/bin/hippocampus ingest antigravity

# Export archives.
.venv/bin/hippocampus ingest chatgpt /path/to/export.zip
.venv/bin/hippocampus ingest claude-ai /path/to/export.zip

# Optional consolidation jobs.
.venv/bin/hippocampus summarize
.venv/bin/hippocampus extract-facts --limit 100
.venv/bin/hippocampus diary
```

The consolidation commands require `.venv/bin/pip install '.[scoring]'` and a
configured model key.

Every conversation source uses the same boundary: parse, credential scrub,
embed, transactional upsert, and vector-coverage verification.

## Embedding choices

`hippocampus init` supports:

- `none` — recency and direct lookup tools only; query-based search is hidden.
- `bge-ondemand` — start the local BGE-M3 container on first use and stop it
  after an idle timeout.
- `bge-http` — use a persistent local or remote BGE-compatible endpoint.
- `bge-inprocess` — load the optional model inside the Python process.

The default single-machine recommendation is `bge-ondemand`. See
[INSTALL.md](INSTALL.md) and [docs/BGE_ONDEMAND.md](docs/BGE_ONDEMAND.md).

## Safety model

- Conversation text and vectors are stored in your PostgreSQL.
- Credential scrubbing is best-effort, not a security guarantee.
- Retrieved external content is framed as untrusted data.
- arXiv text is extracted inside a confined root, sanitized, risk-scored, and
  excluded from retrieval unless its status is `active`.
- Ghost promotion requires both memory metadata and a human allowlist entry.
- Context injection, multi-user sharing, remote access, and automated jobs are
  off until explicitly enabled.
- Migrations use a manifest, ledger, tier selection, and fail-closed preflight
  gates for high-risk changes.

Read [PRIVACY.md](PRIVACY.md) before ingesting sensitive material.

## Documentation

- [Documentation map](docs/README.md)
- [Installation and operations](INSTALL.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Privacy and trust boundaries](PRIVACY.md)
- [Ghost memory](docs/GHOST_LAYER_USER.md)
- [Extracted and temporal facts](docs/EXTRACTED_FACTS.md)
- [arXiv knowledge pipeline](docs/ARXIV.md)

Operator design history is not part of this public snapshot.

## Project status

Published without an SLA.
Interfaces can change between minor releases while the project is pre-1.0 at
the package-metadata level. Git release tags are the operator-facing release
line. Issues and pull requests are welcome.
