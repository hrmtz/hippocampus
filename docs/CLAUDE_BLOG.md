# claude.com/blog knowledge pipeline

hippocampus ingests Anthropic's product blog as an **untrusted** external
source, on the same terms as arXiv papers. Posts become searchable beside books
and papers, but only after sanitization, risk telemetry and status gating.

## Current status

| Capability | Status |
|---|---|
| Migration 042 and `source='claude_blog'` library rows | Available |
| Sitemap discovery (English posts) | Available |
| Manual ingest and refresh | Available |
| `search_library(..., work="claude_blog")` | Available |
| Content-hash change detection and atomic chunk replacement | Available |
| Automatic ingest / cron / systemd timer | Off until an operator enables it |

Automatic ingest stays off until an operator schedules it. Run a manual sweep
first and read the extraction-method and sanitizer-flag distributions it
reports.

## Data path

```text
claude.com/sitemap.xml
  → host-allowlisted HTTPS fetch (claude.com only, redirect-revalidated)
  → shared request gate (1 req/s, own state dir)
  → stdlib HTML extraction (w-richtext → main → body)
  → Unicode/control and prompt-token sanitizer
  → risk telemetry + active/rejected status
  → sha256 content hash
  → chunk + embed
  → library.books / library.chunks
  → search_library(work="claude_blog")
```

Posts reuse the library schema:

- `book_id`: `claude_blog:<slug>`.
- `source`: `claude_blog`.
- `author`: `Anthropic`.
- `published`: publish date from the page's `BlogPosting` metadata.
- `content_hash`: sha256 of the sanitized document that was chunked.
- `fetched_at`: last successful upstream fetch (not the publish date).
- `status`, `injection_risk`, `sanitize_flags`: as in the arXiv layer.
- `extract_method`: `html_richtext`, `html_main`, or `html_body`.

Only `active` rows are retrievable.

## Why an Anthropic-owned site is still untrusted

The trust tier is not conditioned on the publisher, and this source is the
worst place to make an exception:

1. Text *about* Claude is the highest-leverage place to put text aimed *at*
   Claude — it is what gets retrieved when the agent reasons about itself.
2. Anthropic's own security writing quotes attack strings verbatim, which is
   the same property that forced the arXiv layer to have a sanitizer.
3. Trust decided by reputation transfers silently to whoever compromises the
   origin or its CDN.

Sanitizer flags are telemetry, not proof that text is harmless. Automatic
rejection is off by default; pass `--reject-threshold` to enable it.

**Do not enable `--reject-threshold` on this source without re-measuring it.**
A corpus whose subject is instructing agents collides with a scanner tuned to
detect text that instructs agents. On this source `injection_risk` mostly
measures topic; the retrieval frame and token escaping are what actually
defend. Re-measure before choosing a threshold.

## Manual ingest

Inspect extraction quality and sanitizer telemetry with no database access at
all:

The operator script shown here is not included in this public snapshot.


Then ingest for real:

The operator script shown here is not included in this public snapshot.


Use SOPS or another process-scoped secret injector; do not put database
credentials in shell history. Migration 042 must be applied first.

## Change detection

The site publishes no feed, and its sitemap carries no `<lastmod>`, so there is
no timestamp to diff. Change detection uses `content_hash`: the sha256 of the
sanitized title + description + body that was actually chunked.

- Unchanged hash → the post is skipped and only `fetched_at` is updated.
- Changed hash (or `--refresh`) → old chunks, the rebuilt book row and new
  chunks are replaced in one transaction. A failed refresh rolls back and
  leaves the previous version retrievable.

Because the hash comes from the extracted body, **a refresh sweep fetches every
page**. At 1 req/s the sweep takes one request per page. There is no
cheaper probe available upstream.

A sanitizer upgrade changes the hash and therefore rebuilds affected posts.
That is intended: the stored chunks really are stale in that case.

Two consequences worth knowing before you rely on a sweep:

- **A quarantined post stays quarantined until you force it.** A skip reports
  the stored status, so a post marked `rejected` under an earlier
  `--reject-threshold` is not re-evaluated while its content is unchanged. Use
  `--refresh` to re-decide it.
- **A deleted or renamed post is not removed.** Its fetch fails, the sweep
  reports the error, and the existing row keeps serving its old chunks.
  Retiring a post is currently a manual `DELETE FROM library.books WHERE
  book_id = 'claude_blog:<slug>'` (chunks cascade).

## Extraction

The article body is a Webflow rich-text container. Selection degrades in
layers, and each degrade is visible in `extract_method` and in the flags:

| Container | `extract_method` | Flag |
|---|---|---|
| largest `w-richtext` element | `html_richtext` | — |
| `<main>` | `html_main` | `html_no_richtext` |
| whole document | `html_body` | `html_no_main` |

Preferring the rich-text container is a retrieval-quality decision, not
tidiness: `<main>` also contains a newsletter CTA, pricing buttons and a
related-posts rail that are identical across every post. Ingesting those would
seed a near-duplicate chunk into every article and let boilerplate compete
with prose for retrieval slots.

If a site redesign drops the rich-text marker, ingest keeps working and reports
`html_no_richtext` rather than failing. Watch that flag's count in the sweep
summary.

Other flags: `html_no_ldjson` (page metadata block missing or unparseable),
`html_no_published_date` (date absent or in an unrecognized format — stored as
NULL rather than guessed), `html_short_text`, `html_empty`, `html_parse_error`.

## Scope

English posts only: `https://claude.com/blog/<slug>`. The `/ja/blog/` set is
excluded because those are translations of the same articles, and ingesting
both would put two chunk sets for one article into retrieval. `claude.com/docs`
is a separate corpus and is not covered here.

## Pointers

- [arXiv pipeline](ARXIV.md) — the layer this one mirrors
- [Privacy](../PRIVACY.md)
