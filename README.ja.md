[English](README.md) · **日本語**

# hippocampus-mcp

AI エージェントのための長期記憶・知識基盤です。

hippocampus-mcp は、ローカルのエージェントセッション、エクスポートした会話、
人間が編集するノート、研究論文を PostgreSQL + pgvector に蓄積し、任意の MCP
クライアントから検索可能にします。複数のエージェントを使っていても、判断、
失敗から得た教訓、学習内容が1つの context window とともに消えません。

役割は4つです。

1. **Capture** — Claude Code、Codex、Kimi、Grok、ChatGPT、claude.ai、
   Antigravity の会話を取り込む。
2. **Consolidate** — message、summary、fact、日記、project 横断 agent memory
   へ整理する。
3. **Evolve** — 人間が承認する wiki、コード再利用検出、安全な arXiv 研究導入で
   知識を更新する。
4. **Recall** — capability-gated MCP tools と、任意の OAuth connector から
   必要な記憶だけを取り出す。

データベースが source of truth です。外部モデル呼び出し、remote embedding、
SessionStart inject、共有、継続的な論文探索はすべて明示的 opt-in です。

## 全体像

```text
local session / export / paper
                │
                ▼
       parse → scrub → sanitize
                │
                ▼
      PostgreSQL + pgvector
       ├─ experience   conversation / message / summary
       ├─ memory       fact / diary / ghost / link
       ├─ knowledge    wiki / library / arXiv
       └─ reuse        repository 横断 code index
                │
                ▼
     MCP search / SessionStart inject / web connector
```

## 利用できるレイヤー

| レイヤー | 役割 | 既定 |
|---|---|---|
| Conversation memory | ingest した会話の hybrid search | Core |
| Summary / segment | 長い会話のコンパクトな想起 | 任意 job |
| Extracted facts | 判断・設定・嗜好を高信号化 | 任意 job |
| Ghost memory | project 横断の agent rule / feedback | default-deny 昇格 |
| Diary | 日次の一人称 reflection と grounding audit | 任意 job |
| Wiki | 人間レビュー付き、append-only な知識更新 | feature flag |
| Library / arXiv | sanitize 済み書籍・研究論文検索 | library tier |
| deja-code | repository 横断 prior-art / 重複検索 | code tier |
| Multi-user sharing | tenant / owner / team / org ACL | multi-user tier |
| Remote connector | claude.ai 向け read-only OAuth surface | 別 service |

Version 3.0.0 は、独立 gate を持つ2つの大きな追加を導入します。

- **Temporal Facts migration 039** は、有効期間、lineage、dispute、更新 provenance、
  preflight gate、content 検証付き rollback を追加します。3.0.0 に含まれ、
  operator が preflight を通して適用するまで off です。
- **arXiv Grinder Phase 0S** は rate limit と evidence gate を備えた継続探索
  loop です。review 済み metadata-only 実装は 3.0.0 に含まれます。
  formal evidence collection、自動 ingest、cron、paid-model call、
  deployment は operator が許可するまで off です。

機能状態と文書の入口は [docs/README.ja.md](docs/README.ja.md) を参照してください。

## クイックスタート

必要なもの:

- Python 3.11+
- `PATH` 上の `psql`
- Docker、または pgvector を導入した既存 PostgreSQL

```bash
git clone https://github.com/hrmtz/hippocampus.git
cd hippocampus
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/pip install -e packages/mafutsu-embed

# DB、embedding、任意の ghost reader を対話設定
.venv/bin/hippocampus init

# secret を表示せず診断
.venv/bin/hippocampus doctor

# ローカル会話を1種類 ingest
.venv/bin/hippocampus ingest claude-code
```

semantic search なしの非対話 install:

```bash
.venv/bin/hippocampus init --yes --embed none
```

`none` の場合、vector 不要の tool だけが公開されます。model の silent download や
vector の silent backfill は行いません。

## MCP server の登録

`hippocampus init` が出力する snippet を使うか、MCP client に次を設定します。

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

working-directory wrapper により、別 project から client を起動してもこの checkout
の `.env` を読み込みます。

client を再起動して、次を試します。

```text
search_personal_memory("以前直した postgres deadlock")
list_recent_conversations(days=7)
search_facts("deployment の好み")
search_ghost_memory(current_project="my-repo")
search_library("long-term agent memory", work="arxiv")
```

backing schema と設定が利用可能な tool だけが公開されます。

## Ingest と consolidation

```bash
.venv/bin/hippocampus ingest --list

# incremental local source
.venv/bin/hippocampus ingest claude-code
.venv/bin/hippocampus ingest codex
.venv/bin/hippocampus ingest kimi
.venv/bin/hippocampus ingest grok
.venv/bin/hippocampus ingest antigravity

# export archive
.venv/bin/hippocampus ingest chatgpt /path/to/export.zip
.venv/bin/hippocampus ingest claude-ai /path/to/export.zip

# 任意の consolidation job
.venv/bin/hippocampus summarize
.venv/bin/hippocampus extract-facts --limit 100
.venv/bin/hippocampus diary
```

consolidation command には `.venv/bin/pip install '.[scoring]'` と model key の
設定が必要です。

すべての conversation source は parse、credential scrub、embed、transactional
upsert、vector coverage 検証という同じ境界を通ります。

## Embedding の選択

`hippocampus init` は次を選択できます。

- `none` — recency / direct lookup tool のみ。query-based search は非公開。
- `bge-ondemand` — 最初の利用時に local BGE-M3 container を起動し、idle 後停止。
- `bge-http` — 常駐 local または remote BGE-compatible endpoint。
- `bge-inprocess` — optional model を Python process 内に load。

single-machine の推奨は `bge-ondemand` です。詳細は
[INSTALL.md](INSTALL.md) と [docs/BGE_ONDEMAND.ja.md](docs/BGE_ONDEMAND.ja.md)。

## Safety model

- conversation text と vector は自分の PostgreSQL に保存。
- credential scrub は best-effort であり、security guarantee ではない。
- 外部由来の retrieval content は untrusted data として frame。
- arXiv text は confined root 内で抽出し、sanitize / risk score を通し、
  `active` の paper だけを検索対象にする。
- Ghost 昇格には memory metadata と人間が編集する allowlist の両方が必要。
- context inject、multi-user share、remote access、自動 job は明示的に有効化する。
- migration は manifest、ledger、tier、high-risk preflight gate を使用する。

機密情報を ingest する前に [PRIVACY.md](PRIVACY.md) を読んでください。

## ドキュメント

- [ドキュメント案内](docs/README.ja.md)
- [Install / 運用](INSTALL.md)
- [Architecture](docs/ARCHITECTURE.ja.md)
- [Privacy / trust boundary](PRIVACY.md)
- [Ghost memory](docs/GHOST_LAYER_USER.ja.md)
- [Extracted / Temporal Facts](docs/EXTRACTED_FACTS.ja.md)
- [arXiv knowledge pipeline](docs/ARXIV.ja.md)

設計履歴はこの public snapshot に含まれません。

## Project status

SLA はありません。
package metadata が pre-1.0 の間は minor release でも interface が変わる可能性が
あります。運用上の release line は Git tag です。Issue / PR は歓迎します。
