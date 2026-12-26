# Temporal Facts migration 039

Temporal Facts は extracted facts を flat な statement list から、履歴、不確実性、
provenance を保存できる knowledge-update model へ変えます。

## 状態

- design rev 9 は cross-family review を終え、残件を executable gate に移行。
- final reviewed implementation は 3.0.0 に同梱。
- progressive retrieval と sharded replay は 3.1.0 に同梱。
  flag gate 下にあり、operator が有効化するまで挙動は変わらない。
- scratch apply / down / re-apply、rollback、timeout、digest、lock、race rehearsal
  は runner の対象です。operator が実行するまで何も変わりません。
- migration は default off。operator が gate を通過させて有効化するまで
  retrieval は disabled。

039 の SQL をコピーして直接実行してはいけません。明示的な operator authorization
の下で preflight artifact と manifest runner を使います。

## 目的

現行 facts layer は「どんな statement を抽出したか」は答えられますが、次を表現
できません。

- preference が変化した。
- ある日から fact が有効になった。
- incompatible claim が未解決のまま共存する。
- successor が predecessor を置き換えた理由。
- 過去時点で何を信じていたか。

old row の削除・上書きは current answer を単純にしますが audit trail を失います。
Temporal Facts は lineage を残します。

## Model

各 fact は lineage と validity interval を持ちます。update logic は新しい observation
を append、prepend、middle insertion、boundary、dispute に分類します。retrieval は
lineage を選択し、指定時点で believed な member を返せます。

補助 record:

- update decision と source fact。
- unresolved dispute / member。
- extraction-run state / progress。
- source conversation deletion 時の cascade repair。
- decision provenance を残す snapshot。

無理に winner を選ばず ambiguity を保存する設計です。

## Migration safety

039 は1 transaction 内で large table rewrite、temporal metadata backfill、GiST
constraint build を行います。

1. **Preflight receipt** — DB identity、schema、disk/WAL/temp/backup headroom、
   lock、stage duration、recovery window。
2. **Pinned receipt** — transaction 内で fresh な1件に bind。
3. **Independent limit** — lock wait、rewrite、GiST build を別々の measured bound。
4. **Out-of-band progress** — watcher は `application_name` の stage / fingerprint
   を読むだけで migration を変更しない。
5. **Single transaction** — late failure でも全変更を rollback。

## Rollback safety

rollback は row count だけでなく content を検証します。

- affected table を1つの exported snapshot から archive。
- versioned column manifest が digest 対象を固定。
- keyset pagination で memory 上限を一定化。
- archive は content-addressed read-only path に保存。
- rollback は sealed Linux memfd に copy し、final pre-drop boundary で再 hash。
- down migration は fresh verified receipt 1件だけを受理。
- restore 後に row count / content digest を再確認。

same-count mutation、stale archive、path substitution、rollback 中の archive 改変を
防ぎます。

## Operator sequence

実装と operator tooling は 3.0.0 に含まれますが、実行は operator-gated です。
意図する順序:

```text
inventory / preflight
  → preflight.json / recovery window review
  → canonical backup
  → verified 039-down archive
  → read-only apply watcher
  → temporal-facts preflight 付き hippocampus migrate
  → G1–G11 post-apply gate
  → retrieval 検証まで feature flag off
```

rollback は別の明示 command で、verified receipt ID が必要です。

## Feature activation

schema apply と retrieval enable は別判断です。039 は
`temporal_facts_retrieval = FALSE` を seed します。post-apply invariant、retrieval、
monitoring、recovery evidence を承認してから operator が有効化します。
`temporal_facts_retrieval` か `temporal_facts_progressive_retrieval` を
有効にするまで、`search_facts` は `temporal facts retrieval is off` で例外になります。

```bash
psql "$PG_URL" -c "UPDATE personal.feature_flags SET enabled=TRUE WHERE flag_name='temporal_facts_retrieval'"
psql "$PG_URL" -c "UPDATE personal.feature_flags SET enabled=TRUE WHERE flag_name='temporal_facts_progressive_retrieval'"
```

reader はこれら 2 つの `flag_name` の `enabled` を読み、行が無い場合は false です。
039 が挿入するのは `temporal_facts_retrieval` だけなので、progressive の
`UPDATE` は既存行を変え、行は作りません。両方が true なら retrieval は `full` です。

## Retrieval mode

retrieval は 2 つの feature flag を 3 値の mode に解決します。

| Mode | 条件 | 挙動 |
| --- | --- | --- |
| `off` | どちらの flag も無効、または kill switch | `search_facts` は `temporal facts retrieval is off` で例外。互換 query は無い |
| `full` | `temporal_facts_retrieval` が有効 | table 全体に対する temporal lineage query |
| `progressive` | `temporal_facts_progressive_retrieval` のみ有効 | checkpoint で区切った ready set に対する厳密な ranking |

両方有効なら `full` が勝ちます。progressive を有効化しても、既に full を提供
している database が格下げされることはありません。

flag の手前に 2 段の gate があります。

- **Kill switch**: `HIPPOCAMPUS_TEMPORAL_FACTS_DISABLE` は database を読む前に
  `off` を確定させます。fail closed で、解釈できない値は無視ではなく無効として
  扱います。
- **Schema capability**: 039 の列と decisions table の存在を probe します。
  これらが無い database では、operator がどの flag を立てても retrieval SQL
  の前に `search_facts` が `search_facts requires migration 039` で例外になります。

## Progressive retrieval

progressive retrieval は、corpus 全体の再抽出を待たずに temporal な回答を返し
始めるためにあります。全体を近似するのではなく、**抽出 checkpoint が完了した
部分集合に対して厳密に** ranking します。対象は、会話が現行 model version の
extraction-state 行を持ち、その outcome が `facts` / `no_facts` /
`no_transcript` のいずれかである fact です。

増え続ける集合に対する厳密 ranking は高価なので、best-effort ではなく境界を
設けています。

- **Single-flight**: advisory lock (`hippocampus:temporal-progressive-read`)
  により、progressive ranking transaction は同時に 1 本だけ走ります。
- **資源上限**: statement timeout 5s、`work_mem` 64MB、temp file 上限 64MB。
  いずれも当該 transaction 内に限定して設定します。
- **競合を可視化**: lock を取れない場合は記録した上で
  `progressive temporal retrieval busy; retry shortly` を raise します。安価な
  回答へ黙って fallback はしません。黙った格下げは正しい結果と区別が付かない
  ためです。

## Sharded replay

replay は `--shard-count` と `--shard-index` で決定的な lane に分割できます。
会話の選択は `conv_id` の md5-modulo です。

- 2 つは必ず同時に指定します。`--shard-count` は 2..16、`--shard-index` は
  0..count-1。違反は処理開始前に raise します。
- stale claim の reset と pending decision の選択も同じ座標を取るため、lane
  同士が互いの decision を奪ったり適用したりすることはありません。
- 各 lane は自分の shard を run の progress detail に記録します。停止した lane
  を log を読まずに識別できます。

## Pointers

- [既存 facts guide](EXTRACTED_FACTS.ja.md)
