-- 039_temporal_facts_down.sql
-- Downgrade, NOT a lossless inverse. Destroys the belief projection and the
-- decision audit. Facts themselves are preserved (gate G1 proves it).
BEGIN;

-- ── GATE: archive receipt, checked in SQL (SYN-R1-002, SYN-R3-010) ───────
-- Written by `hippocampus facts archive --for-down`, which exports the five
-- protected tables (facts, decisions, extraction_state, disputes,
-- cascade_repairs) and records per-table row counts AND content digests.
--
-- Rev 2 compared only row counts, so a same-cardinality UPDATE after the
-- archive (a supersession flip, a retraction approval, a decision status
-- transition — all count-preserving) passed the gate and the newer projection
-- was destroyed. Rev 3 compares content. Rev 5 makes that comparison
-- bounded-memory and bounded-outage: a DRY pass runs UNLOCKED first, and the
-- locked pass runs under a receipt-derived timeout (§4.2.1, §4.2.2).

-- ── stage 0: pin exactly one receipt (rev 7, SYN-R7-002) ─────────────────
-- See §4.2.2 "Stage 0". Fails closed on zero OR >1 eligible receipts, on any
-- v1/v2/v3 digest_algo, on chunk_rows <= 0, and on any missing envelope
-- setting. After this point NO stage reads fact_archive_receipts again.
DO $$
BEGIN
    IF pg_catalog.to_regclass('personal.fact_archive_receipts') IS NULL THEN
        RAISE EXCEPTION 'no archive receipt table — run `hippocampus facts archive --for-down` first';
    END IF;
    IF (
        SELECT count(*) FROM information_schema.columns
         WHERE table_schema='personal'
           AND table_name='fact_archive_receipts'
           AND column_name IN ('verifier_identity','digest_manifest_sha256')
    ) <> 2 THEN
        RAISE EXCEPTION
          'archive receipt table predates the rev-9 digest verifier identity — re-archive';
    END IF;
END $$;

CREATE TEMP TABLE pinned_receipt ON COMMIT DROP AS
SELECT * FROM personal.fact_archive_receipts
 WHERE purpose = '039_down' AND verified = TRUE
   AND (
     current_setting('hippocampus.rollback_receipt_id', true) IS NULL
     OR id = current_setting('hippocampus.rollback_receipt_id', true)::bigint
   )
   AND created_at > now() - interval '6 hours';

DO $$
DECLARE n INT; r RECORD;
BEGIN
    SELECT count(*) INTO n FROM pinned_receipt;
    IF n = 0 THEN
        RAISE EXCEPTION 'no fresh verified archive receipt for 039_down (design §11.8)';
    ELSIF n > 1 THEN
        RAISE EXCEPTION 'ambiguous rollback: % fresh verified 039_down receipts', n;
    END IF;
    SELECT * INTO r FROM pinned_receipt;
    IF r.digest_algo IS DISTINCT FROM 'chunkfold-md5-v4' THEN
        RAISE EXCEPTION
          'receipt was produced by digest algorithm % — this is NOT a content mismatch; '
          're-archive with the current tooling', r.digest_algo;
    END IF;
    IF r.verifier_identity IS DISTINCT FROM
         'temporal-facts-digest-manifest-v2:chunkfold-md5-v4:27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21'
    OR r.digest_manifest_sha256 IS DISTINCT FROM
         '27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21' THEN
        RAISE EXCEPTION
          'receipt digest verifier identity is absent or stale — re-archive';
    END IF;
    IF r.chunk_rows IS NULL OR r.chunk_rows <= 0 THEN
        RAISE EXCEPTION 'receipt carries non-positive chunk_rows %', r.chunk_rows;
    END IF;
    IF r.lock_timeout_ms IS NULL OR r.lock_timeout_ms <= 0
    OR r.verify_timeout_ms IS NULL OR r.verify_timeout_ms <= 0
    OR r.verify_work_mem IS NULL OR r.verify_temp_file_limit IS NULL THEN
        RAISE EXCEPTION 'receipt % is missing or has non-positive envelope settings', r.id;
    END IF;
END $$;

-- ── stage 1: dry pre-verify, NO locks held (rev 5, SYN-R5-002) ───────────
-- Rejects the overwhelmingly most likely failure — a stale archive — at zero
-- outage, and warms the cache so the locked pass is the cheap one. Reads the
-- PINNED receipt only. rev 7: bounded by its own absolute deadline, since no
-- statement_timeout is armed this early (deliberately — it holds no locks).
DO $$
DECLARE r RECORD; dl TIMESTAMPTZ;
BEGIN
    IF pg_catalog.to_regclass('pg_temp.pinned_receipt') IS NULL THEN
        RAISE EXCEPTION
          'pinned_receipt is gone — the down-file must run as ONE explicit '
          'BEGIN..COMMIT transaction (ON COMMIT DROP, design §4.2.2 stage 0)';
    END IF;
    SELECT * INTO r FROM pinned_receipt;
    dl := clock_timestamp() + make_interval(secs => (r.verify_timeout_ms * 3) / 1000.0);
    IF personal.fact_digest_facts(r.chunk_rows, dl)             IS DISTINCT FROM r.facts_digest
    OR personal.fact_digest_decisions(r.chunk_rows, dl)         IS DISTINCT FROM r.decisions_digest
    OR personal.fact_digest_extraction_state(r.chunk_rows, dl)  IS DISTINCT FROM r.extraction_state_digest
    OR personal.fact_digest_disputes(r.chunk_rows, dl)          IS DISTINCT FROM r.disputes_digest
    OR personal.fact_digest_cascade_repairs(r.chunk_rows, dl)   IS DISTINCT FROM r.cascade_repairs_digest THEN
        RAISE EXCEPTION
          'archive is stale (dry pre-verify) — re-archive before rollback. '
          'No lock was taken and no outage was incurred.';
    END IF;
END $$;

-- ── stage 2a: arm the envelope in a SEPARATE TOP-LEVEL STATEMENT ──────────
-- rev 6 (SYN-R6-003). statement_timeout is armed when a top-level statement
-- STARTS, so setting it inside the verifying DO block below could never bound
-- that block — which is what rev 5 did. This statement completes first, so both
-- the LOCK and the DO are armed on entry. set_config(..., true) is the function
-- form of SET LOCAL, needed because the values come from the receipt row.
--
-- rev 7 (SYN-R7-002): reads pinned_receipt, NOT the base table. Rev 6 re-queried
-- fact_archive_receipts here, and a SELECT over an EMPTY result executes
-- set_config ZERO times WITHOUT error — so a receipt deleted or invalidated
-- between stage 1 and here left LOCK TABLE running with the session's prior
-- (typically unbounded) lock_timeout. pinned_receipt is guaranteed by stage 0 to
-- hold exactly one row, so this cannot silently no-op.
SELECT set_config('lock_timeout',      r.lock_timeout_ms::text,        true),
       set_config('statement_timeout', r.verify_timeout_ms::text,      true),
       set_config('work_mem',          r.verify_work_mem,              true),
       set_config('temp_file_limit',   r.verify_temp_file_limit,       true)
  FROM pinned_receipt r;

-- ── stage 2a′: prove the arming actually took effect, BEFORE locking ──────
-- Defence in depth against the same class of silent no-op: assert the GUCs hold
-- the pinned values rather than trusting that stage 2a ran.
--
-- ⚠ Compare CANONICAL MILLISECONDS, never current_setting() text. PostgreSQL
-- normalizes duration GUCs to human units on read: set_config('lock_timeout',
-- '2000', true) then current_setting('lock_timeout') returns '2s', and 1500
-- returns '1500ms'. A text comparison against `r.lock_timeout_ms::text` would
-- therefore fail spuriously on exactly the round values an operator is most
-- likely to configure. `pg_settings.setting` is documented to be expressed in
-- `pg_settings.unit` — 'ms' for both of these — so it is already the canonical
-- integer and needs no parsing.
DO $$
DECLARE r RECORD; lt_ms BIGINT; st_ms BIGINT;
BEGIN
    SELECT * INTO r FROM pinned_receipt;
    SELECT setting::bigint INTO lt_ms FROM pg_settings WHERE name = 'lock_timeout';
    SELECT setting::bigint INTO st_ms FROM pg_settings WHERE name = 'statement_timeout';
    IF lt_ms IS DISTINCT FROM r.lock_timeout_ms
    OR st_ms IS DISTINCT FROM r.verify_timeout_ms THEN
        RAISE EXCEPTION
          'envelope arming did not take effect (lock_timeout=%ms want %ms, '
          'statement_timeout=%ms want %ms) — refusing to LOCK unbounded',
          lt_ms, r.lock_timeout_ms, st_ms, r.verify_timeout_ms;
    END IF;
END $$;

-- ── stage 2b: lock, now bounded by lock_timeout ──────────────────────────
-- Without lock_timeout this could wait forever behind one long reader while
-- queueing every later reader behind itself — an unbounded outage starting
-- BEFORE the "bounded" verification (rev 6, SYN-R6-003). A lock-wait timeout
-- aborts here, before any DROP.
LOCK TABLE personal.extracted_facts,
           personal.fact_update_decisions,
           personal.fact_extraction_state,
           personal.fact_disputes,
           personal.fact_cascade_repairs,
           personal.fact_run_progress
      IN ACCESS EXCLUSIVE MODE;

-- ── stage 2c: re-verify under the already-armed statement_timeout ────────
DO $$
DECLARE r RECORD; dl TIMESTAMPTZ;
        n_facts BIGINT; n_dec BIGINT; n_state BIGINT; n_disp BIGINT; n_rep BIGINT;
BEGIN
    -- rev 7: the PINNED receipt, so this stage cannot compare against a
    -- different archive than stages 1 and 2a used (SYN-R7-002).
    SELECT * INTO r FROM pinned_receipt;

    -- absolute deadline passed INTO the digest functions, independent of the GUC
    dl := clock_timestamp() + make_interval(secs => r.verify_timeout_ms / 1000.0);

    SELECT count(*) INTO n_facts FROM personal.extracted_facts;
    SELECT count(*) INTO n_dec   FROM personal.fact_update_decisions;
    SELECT count(*) INTO n_state FROM personal.fact_extraction_state;
    SELECT count(*) INTO n_disp  FROM personal.fact_disputes;
    SELECT count(*) INTO n_rep   FROM personal.fact_cascade_repairs;

    IF (r.facts_rows, r.decisions_rows, r.extraction_state_rows, r.disputes_rows, r.cascade_repairs_rows)
         IS DISTINCT FROM (n_facts, n_dec, n_state, n_disp, n_rep) THEN
        RAISE EXCEPTION
          'archive is stale (cardinality): receipt %/%/%/%/% vs live %/%/%/%/% — re-archive before rollback',
          r.facts_rows, r.decisions_rows, r.extraction_state_rows, r.disputes_rows, r.cascade_repairs_rows,
          n_facts, n_dec, n_state, n_disp, n_rep;
    END IF;

    -- Same functions the archive command called (§4.2.1) — identical by
    -- construction, bounded to O(chunk_rows) memory per table, and bounded in
    -- time by BOTH the armed statement_timeout and the absolute deadline.
    IF personal.fact_digest_facts(r.chunk_rows, dl)            IS DISTINCT FROM r.facts_digest
    OR personal.fact_digest_decisions(r.chunk_rows, dl)        IS DISTINCT FROM r.decisions_digest
    OR personal.fact_digest_extraction_state(r.chunk_rows, dl) IS DISTINCT FROM r.extraction_state_digest
    OR personal.fact_digest_disputes(r.chunk_rows, dl)         IS DISTINCT FROM r.disputes_digest
    OR personal.fact_digest_cascade_repairs(r.chunk_rows, dl)  IS DISTINCT FROM r.cascade_repairs_digest THEN
        RAISE EXCEPTION
          'archive is stale (content digest mismatch) — the tables changed after the archive '
          'without changing row counts; re-archive before rollback';
    END IF;
END $$;

-- ── 1. drop constraints FIRST so marker restoration is legal (SYN-R2-002) ─
ALTER TABLE personal.extracted_facts
    DROP CONSTRAINT IF EXISTS extracted_facts_lineage_no_overlap,
    DROP CONSTRAINT IF EXISTS chk_facts_disposition,
    DROP CONSTRAINT IF EXISTS chk_facts_row_kind,
    DROP CONSTRAINT IF EXISTS chk_facts_nonempty,
    DROP CONSTRAINT IF EXISTS chk_facts_validity_order,
    DROP CONSTRAINT IF EXISTS chk_facts_superseded_pairing,
    DROP CONSTRAINT IF EXISTS chk_facts_retracted_pairing,
    DROP CONSTRAINT IF EXISTS chk_facts_attribution,
    DROP CONSTRAINT IF EXISTS chk_facts_confidence,
    DROP CONSTRAINT IF EXISTS chk_facts_time_basis;
ALTER TABLE personal.extracted_facts ALTER COLUMN lineage_id DROP NOT NULL;

-- ── 2. restore the legacy processing marker for conversations whose only
--       marker lives in the new table, so a post-rollback extract-facts run
--       does not re-bill them. Now legal: the constraints are gone.
INSERT INTO personal.extracted_facts (conv_id, fact_text)
SELECT s.conv_id, ''
  FROM personal.fact_extraction_state s
 WHERE NOT EXISTS (SELECT 1 FROM personal.extracted_facts f WHERE f.conv_id = s.conv_id);

-- ── 3. drop the new objects ──────────────────────────────────────────────
-- rev 6: the cascade-repair triggers must go BEFORE the columns they read
-- (superseded_by, dispute_id, lineage_id), or a later DELETE would call a
-- function referencing dropped columns.
DROP TRIGGER IF EXISTS trg_facts_cascade_relink          ON personal.extracted_facts;
DROP TRIGGER IF EXISTS trg_facts_cascade_dispute_cleanup ON personal.extracted_facts;
DROP TRIGGER IF EXISTS trg_fact_decision_snap_predelete_guard ON personal.extracted_facts;
DROP FUNCTION IF EXISTS personal.fact_cascade_relink();
DROP FUNCTION IF EXISTS personal.fact_cascade_dispute_cleanup();
DROP FUNCTION IF EXISTS personal.fact_decision_snap_predelete_guard();
-- rev 8 (XF-R8-002): fact_run_progress is disposable heartbeat telemetry (I0-d),
-- but it is NOT dropped silently — archive --for-down exported it into the archive
-- and recorded run_progress_rows in the receipt, so this DROP is covered by the
-- export exactly like the digested tables, minus the digest gate (telemetry may
-- legitimately change between archive and rollback). It is deliberately excluded
-- from the stage-2c cardinality/digest checks for that reason.
DROP TABLE IF EXISTS personal.fact_run_progress;
DROP TABLE IF EXISTS personal.fact_update_decisions;
DROP FUNCTION IF EXISTS personal.fact_decision_snap_mirror();
DROP TABLE IF EXISTS personal.fact_extraction_state;
DROP INDEX IF EXISTS personal.extracted_facts_subject_key;
DROP INDEX IF EXISTS personal.extracted_facts_lineage;
DROP INDEX IF EXISTS personal.extracted_facts_dispute;
ALTER TABLE personal.extracted_facts
    DROP COLUMN IF EXISTS effective_from,  -- generated; drop before its inputs
    DROP COLUMN IF EXISTS row_kind,       DROP COLUMN IF EXISTS disposition,
    DROP COLUMN IF EXISTS lineage_id,     DROP COLUMN IF EXISTS superseded_by,
    DROP COLUMN IF EXISTS retracted_at,   DROP COLUMN IF EXISTS subject_key,
    DROP COLUMN IF EXISTS valid_from,     DROP COLUMN IF EXISTS valid_to,
    DROP COLUMN IF EXISTS time_basis,     DROP COLUMN IF EXISTS attribution,
    DROP COLUMN IF EXISTS confidence,     DROP COLUMN IF EXISTS dispute_id,
    DROP COLUMN IF EXISTS decision_id;
-- dispute_id is dropped BEFORE fact_disputes so the FK goes with the column.
DROP TABLE IF EXISTS personal.fact_disputes;
-- rev 6: fact_cascade_repairs holds NO foreign keys (§3.9d), so it can be
-- dropped in any order. It IS dropped — rollback removes the belief projection,
-- and a repair log describing a projection that no longer exists would be a
-- dangling artifact. It was archived and digested first, so the history is
-- preserved in the export exactly like the decision audit.
DROP TABLE IF EXISTS personal.fact_cascade_repairs;
-- The digest functions (§4.2.1) are intentionally NOT dropped: they belong to
-- the archive tooling, not to 039, and a second rollback attempt needs them.
-- btree_gist is intentionally NOT dropped: other objects may come to depend on it.
COMMIT;
