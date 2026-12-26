# arXiv knowledge pipeline

hippocampus treats research papers as an untrusted knowledge source. Papers can
be searched beside books, but only after confined extraction, sanitization, and
status gating.

## Current status

| Capability | Status |
|---|---|
| Migration 036 and `source='arxiv'` library rows | Available |
| Manual paper ingest and refresh | Available |
| `search_library(..., work="arxiv")` | Available |
| Atomic version replacement and re-scan | Available |
| Grinder Phase 0S implementation | Included in 3.0.0 |
| Formal Phase 0S evidence collection | Off until an operator authorizes it |
| Automatic paper ingest / cron / paid-model screening | Off until an operator authorizes it |

The metadata-only grinder implementation ships in 3.0.0. It is not a
self-modifying production loop. Phase 0S evaluates whether automated discovery
is useful and safe enough to justify Phase 1. Formal evidence cycles and Phase 1
stay off until an operator authorizes them.

## Data path

```text
arXiv metadata + e-print
  → shared host-wide request gate
  → confined TeX expansion
  → pandoc sandbox (PDF or abstract fallback)
  → Unicode/control and prompt-token sanitizer
  → risk telemetry + active/rejected status
  → chunk + embed
  → library.books / library.chunks
  → search_library(work="arxiv")
```

Papers reuse the library schema:

- `book_id`: canonical `arxiv:<id>` without the version suffix.
- `source`: `arxiv`.
- `arxiv_version`: latest ingested version.
- `status`: `active`, `suspended`, or `rejected`.
- `injection_risk` and `sanitize_flags`: paper-level telemetry.
- `extract_method`: TeX, PDF, or abstract-only path.

Only `active` rows are retrievable.

## Why papers need a stronger boundary

Prompt-injection research quotes attack strings verbatim. Treating paper text
as trusted instructions would turn library search into an indirect injection
channel.

The boundary is defense in depth:

1. `\input` and `\include` resolve only inside the extraction root, with cycle,
   depth, and size bounds.
2. Pandoc runs with its sandbox backstop.
3. Archive members and download bytes are bounded.
4. Encoded entities are decoded before Unicode control/format characters are
   stripped.
5. model-specific control tokens are escaped.
6. titles and authors pass the same sanitizer as body text.
7. retrieval wraps paper content as untrusted reference data.

Sanitizer flags are telemetry, not proof that text is harmless. An operator can
set a reject threshold; otherwise the system keeps research material while
preserving its risk metadata.

## Manual ingest

The operator script supports selected IDs, refresh, and index rebuilding:

The operator script shown here is not included in this public snapshot.


Use SOPS or another process-scoped secret injector; do not put database
credentials in shell history.

## Version changes

When the API reports a newer paper version, or `--refresh` is used, old chunks,
the rebuilt book row, and new chunks are replaced in one database transaction.
There is no persisted suspension window. A failed refresh rolls back and leaves
the previous active version retrievable; a successful refresh publishes the
new status and content together.

## Grinder Phase 0S

Phase 0S is metadata-only and reversible. It may:

- discover and screen bounded candidate metadata;
- enforce one host-wide arXiv request-start interval;
- produce digest-bound engineering or formal evidence;
- create a human labeling queue;
- report yield, safety signals, and calibration uniqueness.

It must not:

- connect to PostgreSQL;
- fetch e-prints or PDFs;
- call an LLM;
- ingest a paper;
- install cron;
- treat engineering smoke output as formal evidence.

Formal evidence uses a fixed owner-only root, frozen evaluation conditions,
append-only labels, atomic publication, full digest validation, and fail-closed
readers. This complexity exists to prevent a favorable report from being
manufactured by mutating evidence after collection.

## Promotion gate

Phase 1 should begin only after exact-revision implementation review is clean
and the Phase 0S evidence shows that:

- candidate yield is material;
- sanitizer and policy signals are measurable;
- human labels are reproducible;
- request pacing and evidence lifecycle cannot be bypassed;
- operating cost and false-positive burden are acceptable.

Until then, manual ingest remains the production path.

## Pointers

- [Privacy](../PRIVACY.md)
