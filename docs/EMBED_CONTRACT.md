# Embedding contract

Embedding is a correctness boundary, not a convenience fallback.

## Contract

Every backend must:

- return the schema’s fixed vector dimension;
- return unit-normalized vectors;
- preserve input order for batches;
- distinguish transport failure from normalization failure;
- avoid logging input text or tokens;
- fail before commit when a required vector is unavailable.

Stored text and its vector are one logical write. A successful ingest must not
leave a vector-required row with `dense IS NULL`.

## Backends

- `none` — semantic capability disabled.
- `bge-ondemand` — local compose service, started under a lock on first use.
- `bge-http` — explicit BGE-compatible HTTP endpoint.
- `bge-inprocess` — optional local model inside Python.

There is no silent fallback between providers. Changing provider is an operator
decision because existing vectors and new query vectors must share a model and
normalization contract.

## Coverage gate

After ingest, the pipeline checks the rows it intended to write. Coverage
failure aborts rather than scheduling an implicit future backfill.

To change embedding models:

1. stop writers;
2. record the old model and dimension;
3. provision schema/index changes if dimension changes;
4. rebuild vectors into a controlled target;
5. verify normalization and row coverage;
6. rebuild ANN indexes;
7. switch query embedding;
8. retain a rollback path.

## Retrieval

Dense candidates are usually fused with lexical candidates through RRF.
Distance is meaningful only among vectors created under the same contract.
Source/status/ACL filters still apply after or during candidate selection.

## Failure semantics

- HTTP unavailable: explicit error; no text-only success.
- Wrong dimension: reject.
- Non-unit vector: reject as data correctness failure.
- On-demand lock/start failure: explicit error with bounded wait.
- Missing token for protected endpoint: configuration error.

See [BGE_ONDEMAND.md](BGE_ONDEMAND.md) for lifecycle details.
