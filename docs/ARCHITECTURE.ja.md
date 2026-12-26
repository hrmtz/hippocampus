# Architecture

hippocampus-mcp は、raw experience、consolidated memory、curated knowledge、
retrieval の境界を明示した local-first memory system です。

## 設計原則

1. **PostgreSQL が durable source of truth。** local file は入力、設定、review
   artifact のいずれか。
2. **記録と信念を分ける。** transcript は発言、fact は蒸留した claim、wiki は
   人間が承認した knowledge。
3. **optional layer は fail-closed。** schema、role、feature flag、embedding が
   欠けたら、その tool を隠す。
4. **untrusted text は data のまま扱う。** export、paper、connector result は
   scrub、bound、frame してから model context に入れる。
5. **high-risk change は戻せるようにする。** migration tier、preflight receipt、
   content digest、archive、rollback rehearsal で canonical data を守る。

## End-to-end flow

```text
                           CAPTURE
 local agent log ─┐
 export archive  ─┼─ adapter ─ parse ─ credential scrub ─┐
 arXiv / library ─┘                                     │
                                                        ▼
                        CONSOLIDATE
            ┌──────────────── PostgreSQL ────────────────┐
            │ conversation / message / summary / segment │
            │ fact / diary / feature flag / audit        │
            │ ghost memory / memory edge                  │
            │ library book / chunk / code index           │
            └──────────────────┬───────────────────────────┘
                               │
                  vector + lexical index + ACL
                               │
                               ▼
                            RECALL
        stdio MCP ─ terminal agent
        SessionStart hook ─ bounded project context
        OAuth connector ─ read-only claude.ai surface
        wiki HTTP ─ rendered human knowledge
```

## Layer model

### 1. Experience

`personal.conversations` と `personal.messages` は source identity、順序、
timestamp、platform、project、scrub 済み content を保持します。各 adapter は
異なる log format を共通 model に正規化し、upsert は idempotent です。

rollup summary と segment は原 transcript を置換せず、長い thread の compact
retrieval surface を作ります。

### 2. Consolidated memory

- `personal.extracted_facts` — 判断、嗜好、durable context。
- `personal.diary` — JST 1日1件の一人称 reflection。
- `agent.ghost_memories` — project を横断できる agent rule / feedback。
- `agent.memory_edges` — `[[wikilink]]` と spreading activation。

それぞれ trust と lifecycle の異なる projection です。

### 3. Curated knowledge

- `personal.wiki_pages.body_md` — 人間が review する subject note の source of
  truth。merge は stage し、apply / rollback は append-only revision。
- `library.books` / `library.chunks` — book と arXiv paper。confined extraction、
  sanitizer telemetry、status gate を通したものだけ retrieve。
- `code.*` — allowlist 制の repository 横断 code index。権限も別。

### 4. Temporal belief（3.0.0、operator-gated）

migration 039 は flat な extracted facts を temporal knowledge model に進化させます。

- fact は lineage に属する。
- validity interval で「時点 T に何を信じていたか」を表現。
- update decision と dispute で ambiguity を保存。
- source deletion 時も cascade repair record で provenance を保護。
- apply / rollback は preflight、stage timeout、content digest、sealed archive
  で gate。

実装は 3.0.0 に含まれます。schema apply と retrieval activation は
別々の判断で、operator が実行するまでどちらも off です。

## Retrieval

dense retrieval は normalized BGE-M3 vector、lexical retrieval は PostgreSQL
full-text / trigram index を使います。多くの search tool は比較不能な raw score を
直接混ぜず、candidate list を Reciprocal Rank Fusion で統合します。

主な surface:

- `search_personal_memory` — message-level hybrid recall。
- `search_conversations` — summary / segment。
- `search_facts` — high-signal facts。
- `search_ghost_memory` — activation ranking 付き agent memory。
- `search_library` — book / sanitize 済み arXiv。
- `get_diary` / `search_diary` — operator-only diary layer。
- `search_reflections` — operator-only の subjective testimony layer。明示的 /
  bounded / audited、既定は無効。詳細は
  [DIARY_REFLECTIONS.ja.md](DIARY_REFLECTIONS.ja.md)。

起動時 capability gate が schema、role、feature flag、embedding を確認してから
optional tool を公開します。

## Embedding boundary

すべての provider は次の contract を守ります。

- schema が期待する固定 dimension。
- unit-normalized output。
- transport / normalization error を明示。
- text と vector を atomic に保存。
- ingest 後に coverage gate。

backend は `none`、on-demand BGE HTTP、persistent BGE HTTP、optional in-process
BGE。詳細は [EMBED_CONTRACT.ja.md](EMBED_CONTRACT.ja.md)。

## Ingest boundary

conversation adapter は conversation / message record を parse、normalize、scrub
してから返し、共通 pipeline が次を行います。

1. eligible text を embed。
2. conversation / message を transaction で upsert。
3. vector-required row の completeness を確認。
4. scoring / consolidation は別 job として実行。

scrub は adapter contract であり、pipeline 内の hidden second pass ではありません。

built-in adapter は ingest registry が直接構築します。このリポジトリ外の
adapter を登録する entry-point group はありません。

paper は prompt injection の引用を含み得るため、さらに confined TeX expansion、
sandbox conversion、Unicode control strip、token escape、risk telemetry、
status gating を通します。

## Access control

single-owner mode は operator connection と ghost / connector 専用 read role を
使用します。

multi-user mode は tenant、owner、team、organization identity を追加します。
principal は server-side で導出し、すべての personal-memory read に SQL predicate
を適用します。share / unshare は audit 付き DB function で、client は別 owner を
自己申告できません。

remote connector は別 process で、狭い read-only allowlist、OAuth audience check、
request budget、audit log を持ちます。

## Migration architecture

`migrations/manifest.yaml` が順序と tier の source of truth です。

- `core` — personal / agent memory。
- `library` — book / arXiv。
- `optional` — deferred index。
- `multiuser` — organization ACL。
- `code` — deja-code。

`hippocampus migrate` は ledger を記録し、`no_tx` に応じて transaction または fresh
autocommit session を選びます。high-risk entry は external preflight record と
verified checkpoint を要求できます。

migration の供給源は tracked manifest と、その後に適用される optional な
operator-local `migrations.local/` overlay のみです。plugin migration 機構は
存在しません。runner は entry-point discovery を一切行わず、installed
distribution が migration を持ち込むことはできません。plugin への migration
拡張は需要実証がなく deferred 判定です。hippocampus は plugin capability
group を読みません。

## Failure behavior

- embedding 未設定: semantic tool を隠し、vector-required ingest は明示失敗。
- embedding unreachable: silent text-only success にしない。
- optional schema 不在: dependent tool だけを隠す。
- audit write failure: policy が fail-open の read は継続するが、error を記録して
  transaction を rollback。
- migration evidence 不正: migration 開始前に拒否。
- paper invalid / quarantined: library retrieval から除外。

## Public snapshot

operator job、設計履歴、private boundary scanner はこの snapshot に含まれません。

## Repository map

```text
src/hippocampus/
  ingest/          adapter / shared pipeline
  library/         arXiv client / extract / sanitize / ingest
  deja/            cross-repository code index
  server.py        stdio MCP / capability gate
  connector*.py   remote MCP / OAuth
  migrate.py       manifest-driven runner
  wiki.py          staged knowledge update

migrations/        schema / manifest
docs/              current guide
```
