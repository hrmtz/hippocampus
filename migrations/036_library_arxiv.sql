-- Migration 036: arXiv paper source layer on library.books + library.chunks
-- Design: docs/designs/ARXIV_LAYER.md
--
-- No new tables: arXiv papers ride the existing book→chunk structure
-- (paper = book with source='arxiv', section = chunk). Adds nullable/defaulted
-- columns so existing aozora rows are unaffected (filled by DEFAULT on ADD).

BEGIN;

ALTER TABLE library.books
    ADD COLUMN IF NOT EXISTS arxiv_version  INT,                          -- NULL for aozora
    ADD COLUMN IF NOT EXISTS status         TEXT NOT NULL DEFAULT 'active',
    ADD COLUMN IF NOT EXISTS injection_risk NUMERIC(3,2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS sanitize_flags TEXT[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS extract_method TEXT;                          -- tex_pandoc|pdf_*|abstract_only

-- constraints (guarded so re-run is idempotent). Scope the guard to
-- library.books via conrelid: a same-named constraint on ANOTHER table must not
-- make us silently skip creating it here (which would admit invalid status/risk).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname = 'chk_books_status'
                     AND conrelid = 'library.books'::regclass) THEN
        ALTER TABLE library.books
            ADD CONSTRAINT chk_books_status
            CHECK (status IN ('active','suspended','rejected'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname = 'chk_books_injection_risk'
                     AND conrelid = 'library.books'::regclass) THEN
        ALTER TABLE library.books
            ADD CONSTRAINT chk_books_injection_risk
            CHECK (injection_risk >= 0.00 AND injection_risk <= 1.00);
    END IF;
END $$;

ALTER TABLE library.chunks
    ADD COLUMN IF NOT EXISTS sanitize_flags TEXT[] NOT NULL DEFAULT '{}';  -- per-chunk detected patterns

-- non-active papers are excluded from retrieval; partial index keeps the
-- hot path (status='active') off the index entirely.
CREATE INDEX IF NOT EXISTS idx_lib_books_status
    ON library.books (status) WHERE status <> 'active';

COMMENT ON COLUMN library.books.arxiv_version IS
    'arXiv version integer (NULL for non-arxiv sources); version-bump attack tracking';
COMMENT ON COLUMN library.books.status IS
    'active|suspended|rejected — suspended/rejected excluded from search_library retrieval';
COMMENT ON COLUMN library.books.injection_risk IS
    'L2 aggregate injection risk 0.00-1.00 (two-stage family scoring); >=0.95 -> rejected';
COMMENT ON COLUMN library.books.sanitize_flags IS
    'union of L2 pattern flags detected across the paper full text';
COMMENT ON COLUMN library.chunks.sanitize_flags IS
    'L2 pattern flags detected in this specific chunk';

COMMIT;
