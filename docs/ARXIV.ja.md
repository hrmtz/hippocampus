# arXiv knowledge pipeline

hippocampus は研究論文を untrusted knowledge source として扱います。paper は book
と同じ surface から検索できますが、confined extraction、sanitize、status gate
を通過したものに限ります。

## 現在の状態

| Capability | 状態 |
|---|---|
| migration 036 / `source='arxiv'` | 利用可能 |
| 手動 ingest / refresh | 利用可能 |
| `search_library(..., work="arxiv")` | 利用可能 |
| version change 時の atomic replacement / re-scan | 利用可能 |
| Grinder Phase 0S implementation | 3.0.0 に同梱 |
| formal Phase 0S evidence collection | operator が許可するまで off |
| 自動 ingest / cron / paid-model screening | operator が許可するまで off |

metadata-only grinder 実装は 3.0.0 に含まれます。production の自己更新 loop
ではありません。Phase 0S は、自動探索が Phase 1 に進む価値と安全性を持つか
評価する段階です。formal evidence cycle と Phase 1 は、operator が許可するまで
off です。

## Data path

```text
arXiv metadata + e-print
  → host-wide shared request gate
  → confined TeX expansion
  → pandoc sandbox（PDF / abstract fallback）
  → Unicode/control / prompt-token sanitizer
  → risk telemetry + active/rejected
  → chunk + embed
  → library.books / library.chunks
  → search_library(work="arxiv")
```

paper は library schema を再利用します。

- `book_id`: version suffix を除く `arxiv:<id>`。
- `source`: `arxiv`。
- `arxiv_version`: ingest 済み最新 version。
- `status`: `active` / `suspended` / `rejected`。
- `injection_risk` / `sanitize_flags`: paper-level telemetry。
- `extract_method`: TeX / PDF / abstract-only。

retrieve できるのは `active` だけです。

## なぜ強い境界が必要か

prompt-injection 研究は攻撃文字列をそのまま引用します。paper text を trusted
instruction として扱うと、library search が indirect injection channel になります。

defense in depth:

1. `\input` / `\include` は extraction root 内だけで解決し、cycle / depth / size
   を制限。
2. Pandoc sandbox を backstop として使用。
3. archive member / download byte を上限管理。
4. entity decode 後に Unicode control / format character を除去。
5. model-specific control token を escape。
6. title / author も body と同じ sanitizer を通す。
7. retrieval は paper を untrusted reference data として frame。

flag は telemetry であり安全証明ではありません。operator は reject threshold を
指定できます。既定は研究資料を保持しつつ risk metadata を残します。

## 手動 ingest

The operator script shown here is not included in this public snapshot.


database credential を shell history に書かず、SOPS 等で subprocess に注入します。

## Version change

API が新 version を返した場合、または `--refresh` を使った場合、old chunk、
rebuild した book row、新 chunk を 1 database transaction で置換します。永続化
された suspension window はありません。refresh が失敗すれば rollback して従来の
active version を取得可能なまま保ち、成功時は新 status と content を同時公開します。

## Grinder Phase 0S

Phase 0S は metadata-only で reversible です。

できること:

- bounded candidate metadata の discovery / screen。
- host-wide request-start interval の強制。
- digest-bound engineering / formal evidence。
- human labeling queue。
- yield / safety / calibration uniqueness report。

してはいけないこと:

- PostgreSQL connection。
- e-print / PDF fetch。
- LLM call。
- paper ingest。
- cron install。
- engineering smoke を formal evidence とみなすこと。

formal evidence は固定 owner-only root、freeze した evaluation condition、
append-only label、atomic publish、full digest validation、fail-closed reader を
使用します。収集後に evidence を改変して有利な report を作れないようにするためです。

## Promotion gate

Phase 1 は exact-revision implementation review が clean で、Phase 0S evidence が
次を満たした後に限ります。

- candidate yield が material。
- sanitizer / policy signal が測定可能。
- human label が reproducible。
- request pacing / evidence lifecycle を bypass できない。
- cost / false-positive burden が許容範囲。

それまでは手動 ingest が production path です。

## Pointers

- [Privacy](../PRIVACY.md)
