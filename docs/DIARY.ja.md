# Diary

Diary は1 JST day につき1件、その日の conversation から書く first-person
reflection layer です。raw memory / wiki knowledge とは分離します。

## Write

```bash
hippocampus diary
```

job は対象 conversation を選び、bounded transcript と少数の prior entry を使い、
candid reflection を生成します。role-echo / degenerate output を拒否し、body、
source conversation ID、model/runtime provenance、vector を保存します。

このリリース候補では、日をまたぐ会話を発言時刻で日ごとに分けます。
対象は日本時間の当日0時から翌日0時の直前までです。時刻のない発言と
会話タイトルは、開始・終了の両方が当日と確認できる場合だけ使います。
対象の発言がない会話には抽出枠を割り当てず、出典にも含めません。

provider refusal 用 cross-family fallback は設定可能です。single-provider provenance
が必要なら無効化します。

## Read

- `get_diary(date="latest", n=1)`
- `search_diary(query, top_k=5)`

diary は1 agent persona で per-user owner field がないため multi-user mode では
operator-only です。

## Grounding audit

auditor は diary claim を cited source conversation と照合し、diary prose を変更せず
別 record に verdict を保存します。introspection の真実を証明するものではなく、
unsupported / contradictory self-criticism と drift を可視化します。

## Operation

- raw ingest と diary failure を分離。
- failed day が別 day を上書きしない。
- diary prose を factual authority にしない。
- source ID / writer provenance を保持。
- feature flag / provider kill switch を残す。
- recurring drift を見てから prompt / model を変更。

Diary は extracted facts より interpretive、human-reviewed wiki より非 authoritative
です。retrieval は過去の reflection として frame します。
