# Installation and operations

This guide covers a single-owner installation. Multi-user, connector, and
release-candidate migrations are separate opt-ins.

## Requirements

- Linux or WSL2
- Python 3.11+
- PostgreSQL client tools (`psql`, and `pg_dump` for backup workflows)
- Docker with Compose, or PostgreSQL with pgvector
- about 6 GB free RAM while local BGE-M3 is loaded

## 1. Install

```bash
git clone https://github.com/hrmtz/hippocampus.git
cd hippocampus
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/pip install -e packages/mafutsu-embed
```

`mafutsu-embed` is the canonical embedding client/server kit and is required
for every embedding mode. It is a separate repository-local package, so
installing `hippocampus-mcp` alone does not provide it.

For in-process BGE, additionally install the model runtime:

```bash
.venv/bin/pip install '.[bge-local]'
```

For model-backed summary, fact, diary, and wiki jobs:

```bash
.venv/bin/pip install '.[scoring]'
```

## 2. Initialize

The recommended path is local PostgreSQL plus on-demand BGE:

```bash
.venv/bin/hippocampus init --db local --embed bge-ondemand
```

Interactive `init`:

- creates `.env` with mode `0600`;
- generates the local database password;
- starts the compose database;
- applies the core migration tier;
- optionally provisions the ghost read role;
- prints an MCP registration snippet.

If port 5432 is occupied:

```bash
.venv/bin/hippocampus init --pg-port 55432 --embed bge-ondemand
```

For an existing PostgreSQL:

```bash
PG_URL_FROM_SECRET_STORE='postgresql://…' \
  .venv/bin/hippocampus init --db existing \
  --pg-url-env PG_URL_FROM_SECRET_STORE --embed bge-http
```

Prefer an environment variable over a DSN in command arguments. A remote
database should use a private network or TLS because conversation text crosses
the network.

## 3. Diagnose

```bash
.venv/bin/hippocampus doctor
```

Doctor output is intended to be safe to paste. It reports configuration,
database connectivity, migration state, vector coverage, and embedding status
without printing credential values.

## 4. Register MCP

Preserve the checkout as the working directory so `.env` resolves correctly:

```json
{
  "mcpServers": {
    "hippocampus": {
      "command": "/bin/sh",
      "args": [
        "-c",
        "cd /absolute/path/hippocampus && exec .venv/bin/hippocampus-mcp"
      ]
    }
  }
}
```

`hippocampus init` prints a bare command snippet plus separate instructions for
creating a working-directory wrapper. The JSON above expresses that wrapper
inline for clients that support `command` and `args`. Restart the client after
changing MCP configuration.

## 5. Ingest and verify

```bash
.venv/bin/hippocampus ingest --list
.venv/bin/hippocampus ingest claude-code
.venv/bin/hippocampus doctor
```

Then call `list_recent_conversations` and `search_personal_memory` from a fresh
MCP session.

## Embedding backends

| Mode | Behavior | Use when |
|---|---|---|
| `none` | Semantic tools hidden; vector-required ingest refuses | Metadata/recency-only evaluation |
| `bge-ondemand` | Compose BGE starts on first request and exits after idle timeout | Recommended single machine |
| `bge-http` | Uses a persistent BGE-compatible HTTP endpoint | Shared or always-on service |
| `bge-inprocess` | Loads model in the MCP Python process | You accept process RAM/startup cost |

On-demand status checks do not start the model:

```bash
.venv/bin/hippocampus doctor
```

Persistent local HTTP mode requires different `.env` state from on-demand mode.
With a mode-`0600` editor, set `BGE_EMBED_URL=http://127.0.0.1:8086`, set a
non-empty `BGE_EMBED_TOKEN`, set `BGE_RESTART_POLICY=unless-stopped`, and remove
`EMBED_PROVIDER=bge-ondemand` plus `BGE_ONDEMAND_IDLE_SECONDS`. Then:

```bash
docker compose --profile bge up -d bge
.venv/bin/hippocampus doctor
docker compose stop bge
```

Never delete the compose `pg_data` volume while repairing a model cache. The
model cache and database volume are separate.

## Migration tiers

```bash
# Default core tier.
.venv/bin/hippocampus migrate

# Add optional surfaces.
.venv/bin/hippocampus migrate --with-library
.venv/bin/hippocampus migrate --with-code
.venv/bin/hippocampus migrate --with-multiuser \
  --company-multiuser-preflight /path/to/preflight.json

# Deferred ghost HNSW only when its row-count threshold is met.
.venv/bin/hippocampus migrate --include-optional

.venv/bin/hippocampus migrate --status
.venv/bin/hippocampus migrate --dry-run
```

`migrations/manifest.yaml` is the only migration order. Do not glob SQL files:
down migrations, duplicate numeric prefixes, and non-transactional entries make
filename sorting unsafe.

For a pre-ledger database whose schema already contains the selected entries:

```bash
.venv/bin/hippocampus migrate --status
.venv/bin/hippocampus migrate --baseline
```

`--baseline` records entries without executing SQL. Confirm the schema first.

## Optional layers

### Ghost memory

```bash
.venv/bin/hippocampus init --ghost
.venv/bin/hippocampus ghost status
.venv/bin/hippocampus ghost promote
```

Promotion remains default-deny; see
[docs/GHOST_LAYER_USER.md](docs/GHOST_LAYER_USER.md).

### Library and arXiv

```bash
.venv/bin/hippocampus migrate --with-library
```

See [docs/ARXIV.md](docs/ARXIV.md). The grinder is not a production cron job.

### deja-code

```bash
.venv/bin/hippocampus migrate --with-code
.venv/bin/hippocampus deja doctor
```

Indexing requires an explicit repository allowlist.

### Connector

The OAuth connector is a second process with a narrower tool allowlist. Do not
expose the stdio server directly. Install its SDK/runtime floor first:

```bash
.venv/bin/pip install '.[connector]'
```

See [docs/CONNECTOR.md](docs/CONNECTOR.md).

## Automation

Run one manual ingest successfully before scheduling. The application loads
the checkout’s `.env` itself; do not source a dotenv file as shell code:

```cron
0 3 * * * flock -n /tmp/hippocampus_ingest.lock sh -c 'cd /absolute/path/hippocampus && exec .venv/bin/hippocampus ingest claude-code' >> /absolute/path/hippocampus-ingest.log 2>&1
```

Use absolute paths. Keep consolidation jobs separate so a model/API failure
does not invalidate raw conversation capture.

## Upgrades

```bash
git fetch origin
git switch main
git pull --ff-only
.venv/bin/pip install .
.venv/bin/pip install -e packages/mafutsu-embed
.venv/bin/hippocampus migrate --status
.venv/bin/hippocampus migrate --dry-run
```

Production installations should remain on `main` or an explicitly selected
release tag. Use `dev` only for a deliberate development environment.

Before applying a material schema change:

1. read its operator guide and status;
2. take a recoverable backup;
3. run its required preflight;
4. verify the target database identity;
5. preserve the rollback artifact and receipt;
6. apply with the manifest runner.

Apply the selected tiers after those checks:

```bash
.venv/bin/hippocampus migrate
```

Conversation ingest needs core migration 048 (`security_topic`). Migrate before ingest.

If this installation already uses library, code, or multi-user tiers, include
the same `--with-library`, `--with-code`, or gated `--with-multiuser` flags used
for that deployment. Omitting a tier leaves its pending migrations unapplied.

Version 3.0.0 includes Temporal Facts migration 039, but upgrading the package
does not authorize applying it. Its preflight and explicit operator
authorization remain required.

## Troubleshooting

- **No semantic tools:** check the selected embed mode and run doctor.
- **BGE timeout on first request:** allow for model download/startup; inspect
  compose logs.
- **Ingest refuses missing vectors:** restore embedding; do not bypass coverage.
- **Migration pending but blocked:** read the preflight/checkpoint column in
  `hippocampus migrate --status`.
- **MCP sees no new tools:** restart the client; tool capability is decided at
  server boot.
- **Port conflict:** re-run init with `--pg-port`.

When reporting a problem, include doctor output, the command, and the migration
status—not `.env` or decrypted secret files.
