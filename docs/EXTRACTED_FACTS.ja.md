# Extracted Facts

Extracted Facts は raw conversation recall と human-curated wiki の間にある
high-signal layer です。

## 現行 layer

migration 023 の `personal.extracted_facts` は次を保持します。

- source conversation。
- distilled fact text。
- extraction timestamp。
- dense vector / lexical index。

```bash
hippocampus extract-facts --limit 100
```

job は未処理 conversation を選び、bounded transcript から durable fact を生成し、
accepted output を embed して extraction state を更新します。raw conversation が
authority のままです。

## Retrieval

`search_facts(query, top_k)` は dense / lexical candidate を RRF で統合し、source
conversation とともに返します。

decision、preference、constraint、durable context に使います。exact wording /
surrounding discussion は `search_personal_memory` を使います。

fact は model-generated claim であり verified truth ではありません。source
transcript に従属し、human-curated wiki を黙って上書きしません。

## Multi-user

fact 自体に owner field はなく、parent conversation の ACL を dense / lexical
candidate query の両方に適用します。

## Temporal Facts 039

3.0.0 model は lineage、validity interval、update decision、dispute、point-in-time
belief、cascade repair、preflight/digest-gated rollback を追加します。3.0.0 に
含まれます。operator が gate を通過させるまで適用しません。
[TEMPORAL_FACTS.ja.md](TEMPORAL_FACTS.ja.md)。

## Operation

- raw ingest と分離して実行。
- model/API failure と capture failure を分ける。
- surprising fact は source conversation を確認。
- model change 後は coverage / retrieval test。
- 039 post-apply gate 前に temporal retrieval を有効化しない。
