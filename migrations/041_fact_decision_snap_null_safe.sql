-- 041_fact_decision_snap_null_safe.sql
-- NULL-safe snapshot backstop on personal.fact_update_decisions (gh #203 bh-4;
-- design TEMPORAL_FACTS_KNOWLEDGE_UPDATE.md §4.2, round-2 bug-hunt finding).
--
-- 039 documents chk_dec_target_snap / chk_dec_resulting_snap as "the backstop
-- if the trigger is ever dropped". They are not. Written as
--
--     CHECK (target_fact_id IS NULL OR target_fact_id_snap = target_fact_id)
--
-- a row with target_fact_id = 1 and target_fact_id_snap = NULL makes the first
-- disjunct false and the second NULL, and PostgreSQL accepts a CHECK that
-- evaluates to NULL. So with the mirror trigger disabled the constraint admits
-- exactly the rows it was written to reject. Verified on a scratch database:
-- the INSERT is accepted with only trg_fact_decision_snap_mirror dropped.
--
-- No silent loss followed in that rehearsal — fact_decision_snap_predelete_guard
-- aborts the delete — but the documented backstop does not fire, so the
-- defence-in-depth layer 039 claims is absent.
--
-- This migration is gated on the same temporal_facts preflight as 039 so the
-- two are always selected together: a fresh install applies 039 and then this
-- repair in the same run, and an install that defers 039 defers this too rather
-- than recording a repair for a table that does not exist yet.
--
-- ADDITIVE/TIGHTENING ONLY: no data is written, no column changes. The rewrite
-- refuses rather than normalising if any row already violates the stricter
-- form, matching the "refusing to normalize silently" stance 039 takes on the
-- same table.

BEGIN;

DO $$
BEGIN
    IF pg_catalog.to_regclass('personal.fact_update_decisions') IS NULL THEN
        RAISE EXCEPTION
          '039 is not applied; 041 only repairs a constraint 039 creates'
          USING ERRCODE = 'undefined_table';
    END IF;
END $$;

-- Surface pre-existing violations instead of tightening around them. A row in
-- this state is a real applier bug, and quietly dropping or rewriting it would
-- destroy the evidence.
DO $$
DECLARE
    n BIGINT;
BEGIN
    SELECT count(*) INTO n
      FROM personal.fact_update_decisions
     WHERE (target_fact_id    IS NOT NULL AND target_fact_id_snap    IS NULL)
        OR (resulting_fact_id IS NOT NULL AND resulting_fact_id_snap IS NULL);
    IF n > 0 THEN
        RAISE EXCEPTION
          'refusing to tighten: % row(s) carry a live FK with a NULL snapshot; '
          'investigate the applier before re-running', n
          USING ERRCODE = 'check_violation';
    END IF;
END $$;

ALTER TABLE personal.fact_update_decisions
    DROP CONSTRAINT IF EXISTS chk_dec_target_snap,
    DROP CONSTRAINT IF EXISTS chk_dec_resulting_snap;

ALTER TABLE personal.fact_update_decisions
    ADD CONSTRAINT chk_dec_target_snap
        CHECK (target_fact_id IS NULL
               OR (target_fact_id_snap IS NOT NULL
                   AND target_fact_id_snap = target_fact_id)),
    ADD CONSTRAINT chk_dec_resulting_snap
        CHECK (resulting_fact_id IS NULL
               OR (resulting_fact_id_snap IS NOT NULL
                   AND resulting_fact_id_snap = resulting_fact_id));

COMMENT ON CONSTRAINT chk_dec_target_snap ON personal.fact_update_decisions IS
  'NULL-safe backstop for the FK->snapshot mirror trigger (gh #203 bh-4): a '
  'live target_fact_id requires a non-NULL matching snapshot.';
COMMENT ON CONSTRAINT chk_dec_resulting_snap ON personal.fact_update_decisions IS
  'NULL-safe backstop for the FK->snapshot mirror trigger (gh #203 bh-4): a '
  'live resulting_fact_id requires a non-NULL matching snapshot.';

COMMIT;
