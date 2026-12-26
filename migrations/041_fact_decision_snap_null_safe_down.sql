-- 041_fact_decision_snap_null_safe_down.sql
-- Restore the 039 form of the snapshot backstop constraints (gh #203 bh-4).
--
-- This is a genuine downgrade: the restored predicate is the NULL-permissive
-- one, so with the mirror trigger dropped a live FK with a NULL snapshot is
-- accepted again. It exists so 041 is reversible in the same way 039 and 040
-- are, not because reverting is advisable.
--
-- Loosening a CHECK never fails on existing rows: every row satisfying the
-- stricter predicate satisfies the weaker one.

BEGIN;

DO $$
BEGIN
    IF pg_catalog.to_regclass('personal.fact_update_decisions') IS NULL THEN
        RAISE EXCEPTION '039 is not applied; nothing for 041-down to restore'
          USING ERRCODE = 'undefined_table';
    END IF;
END $$;

ALTER TABLE personal.fact_update_decisions
    DROP CONSTRAINT IF EXISTS chk_dec_target_snap,
    DROP CONSTRAINT IF EXISTS chk_dec_resulting_snap;

ALTER TABLE personal.fact_update_decisions
    ADD CONSTRAINT chk_dec_target_snap
        CHECK (target_fact_id IS NULL OR target_fact_id_snap = target_fact_id),
    ADD CONSTRAINT chk_dec_resulting_snap
        CHECK (resulting_fact_id IS NULL
               OR resulting_fact_id_snap = resulting_fact_id);

COMMIT;
