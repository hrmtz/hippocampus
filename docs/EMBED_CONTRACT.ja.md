# Embedding contract

Embedding は convenience fallback ではなく correctness boundary です。

## Contract

backend は次を守ります。

- schema の固定 vector dimension。
- unit-normalized vector。
- batch input order 保持。
- transport failure と normalization failure の区別。
- input text / token を log しない。
- required vector 不在なら commit 前に失敗。

stored text と vector は1つの logical write です。成功した ingest が
vector-required row を `dense IS NULL` のまま残してはいけません。

## Backend

- `none` — semantic capability 無効。
- `bge-ondemand` — first use 時に lock 下で local compose service 起動。
- `bge-http` — explicit HTTP endpoint。
- `bge-inprocess` — optional local model。

provider 間の silent fallback はありません。stored vector と query vector は同じ
model / normalization contract が必要なので、switch は operator decision です。

## Coverage gate

ingest 後に intended row を確認し、不足時は implicit future backfill を schedule
せず abort します。

model switch:

1. writer stop。
2. old model / dimension 記録。
3. 必要なら schema / index change。
4. controlled target に rebuild。
5. normalization / coverage verify。
6. ANN index rebuild。
7. query embedding switch。
8. rollback path 保持。

## Failure semantics

- HTTP unavailable: explicit error。
- wrong dimension / non-unit vector: reject。
- on-demand start failure: bounded wait 後 explicit error。
- protected endpoint token 不在: config error。

詳細は [BGE_ONDEMAND.ja.md](BGE_ONDEMAND.ja.md)。
