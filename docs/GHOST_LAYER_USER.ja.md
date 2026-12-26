# Ghost memory

Ghost memory は agent の project 横断 rule / feedback layer です。「X を確認しないと
この failure が再発する」のような教訓を扱い、conversation search の複製ではありません。

## Trust model

promotion には2つの独立 signal が必要です。

1. memory frontmatter が `scope: shared`。
2. human-edited allowlist に `<source_project>/<memory_slug>`。

さらに content scan を通します。不足・矛盾があれば promotion しません。
`shared-restricted` は reserved ですが現在 promotion できません。discovery は対象外
とし、restricted-allowlist sync 未実装のため dub synchronizer も拒否します。
project-local のまま保持してください。`current_project` は caller-attested で、
hostile multi-tenant auth の代用にはなりません。remote connector transport は
ghost search 自体を公開しません。legacy authenticated SSE transport は shared ghost
memory を検索できますが、server-verified project identity を持たないため
`include_restricted=true` を embed / DB access 前に拒否します。local stdio は
same-user compatibility の caller-attested behavior を維持します。

## Setup

```bash
hippocampus init --ghost
hippocampus ghost status
hippocampus ghost promote
```

`ghost promote` は human allowlist を編集するだけで PostgreSQL row は書きません。
承認後、dub synchronizer を dry-run してから実行します。

The operator script shown here is not included in this public snapshot.


injected env には `PG_URL_AGENT_DUB` が必要で、BGE が healthy、現在 host が
synchronizer の allowed-host set に含まれる必要があります。MCP server 用
`PG_URL_AGENT_READ_MCP` は別に provision します。schedule 前に run / audit row
を確認します。

## States (release candidate)

ghost memory は awake / dormant / withdrawn の3状態です。ファイルも行も消しません。
ファイルを戻せば行は戻ります。

awake が既定です。session start hook が注入し、search も返します。dormant は
注入しません。ただし今開いている project 自身の memory は注入します。search は
dormant を返し、`[dormant]` と印を付けます。withdrawn は注入も検索もされません。
nightly dub は、ファイルが `scope: private` または `shared-restricted` のとき、
または2回連続で見当たらないとき、その行を withdrawn にします。allowlist に
無いファイルは skip し、既存の行はそのままです。その run でファイルが1つも
出なかった project は数えません。purge tombstone は復元しません。

project memory は、session start でその project を
`HIPPOCAMPUS_GHOST_SLEEP_PROJECT_DAYS` 日（既定 30）開いていなければ dormant に
なります。それ以外は、`HIPPOCAMPUS_GHOST_SLEEP_UNSERVED_DAYS` 日（既定 90）
served がなく、かつ同じ窓で session start がその project を開いていないときだけ
dormant になります。awake は id を返した read があれば served です。dormant を
served にするのは session start だけです。その project での session start は、
id が返っていなくても、その project の memory をすべて awake に保ち、dormant を
起こします。search、list、近傍展開は project を開かず、dormant も起こしません。
同じ窓の内側で初めて入った、または変わった memory は awake のままです。
dub の project 名と hook の project 名は `personal.canonical_project_slug` を通して
比べます。SSH remote、HTTPS remote、remote の無い checkout は同じ project です。
directory 名と違う CLAUDE.md の見出しは、保存された文字列のままです。暦月の最初の
成功 run で、dub は前月に dormant になった件数とタイトル（最大40件）を投稿します。

## Search

```text
search_ghost_memory(
  query="migration rollback lesson",
  current_project="my-repo",
  n_results=10
)
```

empty query は vault 上位を列挙します。dormant の行は `[dormant]` と印が付きます。ranking は activation、incident prevention、
endorsement/correction、recency、semantic similarity を組み合わせ、返された memory
を bump します。`[[wikilink]]` neighbor も同じ visibility rule で展開できます。

## Memory の評価

ranking の judgement 3 項は user しか供給できません。

```text
record_ghost_signal(
  slug="backup-before-destructive-ops",
  kind="prevention",
  note="rewrite 前の checkpoint があったから rollback できた"
)
```

`kind` は `endorsement` (+0.3) / `correction` (−0.4) / `prevention` (+0.5)。
activation bump (1 回 +0.2) より大きいので、1 件で順位が動き、correction は
retrieval 数回分を打ち消します。

記録するのは **user が実際に「役に立った / 誤導された / 事故を防いだ」と言った時
だけ** です。同意は endorsement ではありません — 短い相づちは、
保存された rule が正しかったかについて何も言っていません。会話の流れから推論して
書くことは design が禁じており、かつ自滅的です (agent 自身の印象で育つ ranking は
feedback ではなくなります)。

`note` は必須で evidence として保存されます。後から検証できない signal は、
捏造された signal と区別がつきません。`source_project` は同じ slug が複数
project に存在する時だけ渡します — 曖昧な場合は何も書かず候補を返します。

評価しても activation / recency は動きません。判断することと使うことは別の
event だからです。

評価できるのは scope='shared' の memory だけです。shared-restricted は意図的に
対象外にしています。この関数は slug をテーブル全体に対して解決するため、search
が課している allowlist 判定なしに受理すると、まさに allowlist が隠している memory
について「存在するか」を答えてしまうからです。

同一 project 内でも曖昧な場合 (同じ note を 2 つの chassis が dub した等)、候補一覧に
memory_id が付きます。slug の代わりにこれを渡してください。

migration 043 以前はこの 3 項に writer が存在せず、ranking は activation だけで
動きました。`prediction_error_ewma` はこの tree に writer がなく、0 のままです。

## SessionStart inject

search と automatic inject は別です。inject は small / project-bound に保ちます。

```bash
HIPPOCAMPUS_GHOST_DISABLE=1 <client>
```

recent conversation-topic inject は別の triple gate / kill switch を持ち、ghost では
ありません。

## Audit / correction

search / expansion は read audit、promotion は source / action を記録します。修正は
ranked DB row を直接編集せず source memory を更新して normal dub path を使います。

## Remove

現在、supported な `hippocampus ghost purge` command はありません。remove は通常の
CLI workflow ではなく manual DB incident operation です。operator が明示承認した
場合だけ rollback playbook の review checklist を使います。

1. promotion schedule stop。
2. exact project/slug inspect。
3. soft-delete + tombstone。
4. visible view / search から消えたことを確認。
5. retention requirement がある場合だけ hard-delete。

ではありません。manual SQL 実行前に exact target、backup、SQL role、retention
判断を確定します。

## Ghost ではないもの

verified external knowledge、credential store、無制限の project data sharing、
source evidence の代替ではありません。memory file の存在だけでは有効化されません。
