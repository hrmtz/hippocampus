-- Repair the constraint guard bug in the originally applied 036 migration.
--
-- The old guard checked conname globally. A same-named constraint on another
-- table could therefore make 036 skip the library.books constraint. Scope the
-- repair to library.books and add only a genuinely missing constraint.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'chk_books_status'
          AND conrelid = 'library.books'::regclass
    ) THEN
        ALTER TABLE library.books
            ADD CONSTRAINT chk_books_status
            CHECK (status IN ('active','suspended','rejected'));
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'chk_books_injection_risk'
          AND conrelid = 'library.books'::regclass
    ) THEN
        ALTER TABLE library.books
            ADD CONSTRAINT chk_books_injection_risk
            CHECK (injection_risk >= 0.00 AND injection_risk <= 1.00);
    END IF;
END
$$;
