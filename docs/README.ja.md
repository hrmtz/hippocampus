# ドキュメント案内

このディレクトリには性質の違う3種類の文書があります。すべてを「現行仕様」として
読まないでください。

## 最初に読む文書

| 目的 | 文書 |
|---|---|
| Install / upgrade | [INSTALL.md](../INSTALL.md) |
| 全体構成 | [ARCHITECTURE.ja.md](ARCHITECTURE.ja.md) |
| Privacy / trust boundary | [PRIVACY.md](../PRIVACY.md) |
| Embedding 診断 | [BGE_ONDEMAND.ja.md](BGE_ONDEMAND.ja.md)、[EMBED_CONTRACT.ja.md](EMBED_CONTRACT.ja.md) |

## Memory / knowledge layer

| レイヤー | Guide | 状態 |
|---|---|---|
| Extracted facts | [EXTRACTED_FACTS.ja.md](EXTRACTED_FACTS.ja.md) | 利用可能 |
| Temporal Facts migration 039 | [TEMPORAL_FACTS.ja.md](TEMPORAL_FACTS.ja.md) | Release candidate、operator が適用するまで off |
| Ghost memory | [GHOST_LAYER_USER.ja.md](GHOST_LAYER_USER.ja.md) | 利用可能、opt-in |
| Diary | [DIARY.ja.md](DIARY.ja.md) | 利用可能、opt-in |
| Diary reflections import + retrieval | [DIARY_REFLECTIONS.ja.md](DIARY_REFLECTIONS.ja.md) | Release candidate、operator が有効化するまで off |
| Wiki | [WIKI_LAYER.md](WIKI_LAYER.md) | 利用可能、feature flag |
| arXiv library / grinder | [ARXIV.ja.md](ARXIV.ja.md) | 手動 ingest 利用可能、grinder Phase 0S 候補 |
| claude.com/blog library | [CLAUDE_BLOG.ja.md](CLAUDE_BLOG.ja.md) | 手動 ingest 利用可能、自動化は operator が有効化するまで off |
| Repository 横断 code memory | [DEJA_CODE.md](DEJA_CODE.md) | 利用可能、code tier |

## Access / operation

- [CONNECTOR.ja.md](CONNECTOR.ja.md) — claude.ai 向け read-only OAuth connector。
- [SECRETS_HARDENED.ja.md](SECRETS_HARDENED.ja.md) — 任意の SOPS 運用。

## 状態の意味

- **利用可能** — この tree に存在し通常テストの対象。
- **opt-in** — 実装済みだが設定または schedule するまで無効。
- **feature flag** — schema があっても read/write は明示的に無効化可能。
- **release candidate** — 実装・検証済み。operator が release、activate、
  または apply するまで off。
- **design** — 提案・判断履歴。operator contract ではない。

## 履歴資料

設計履歴、operator handoff、review evidence はこの public snapshot に含まれません。
