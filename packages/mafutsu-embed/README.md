# mafutsu-embed

**Canonical BGE-M3 embed client / server / norm** for this package.
The wire contract is `docs/EMBED_CONTRACT.md`.

## Install profiles

| profile | 内容 | 用途 |
|---|---|---|
| `mafutsu-embed` | 追加依存ゼロ (stdlib urllib; numpy があれば norm が加速) | HTTP client + norm — 消費側の大多数 |
| `[server]` | fastapi / pydantic / uvicorn | `python -m mafutsu_embed.server` |
| `[bge-local]` | FlagEmbedding / torch | in-process provider / server の model 実体 |

## 使い方 (client)

```python
from mafutsu_embed import EmbedClient, encode, encode_batch, promote_legacy_token_env

promote_legacy_token_env()   # TEXTBOOK_EMBED_TOKEN → BGE_EMBED_TOKEN (idempotent)
vec = encode("long-term memory")          # singleton, env-driven
```

Backend 選択 (未設定は明示エラー — silent 6GB DL しない):
`TEXTBOOK_EMBED_URL`/`BGE_EMBED_URL` (HTTP) / `EMBED_PROVIDER=bge-ondemand`
(compose 起動) / `EMBED_PROVIDER=bge-inprocess` (要 `bge-local` extra)。

## Port の SoT (2 mode、collapse 禁止)

- **always-on** (a long-running service): default **8082** (`BGE_EMBED_PORT`、legacy `BGE_PORT` も受理)
- **on-demand** (compose `bge` profile): **8086** (`BGE_ONDEMAND_PORT`)

bind は `mafutsu_embed.config.resolve_bind()` が一元解決し起動時に必ずログする
(default 127.0.0.1 — 他のマシンから到達させる node は `BGE_EMBED_HOST=0.0.0.0` を明示)。

## 消費 repo への配布

vendored wheel + hash pin (git 依存は不可 — remote docker build に認証が無い)。
手順は `RELEASE.md`。稼働版の観測点は `/health` の `kit_version`。
