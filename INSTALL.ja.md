# インストールと運用

[English](INSTALL.md)

このガイドは single-owner install を対象とします。multi-user、connector、
release-candidate migration は別の opt-in です。

## 前提

- Linux または WSL2
- Python 3.11+
- PostgreSQL client tool（`psql`、backup workflow では `pg_dump`）
- Docker Compose、または pgvector 対応 PostgreSQL
- local BGE-M3 load 中に約 6 GB の空き RAM

## 1. Install

```bash
git clone https://github.com/hrmtz/hippocampus.git
cd hippocampus
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/pip install -e packages/mafutsu-embed
```

`mafutsu-embed` は全 embedding mode が使う canonical client/server kit です。
repository-local の別 package なので、`hippocampus-mcp` の install だけでは
導入されません。

in-process BGE では model runtime も追加します。

```bash
.venv/bin/pip install '.[bge-local]'
```

model-backed summary、fact、diary、wiki job には scoring extra も必要です。

```bash
.venv/bin/pip install '.[scoring]'
```

## 2. 初期化

推奨経路は local PostgreSQL + on-demand BGE です。

```bash
.venv/bin/hippocampus init --db local --embed bge-ondemand
```

interactive `init` は mode `0600` の `.env` と DB password を作成し、compose DB
を起動し、core migration を適用します。任意で ghost read role を用意し、MCP
登録 snippet を表示します。

5432 が使用中なら PG port を変更します。

```bash
.venv/bin/hippocampus init --pg-port 55432 --embed bge-ondemand
```

既存 PostgreSQL を使う場合:

```bash
PG_URL_FROM_SECRET_STORE='postgresql://…' \
  .venv/bin/hippocampus init --db existing \
  --pg-url-env PG_URL_FROM_SECRET_STORE --embed bge-http
```

DSN は command argument より環境変数を使います。remote DB では会話本文が network
を通るため private network または TLS を使用してください。

## 3. 診断

```bash
.venv/bin/hippocampus doctor
```

doctor は credential value を出さず、config、DB connectivity、migration state、
vector coverage、embedding status を報告します。出力は issue に貼れる前提ですが、
`.env` や復号済み secret は貼らないでください。

## 4. MCP 登録

checkout を working directory に保ち、正しい `.env` を読み込ませます。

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

`hippocampus init` は bare command snippet と working-directory wrapper 作成手順を
別々に表示します。上の JSON は `command` / `args` 対応 client 向けに wrapper を
inline 表現したものです。設定変更後は client を再起動します。

## 5. Ingest と確認

```bash
.venv/bin/hippocampus ingest --list
.venv/bin/hippocampus ingest claude-code
.venv/bin/hippocampus doctor
```

新しい MCP session から `list_recent_conversations` と
`search_personal_memory` を呼びます。

## Embedding backend

| Mode | 動作 | 適した用途 |
|---|---|---|
| `none` | semantic tool を隠し、vector 必須 ingest は拒否 | metadata / recency-only 評価 |
| `bge-ondemand` | 最初の request で compose BGE を起動し、idle 後終了 | 推奨 single-machine 構成 |
| `bge-http` | persistent BGE-compatible HTTP endpoint | shared / always-on service |
| `bge-inprocess` | MCP Python process 内に model load | process RAM / startup cost を許容できる場合 |

on-demand status check は model を起動しません。

```bash
.venv/bin/hippocampus doctor
```

persistent local HTTP mode は on-demand と異なる `.env` state が必要です。mode
`0600` の editor で `BGE_EMBED_URL=http://127.0.0.1:8086`、空でない
`BGE_EMBED_TOKEN`、`BGE_RESTART_POLICY=unless-stopped` を設定し、
`EMBED_PROVIDER=bge-ondemand` と `BGE_ONDEMAND_IDLE_SECONDS` を削除します。

```bash
docker compose --profile bge up -d bge
.venv/bin/hippocampus doctor
docker compose stop bge
```

model cache 修復時に compose の `pg_data` volume を削除しないでください。

## Migration tier

```bash
# default core
.venv/bin/hippocampus migrate

# opt-in surface
.venv/bin/hippocampus migrate --with-library
.venv/bin/hippocampus migrate --with-code
.venv/bin/hippocampus migrate --with-multiuser \
  --company-multiuser-preflight /path/to/preflight.json

# row-count threshold 到達後だけ ghost HNSW
.venv/bin/hippocampus migrate --include-optional

.venv/bin/hippocampus migrate --status
.venv/bin/hippocampus migrate --dry-run
```

順序の唯一の正本は `migrations/manifest.yaml` です。down migration、重複 numeric
prefix、non-transactional entry があるため SQL file を glob してはいけません。

ledger 導入前から schema が存在する DB では、内容を確認してから baseline します。

```bash
.venv/bin/hippocampus migrate --status
.venv/bin/hippocampus migrate --baseline
```

`--baseline` は SQL を実行せず ledger に記録します。

## Optional layer

### Ghost memory

```bash
.venv/bin/hippocampus init --ghost
.venv/bin/hippocampus ghost status
.venv/bin/hippocampus ghost promote
```

promotion は default-deny です。[Ghost memory](docs/GHOST_LAYER_USER.ja.md) を参照。

### Library / arXiv

```bash
.venv/bin/hippocampus migrate --with-library
```

[arXiv pipeline](docs/ARXIV.ja.md) を参照。grinder は production cron job では
ありません。

### deja-code

```bash
.venv/bin/hippocampus migrate --with-code
.venv/bin/hippocampus deja doctor
```

indexing には repository の明示 allowlist が必要です。

### Connector

OAuth connector は narrow allowlist を持つ別 process です。stdio server を直接公開
しません。先に必要な SDK/runtime floor を install します。

```bash
.venv/bin/pip install '.[connector]'
```

[Connector](docs/CONNECTOR.ja.md) を参照。

## 自動化

schedule 前に manual ingest を1回成功させます。application 自身が checkout の
`.env` を読みます。dotenv file を shell code として source してはいけません。

```cron
0 3 * * * flock -n /tmp/hippocampus_ingest.lock sh -c 'cd /absolute/path/hippocampus && exec .venv/bin/hippocampus ingest claude-code' >> /absolute/path/hippocampus-ingest.log 2>&1
```

absolute path を使用します。model/API failure が raw capture を
無効にしないよう consolidation job は分離します。

## Upgrade

```bash
git fetch origin
git switch main
git pull --ff-only
.venv/bin/pip install .
.venv/bin/pip install -e packages/mafutsu-embed
.venv/bin/hippocampus migrate --status
.venv/bin/hippocampus migrate --dry-run
```

production install は `main` または明示選択した release tag に留めます。`dev` は
意図的な development environment だけで使います。

material schema change の適用前に、operator guide と status を読み、復元可能な
backup を取り、required preflight と target DB identity を確認し、rollback
artifact / receipt を保持して manifest runner で適用します。

確認後、選択 tier を適用します。

```bash
.venv/bin/hippocampus migrate
```

library、code、multi-user tier を既に使う deployment は、導入時と同じ
`--with-library`、`--with-code`、または gate 済み `--with-multiuser` flag を
付けます。省略した tier の pending migration は適用されません。

Version 3.0.0 は Temporal Facts migration 039 を含みますが、package upgrade は
apply の許可ではありません。preflight と明示 operator authorization が必要です。

## Troubleshooting

- semantic tool がない: embed mode を確認して doctor。
- 初回 BGE timeout: model download/startup を待ち compose log を確認。
- ingest が missing vector を拒否: embedding を復旧し coverage を bypass しない。
- migration が blocked: `migrate --status` の preflight/checkpoint を読む。
- MCP に新 tool がない: client を再起動。capability は server boot 時に決まる。
- PG port conflict: `init --pg-port` で再実行。

problem report には doctor output、実行 command、migration status を含め、`.env`、
復号済み secret、raw DSN は含めません。
