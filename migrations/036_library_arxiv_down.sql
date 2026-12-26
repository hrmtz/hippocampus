-- Down migration for 036_library_arxiv.sql
-- Drops the arXiv columns/constraints/index added to library.books + library.chunks.
-- NOTE: this removes arxiv paper metadata columns; arxiv rows themselves
-- (source='arxiv') are NOT deleted here — remove them explicitly first if desired:
--   DELETE FROM library.books WHERE source='arxiv';  (chunks cascade)

BEGIN;

-- SECURITY: before dropping the `status` quarantine field, purge the chunks of
-- any non-active (suspended/rejected) paper. Otherwise, after rollback,
-- search_library (which drops the status predicate once the column is gone)
-- would resurface quarantined content that was deliberately hidden.
DELETE FROM library.chunks ck
    USING library.books b
    WHERE ck.book_id = b.book_id AND b.status <> 'active';

DROP INDEX IF EXISTS library.idx_lib_books_status;

ALTER TABLE library.books DROP CONSTRAINT IF EXISTS chk_books_status;
ALTER TABLE library.books DROP CONSTRAINT IF EXISTS chk_books_injection_risk;

ALTER TABLE library.chunks DROP COLUMN IF EXISTS sanitize_flags;

ALTER TABLE library.books
    DROP COLUMN IF EXISTS arxiv_version,
    DROP COLUMN IF EXISTS status,
    DROP COLUMN IF EXISTS injection_risk,
    DROP COLUMN IF EXISTS sanitize_flags,
    DROP COLUMN IF EXISTS extract_method;

COMMIT;
