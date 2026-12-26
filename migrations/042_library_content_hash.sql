-- Migration 042: source-agnostic content revision key on library.books
-- Design: docs/designs/CLAUDE_BLOG_LAYER.md (gh #205)
--
-- Motivation: the claude.com/blog source has no version number and its sitemap
-- carries no <lastmod>, so "has this article changed?" cannot be answered from
-- metadata the way arXiv's `arxiv_version` answers it (migration 036). The only
-- available signal is the extracted body itself.
--
-- `content_hash` is deliberately NOT named `blog_hash`: it is the generic
-- revision key for any source whose upstream exposes no version, and adding a
-- per-source column for each such source would fan out the books table.
--
-- No new tables: blog posts ride the existing book -> chunk structure
-- (post = book with source='claude_blog', section = chunk), the same way
-- arXiv papers do.

BEGIN;

ALTER TABLE library.books
    ADD COLUMN IF NOT EXISTS content_hash TEXT,        -- sha256 hex of extracted body
    ADD COLUMN IF NOT EXISTS fetched_at   TIMESTAMPTZ; -- last successful upstream fetch

-- Reject a malformed hash rather than storing something that silently never
-- matches: a bad value here would make every sweep re-embed every article,
-- which reads as "the site changed" instead of "the writer has a bug".
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname = 'chk_books_content_hash'
                     AND conrelid = 'library.books'::regclass) THEN
        ALTER TABLE library.books
            ADD CONSTRAINT chk_books_content_hash
            CHECK (content_hash IS NULL OR content_hash ~ '^[0-9a-f]{64}$');
    END IF;
END $$;

-- Refresh sweeps look up one row per URL by (source, book_id); book_id is
-- already the PK, so only the source-scoped scan needs help. Partial index:
-- rows from versioned sources carry no hash and are never probed here.
CREATE INDEX IF NOT EXISTS idx_lib_books_content_hash
    ON library.books (source, content_hash) WHERE content_hash IS NOT NULL;

COMMENT ON COLUMN library.books.content_hash IS
    'sha256 hex of the extracted body text; revision key for sources with no '
    'upstream version (claude_blog). NULL for sources that carry their own.';
COMMENT ON COLUMN library.books.fetched_at IS
    'timestamp of the last successful upstream fetch (not the publish date)';

COMMIT;
