-- Down migration for 042_library_content_hash.sql
--
-- Drops the source-agnostic revision key. Unlike 036's `status` column, this
-- one carries no quarantine semantics, so rolling it back cannot resurface
-- hidden content — the cost is purely that change detection loses its memory
-- and the next sweep re-extracts and re-embeds every article it visits.
--
-- Blog rows themselves (source='claude_blog') are NOT deleted here — remove
-- them explicitly first if desired:
--   DELETE FROM library.books WHERE source='claude_blog';  (chunks cascade)

BEGIN;

DROP INDEX IF EXISTS library.idx_lib_books_content_hash;

ALTER TABLE library.books DROP CONSTRAINT IF EXISTS chk_books_content_hash;

ALTER TABLE library.books
    DROP COLUMN IF EXISTS content_hash,
    DROP COLUMN IF EXISTS fetched_at;

COMMIT;
