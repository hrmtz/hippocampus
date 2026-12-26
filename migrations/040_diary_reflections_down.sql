-- 040_diary_reflections_down.sql
-- Reverses migration 040 (gh #115; design DIARY_REFLECTIVE_MEMORY.md §6).
-- Removes ONLY Slice 1 objects and conservatively owned flag rows.
-- It never touches personal.diary, temporal facts, messages, facts, or ghost
-- tables. Transaction-safe (runs with psql -1 like the up file).
--
-- ⚠ This down migration DESTROYS reflection rows, evidence snapshots, access
-- log entries, and receipts. Never run it against the canonical database as
-- part of the #115 rehearsal; rehearsal happens only on disposable databases.
BEGIN;

-- 1. Flag rows: delete one of the four 040 rows only when ownership is
--    unambiguous — the name is in the 040 set, it is still disabled, and its
--    disabled reason is exactly the 040 seed marker. An operator-enabled flag
--    or an operator-edited reason is preserved rather than guessed at; a
--    disabled orphan is harmless because every runtime consumer is also
--    schema-capability gated (design §6).
DELETE FROM personal.feature_flags
 WHERE flag_name IN ('diary_reflection_store',
                     'diary_reflection_compiler',
                     'diary_reflection_retrieval',
                     'diary_reflection_inject')
   AND enabled = FALSE
   AND disabled_reason = 'seeded disabled by migration 040; no runtime consumer authorized';

-- 2-5. Drop Slice 1 objects in dependency order (dependent tables first).
DROP TABLE IF EXISTS personal.diary_reflection_access_log;
DROP TABLE IF EXISTS personal.diary_reflection_import_receipts;
DROP TABLE IF EXISTS personal.diary_reflection_evidence;
DROP TABLE IF EXISTS personal.diary_reflections;

COMMIT;
