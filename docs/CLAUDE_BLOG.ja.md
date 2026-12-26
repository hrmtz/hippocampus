# claude.com/blog knowledge pipeline

hippocampus は Anthropic の product blog を **untrusted** な外部 source として
取り込みます。扱いは arXiv paper と同じで、sanitize、risk telemetry、status
gate を通過した記事だけが book / paper と並んで検索できます。

## 現在の状態

| Capability | 状態 |
|---|---|
| migration 042 / `source='claude_blog'` | 利用可能 |
| sitemap discovery（英語記事） | 利用可能 |
| 手動 ingest / refresh | 利用可能 |
| `search_library(..., work="claude_blog")` | 利用可能 |
| content hash による変更検出 / atomic chunk 置換 | 利用可能 |
| 自動 ingest / cron / systemd timer | operator が有効化するまで off |

自動 ingest は operator が schedule するまで off です。まず手動 sweep を実行し、
そこで報告される extract_method と sanitize flag の分布を確認してください。

## Data path

```text
claude.com/sitemap.xml
  → host allowlist 付き HTTPS fetch（claude.com のみ、redirect も再検証）
  → shared request gate（1 req/s、専用 state dir）
  → stdlib HTML 抽出（w-richtext → main → body）
  → Unicode/control / prompt-token sanitizer
  → risk telemetry + active/rejected
  → sha256 content hash
  → chunk + embed
  → library.books / library.chunks
  → search_library(work="claude_blog")
```

記事は library schema を再利用します。

- `book_id`: `claude_blog:<slug>`
- `source`: `claude_blog`
- `author`: `Anthropic`
- `published`: ページの `BlogPosting` metadata に載る公開日
- `content_hash`: chunk 化した sanitize 済み文書の sha256
- `fetched_at`: 最後に fetch が成功した時刻（公開日ではない）
- `status` / `injection_risk` / `sanitize_flags`: arXiv layer と同じ
- `extract_method`: `html_richtext` / `html_main` / `html_body`

retrieval に出るのは `active` の行だけです。

## Anthropic 自身のサイトを untrusted のままにする理由

trust tier は publisher が誰かで決めません。むしろこの source は例外を作るのに
最も向かない場所です。

1. **Claude について書かれた文章は、Claude に向けた文章を置く場所として最も
   leverage が高い**。agent が自分自身について考えるときに retrieval される
   のがまさにここだからです。
2. Anthropic 自身の security 記事は攻撃文字列を原文のまま引用します。arXiv
   layer に sanitizer が必要になったのと同じ性質です。
3. 評判で決めた信頼は、origin や CDN を奪った相手にそのまま引き継がれます。

sanitize flag は telemetry であって「無害である証明」ではありません。自動
rejection は default 無効で、`--reject-threshold` で opt-in します。

**ただしこの source で `--reject-threshold` を有効にする前には必ず測り直して
ください。** 「エージェントへの指示」を主題にした corpus は、「エージェントへの
指示」を検出する scanner と正面衝突します。この source の `injection_risk` は
ほぼ話題を測っているだけで、実際に守っているのは retrieval frame と token
escape です。閾値を決める前に測り直してください。

## 手動 ingest

DB に一切触らずに抽出品質と sanitize telemetry を確認できます。

The operator script shown here is not included in this public snapshot.


実 ingest:

The operator script shown here is not included in this public snapshot.


credential は SOPS などの process スコープ注入で渡し、shell history に DSN を
残さないでください。事前に migration 042 の適用が必要です。

## 変更検出

このサイトは feed を公開しておらず、sitemap にも `<lastmod>` がありません。
差分を取れる timestamp が存在しないため、変更検出は `content_hash`（chunk 化
した sanitize 済み title + description + body の sha256）で行います。

- hash が同じ → skip し、`fetched_at` だけ更新
- hash が変化（または `--refresh`）→ 旧 chunk・book 行の再構築・新 chunk を
  1 トランザクションで置換。失敗時は rollback し、直前の版が retrieval に
  残ります。

hash が抽出後の本文から作られる以上、**refresh sweep は毎回全ページを fetch
します**。1 req/s なので巡回時間は記事数に比例します。upstream にこれより
安価な probe は存在しません。

sanitizer を更新すると hash が変わり、該当記事が rebuild されます。これは
意図した挙動です（その場合、保存済み chunk は実際に stale です）。

sweep を運用する前に知っておくべき挙動が 2 つあります。

- **quarantine された記事は明示的に解除するまで戻りません。** skip は保存済み
  status をそのまま報告するため、過去の `--reject-threshold` で `rejected` に
  なった記事は、本文が変わらない限り再判定されません。`--refresh` で再評価
  してください。
- **削除・改名された記事は自動では消えません。** fetch が失敗して sweep が
  error を報告するだけで、既存行は古い chunk を返し続けます。撤去は現状
  手動で `DELETE FROM library.books WHERE book_id = 'claude_blog:<slug>'`
  です（chunk は cascade）。

## 抽出

本文は Webflow の rich-text container に入っています。container 選択は段階的に
degrade し、どの段で落ちたかは `extract_method` と flag に必ず現れます。

| Container | `extract_method` | Flag |
|---|---|---|
| 最大の `w-richtext` 要素 | `html_richtext` | — |
| `<main>` | `html_main` | `html_no_richtext` |
| 文書全体 | `html_body` | `html_no_main` |

rich-text を優先するのは整形の趣味ではなく retrieval 品質の判断です。`<main>`
には newsletter CTA、pricing button、関連記事 rail が含まれ、しかもそれは全記事
で同一です。取り込めばすべての記事にほぼ同一の chunk が生まれ、boilerplate が
retrieval 枠を prose と奪い合います。

サイト改修で rich-text marker が消えても ingest は止まらず、`html_no_richtext`
を報告して動き続けます。sweep の集計でこの flag の件数を監視してください。

その他の flag: `html_no_ldjson`（metadata block が無い / 壊れている）、
`html_no_published_date`（日付が無い、または未知の書式 — 推測せず NULL を保存）、
`html_short_text`、`html_empty`、`html_parse_error`。

## スコープ

英語記事 `https://claude.com/blog/<slug>` のみ。`/ja/blog/` は同一記事の翻訳
であり、両方入れると 1 記事に対して 2 つの chunk 集合が retrieval に載るため
除外しています。`claude.com/docs` は別 corpus で、本 layer の対象外です。

## 関連

- [arXiv pipeline](ARXIV.ja.md) — 本 layer が模した先
- [Privacy](../PRIVACY.ja.md)
