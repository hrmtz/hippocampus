# BGE on-demand

`bge-ondemand` keeps BGE-M3 stopped until a semantic operation needs it, then
starts the compose service once and lets it exit after an idle interval.

It reduces resident time, not peak memory. BGE-M3 still needs roughly 6 GB while
loaded.

## Configure

```bash
hippocampus init --embed bge-ondemand
```

Relevant settings:

- `EMBED_PROVIDER=bge-ondemand`
- `BGE_ONDEMAND_IDLE_SECONDS` (written by init; default 300)
- compose project and endpoint state generated for the checkout

`hippocampus doctor` reports cold, starting, hot, or failed state without
starting the model.

## Startup algorithm

1. Resolve the checkout-scoped state directory.
2. Take an inter-process startup lock.
3. Recheck endpoint health; another process may have started it.
4. Start only the compose `bge` service.
5. Poll a bounded health deadline.
6. Return the endpoint or fail explicitly.

Concurrent callers share the lock and service. The database service is not
recreated as part of BGE startup.

## Idle exit

The embed server updates last-use state on requests and exits after the
configured idle interval. A later semantic request restarts it.

Long ingest batches keep the server active naturally. `doctor` does not count as
semantic use.

## Port and endpoint behavior

The default is loopback port 8086. If it is occupied and neither
`BGE_ONDEMAND_URL` nor `BGE_ONDEMAND_PORT` is pinned, the supervisor retries
once on a free loopback port and records that endpoint in checkout-scoped
state. Set one of those variables when a stable custom endpoint or port is
required. A healthy HTTP response is not enough; the endpoint must satisfy the
embedding contract.

## Failure recovery

```bash
docker compose --profile bge logs --tail=200 bge
docker compose --profile bge up -d bge
hippocampus doctor
```

If a first model download was interrupted, repair only the model-cache volume.
Do not remove `pg_data`.

Common failures:

- insufficient RAM;
- corrupt/incomplete model cache;
- port collision;
- protected endpoint token mismatch;
- startup deadline too short for first download;
- Docker unavailable.

All failures are explicit to callers; semantic operations do not degrade to
unembedded writes.

## When not to use it

Use persistent `bge-http` for sustained high request volume or a shared embed
service. Use `none` for lexical-only evaluation. Use `bge-inprocess` only when
you accept model lifecycle inside the MCP process.
