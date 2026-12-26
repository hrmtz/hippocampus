-- 039_temporal_facts.sql
-- Design: docs/designs/TEMPORAL_FACTS_KNOWLEDGE_UPDATE.md (rev 10)
-- Additive only. Never UPDATEs fact_text/dense/extracted_at/model_used.
BEGIN;

-- ── GATE 0: executable preflight receipt (SYN-R1-001) ────────────────────
-- The receipt is written by the preflight tool against THIS
-- database. The check lives in SQL so a direct `psql -f` cannot bypass it.
DO $$
BEGIN
    IF pg_catalog.to_regclass('public.hippocampus_preflight_receipts') IS NULL THEN
        RAISE EXCEPTION 'temporal-facts preflight receipt table absent — run the preflight tool first';
    END IF;
    -- rev 7: this release ships no producer for this table,
    -- but an operator database may still contain a partial/out-of-tree copy.
    -- Check the COLUMNS exist before reading them, or PL/pgSQL raises an opaque
    -- "record has no field" and the operator learns nothing about what to do next.
    IF (SELECT count(*) FROM information_schema.columns
         WHERE table_schema = 'public'
           AND table_name   = 'hippocampus_preflight_receipts'
           AND column_name IN ('apply_lock_timeout_ms','apply_rewrite_timeout_ms',
                               'apply_gist_timeout_ms','apply_rewrite_seconds_measured',
                               'apply_gist_seconds_measured','apply_retry_budget_seconds',
                               'receipt_schema_version')) <> 7 THEN
        RAISE EXCEPTION
          'hippocampus_preflight_receipts pre-dates the rev-7 apply envelope — '
          're-run the preflight tool, which upgrades it in place (design §4.4)';
    END IF;
END $$;

-- Pin the one receipt used by every apply gate. Transaction scope is
-- load-bearing exactly as it is for pinned_receipt (§4.2.2 stage 0):
-- ON COMMIT DROP ties the pin to THIS transaction. The pin also materialises
-- `marker_fp`, the fixed-width receipt fingerprint the stage markers publish
-- (§4.4.3(ii)).
CREATE TEMP TABLE pinned_apply_receipt ON COMMIT DROP AS
SELECT *,
       left(md5(id::text || chr(31) || artifact_sha), 16) AS marker_fp
  FROM public.hippocampus_preflight_receipts
 WHERE migration = '039_temporal_facts.sql'
   AND db_identity = current_database() || '@' || COALESCE(inet_server_addr()::text,'local')
                     || ':' || COALESCE(inet_server_port()::text,'')
   AND verdict = 'pass'
   AND created_at > now() - interval '24 hours'
 ORDER BY created_at DESC
 LIMIT 1;

DO $$
DECLARE r RECORD;
BEGIN
    SELECT * INTO r FROM pinned_apply_receipt;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no fresh passing temporal-facts preflight receipt for this database (see design §4.4)';
    END IF;
    IF r.artifact_sha IS DISTINCT FROM 'ea81f733f756a28a594b651f65bcef310564624e6ed674451134e83948f606fc' THEN
        RAISE EXCEPTION 'preflight receipt was produced against a different design revision (%)', r.artifact_sha;
    END IF;
    -- rev 7 (SYN-R7-003): the apply envelope must be present and sane HERE, so a
    -- missing limit cannot degrade into "unbounded" once DDL is under way. All
    -- THREE limits are checked: the lock wait, and one statement_timeout PER
    -- heavy stage — a single shared stage timeout would have to be sized to the
    -- longer of the two, which is no bound at all on the shorter one.
    -- ROW-format version first: the columns existing (a TABLE fact, checked
    -- above) does not make THIS receipt rev-7-shaped. A version-1 row predates
    -- the envelope and must not satisfy the gate however complete the table is.
    IF r.receipt_schema_version IS NULL OR r.receipt_schema_version < 2 THEN
        RAISE EXCEPTION
          'preflight receipt % is schema version % — written before the rev-7 apply '
          'envelope existed; re-run the preflight tool (design §4.4)',
          r.id, r.receipt_schema_version;
    END IF;
    IF r.apply_lock_timeout_ms    IS NULL OR r.apply_lock_timeout_ms    <= 0
    OR r.apply_rewrite_timeout_ms IS NULL OR r.apply_rewrite_timeout_ms <= 0
    OR r.apply_gist_timeout_ms    IS NULL OR r.apply_gist_timeout_ms    <= 0 THEN
        RAISE EXCEPTION
          'preflight receipt % lacks a usable apply envelope: lock=% rewrite=% gist=% (design §4.4.3)',
          r.id, r.apply_lock_timeout_ms, r.apply_rewrite_timeout_ms, r.apply_gist_timeout_ms;
    END IF;
END $$;

-- ── GATE 0b: ARM the pinned apply envelope's LOCK bound (rev 7, R7-003) ───
-- Symmetric with the down-file (§4.2.2): the forward apply performs TWO
-- ACCESS EXCLUSIVE-heavy stages (the generated-column table rewrite and the
-- GiST build) and, through rev 6, armed NOTHING before them. A reader arriving
-- just before the rewrite could therefore queue every later reader behind an
-- unbounded lock request — the same outage rev 6 removed from rollback and left
-- in place on the path that actually runs first.
--
-- 039 is `no_tx: false` and this file opens with BEGIN and closes with COMMIT,
-- so every consuming statement lies inside one transaction. Each consumer
-- additionally guards on to_regclass('pg_temp.pinned_apply_receipt') so a
-- statement-by-statement run fails by name rather than silently unarmed.
-- Computing `marker_fp` in the pin, once, is what keeps the
-- recipe from being copied to four marker sites and drifting between them — the
-- same "shared by construction, not by matching copies" argument §4.2.1 makes for
-- the digest functions, achieved without adding a permanent schema object that
-- would then need grants, a drop order, and an entry in every object count.

-- separate TOP-LEVEL statement, so lock_timeout is armed on entry to every
-- statement that follows (the §4.2.2 stage-2a lesson, applied forward).
-- lock_timeout is armed ONCE here because it bounds a WAIT, and the wait we are
-- willing to tolerate is the same for both heavy stages. statement_timeout is
-- deliberately NOT armed here: it bounds WORK, the two stages' work differs by
-- more than an order of magnitude, and one shared value sized to the longer
-- stage would leave the shorter one effectively unbounded. Each heavy stage
-- therefore arms its own, immediately before itself (GATE 1a / GATE 1b).
SELECT set_config('lock_timeout', r.apply_lock_timeout_ms::text, true)
  FROM pinned_apply_receipt r;

-- ...and prove it took effect, in canonical milliseconds (units, not text).
-- pg_settings.setting is documented to be expressed in pg_settings.unit ('ms'
-- here), so it is already canonical; current_setting() renders 2000 back as
-- '2s' and a text comparison would fail on exactly the round values an operator
-- is most likely to configure (§4.2.2 stage 2a′, same trap).
DO $$
DECLARE r RECORD; lt_ms BIGINT;
BEGIN
    IF pg_catalog.to_regclass('pg_temp.pinned_apply_receipt') IS NULL THEN
        RAISE EXCEPTION
          'pinned_apply_receipt is gone — 039 must run as ONE explicit '
          'BEGIN..COMMIT transaction (ON COMMIT DROP, design §4.1 GATE 0b)';
    END IF;
    SELECT * INTO r FROM pinned_apply_receipt;
    SELECT setting::bigint INTO lt_ms FROM pg_settings WHERE name = 'lock_timeout';
    IF lt_ms IS DISTINCT FROM r.apply_lock_timeout_ms THEN
        RAISE EXCEPTION
          'apply lock envelope not armed (lock_timeout=%ms want %ms) — '
          'refusing to run DDL unbounded', lt_ms, r.apply_lock_timeout_ms;
    END IF;
END $$;

-- ── GATE 0c: externally visible stage marker (rev 7, SYN-R7-003) ──────────
-- The migration runs in ONE transaction, so nothing it writes is visible until
-- COMMIT. Progress is therefore published OUT OF BAND, via a backend-local
-- signal the external monitor (§4.4.3) can read from pg_stat_activity without
-- depending on this transaction ever committing. Grammar and its 63-byte budget
-- are in §4.4.3(ii). Deliberately built by inline concatenation over the pin's
-- precomputed `marker_fp` rather than by a helper function: 039 adds NO
-- permanent object for this, so there is nothing extra to grant, drop, or count.
-- No timeout is armed yet at this point, so this marker carries no `t=`/`f=`.
SELECT set_config('application_name', '039:s=gate', false);

-- ── GATE 1: extension dependency (§3.5) ──────────────────────────────────
CREATE EXTENSION IF NOT EXISTS btree_gist;

-- ── dispute relation (§3.8) — created BEFORE the column block, because
--    extracted_facts.dispute_id carries an FK into it (SYN-R5-009) ─────────
CREATE TABLE IF NOT EXISTS personal.fact_disputes (
    dispute_id         BIGSERIAL PRIMARY KEY,
    lineage_id         BIGINT NOT NULL,     -- no FK: lineage_id is not unique
    opened_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    opened_by_decision UUID,                -- the ABSTAIN/R6 decision, if any
    reason             TEXT NOT NULL CHECK (reason IN ('abstain','overlap','middle_insert','boundary_insert','manual')),
    resolved_at        TIMESTAMPTZ,
    resolved_by        TEXT,
    -- rev 6 adds 'member_deleted' (§3.9c): a cascade left <2 members, so the
    -- dispute is closed as bookkeeping, not as a judgement about which holds.
    -- rev 8 adds 'member_deleted'; rev 9 (XF-R9, codex re-review) adds
    -- 'member_deleted_overlap_retained' — WITHOUT it the §4.1 cleanup trigger's
    -- UPDATE would violate this CHECK and abort the whole conversation DELETE.
    resolution         TEXT CHECK (resolution IS NULL OR resolution IN ('retracted_member','closed_interval','withdrawn','member_deleted','member_deleted_overlap_retained')),
    CONSTRAINT chk_disputes_resolution_pairing
        CHECK ((resolved_at IS NULL) = (resolution IS NULL))
);
-- at most one OPEN dispute per lineage (§3.8); a second contradiction joins it
CREATE UNIQUE INDEX IF NOT EXISTS fact_disputes_open_lineage
    ON personal.fact_disputes (lineage_id) WHERE resolved_at IS NULL;

-- ── cascade-repair audit (§3.9d) — append-only, DELIBERATELY NO FOREIGN KEYS.
--    It must survive the deletion of every row and conversation it names, which
--    is exactly why it cannot live in fact_update_decisions (whose conv_id is
--    ON DELETE CASCADE, and whose operation CHECK admits no repair verb).
CREATE TABLE IF NOT EXISTS personal.fact_cascade_repairs (
    repair_id        BIGSERIAL PRIMARY KEY,
    repaired_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    repair_txid      BIGINT      NOT NULL DEFAULT txid_current(),
    action           TEXT        NOT NULL
                     CHECK (action IN ('relink','close_tail','dispute_member_deleted','decision_relink')),
    deleted_conv_id  TEXT        NOT NULL,     -- snapshot, no FK
    deleted_fact_id  BIGINT      NOT NULL,     -- snapshot, no FK
    lineage_id       BIGINT      NOT NULL,
    affected_fact_id BIGINT,                   -- snapshot, no FK
    dispute_id       BIGINT,                   -- snapshot, no FK
    before_image     JSONB       NOT NULL,
    after_image      JSONB       NOT NULL
);
CREATE INDEX IF NOT EXISTS fact_cascade_repairs_conv
    ON personal.fact_cascade_repairs (deleted_conv_id);
CREATE INDEX IF NOT EXISTS fact_cascade_repairs_lineage
    ON personal.fact_cascade_repairs (lineage_id);

-- ── columns ──────────────────────────────────────────────────────────────
ALTER TABLE personal.extracted_facts
    ADD COLUMN IF NOT EXISTS row_kind      TEXT NOT NULL DEFAULT 'fact',
    ADD COLUMN IF NOT EXISTS disposition   TEXT NOT NULL DEFAULT 'live',
    ADD COLUMN IF NOT EXISTS lineage_id    BIGINT,
    -- rev 6 (SYN-R6-002): NO ACTION, never SET NULL. A SET NULL fires an
    -- immediate UPDATE that would leave a retained predecessor 'superseded' with
    -- a NULL pointer, which chk_facts_superseded_pairing rejects on the spot —
    -- and a CHECK constraint cannot be DEFERRABLE in PostgreSQL, so there is no
    -- legal intermediate state to repair from. The §3.9 BEFORE DELETE trigger
    -- relinks predecessors before the row is deleted; the FK is deferred only so
    -- a transiently-doomed target is tolerated mid-cascade.
    ADD COLUMN IF NOT EXISTS superseded_by BIGINT
        REFERENCES personal.extracted_facts(id)
        ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED,
    ADD COLUMN IF NOT EXISTS retracted_at  TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS subject_key   TEXT,
    ADD COLUMN IF NOT EXISTS valid_from    TIMESTAMPTZ,   -- NULL = unknown, never invented
    ADD COLUMN IF NOT EXISTS valid_to      TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS time_basis    TEXT,
    ADD COLUMN IF NOT EXISTS attribution   TEXT,
    ADD COLUMN IF NOT EXISTS confidence    NUMERIC(3,2),
    -- dispute membership (§3.8). Deliberately a plain nullable FK and NOT a
    -- disposition value: an EXCLUDE predicate may reference only the row's own
    -- columns, and disputing must not rewrite disposition/superseded_by.
    ADD COLUMN IF NOT EXISTS dispute_id    BIGINT
        REFERENCES personal.fact_disputes(dispute_id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS decision_id   UUID;

-- total-orderable event anchor without inventing a stored valid_from (§3.2).
-- COALESCE is IMMUTABLE, so it is legal in a generated expression.
-- ⚠ COST: ADD COLUMN ... GENERATED ... STORED REWRITES THE TABLE under ACCESS
-- EXCLUSIVE (same property MEMORY_LINK_GRAPH.md §3.1 documented for
-- source_stem). This is the single most expensive statement in the migration;
-- the preflight (§4.4) measures it and the window (§4.5) must cover it.
-- ── GATE 1a: arm the REWRITE stage bound (rev 7, SYN-R7-003) ─────────────
-- HEAVY STAGE 1 of 2. Its statement_timeout is armed by THIS completed
-- top-level statement, immediately before the ALTER that it bounds — the
-- §4.2.2 stage-2a rule applied per stage. A set_config issued INSIDE the
-- statement it means to bound arms too late to bound it (SYN-R6-003); the
-- same is true of a DO block, which is why no arming below ever happens
-- inside the statement it protects.
SELECT set_config('statement_timeout', r.apply_rewrite_timeout_ms::text, true)
  FROM pinned_apply_receipt r;

DO $$
DECLARE r RECORD; st_ms BIGINT;
BEGIN
    IF pg_catalog.to_regclass('pg_temp.pinned_apply_receipt') IS NULL THEN
        RAISE EXCEPTION 'pinned_apply_receipt is gone (design §4.1 GATE 0b)';
    END IF;
    SELECT * INTO r FROM pinned_apply_receipt;
    SELECT setting::bigint INTO st_ms FROM pg_settings WHERE name = 'statement_timeout';
    IF st_ms IS DISTINCT FROM r.apply_rewrite_timeout_ms THEN
        RAISE EXCEPTION
          'rewrite stage not armed (statement_timeout=%ms want %ms) — refusing to '
          'rewrite the table unbounded', st_ms, r.apply_rewrite_timeout_ms;
    END IF;
END $$;

-- Published to the external monitor (§4.4.3) before the heavy statement starts.
-- The marker carries the ARMED value as well as the stage, because
-- pg_stat_activity exposes no other backend's GUCs: this backend's own
-- pg_settings check above is the authority, and the marker is how that verified
-- value becomes externally visible at all. `f=` is the FIXED-WIDTH (16 hex, 64
-- bit) receipt fingerprint computed once in the pin above, so the marker's
-- length does not depend on the receipt id's magnitude: worst case 47 bytes
-- against application_name's 63 (§4.4.3(ii) shows the arithmetic).
SELECT set_config('application_name',
                  '039:s=rewrite:t=' || r.apply_rewrite_timeout_ms::text
                                     || ':f=' || r.marker_fp, false)
  FROM pinned_apply_receipt r;

-- ...and prove the marker was stored WHOLE. application_name truncates silently
-- at NAMEDATALEN-1, and a truncated marker would drop the trailing `f=` field —
-- defeating receipt binding exactly where it is load-bearing. current_setting
-- is session-local, so this backend can and must check its own. The 47-byte
-- budget makes truncation unreachable; this check is what makes that a verified
-- fact rather than an arithmetic claim, and it costs one comparison.
DO $$
DECLARE r RECORD; want TEXT; got TEXT;
BEGIN
    SELECT * INTO r FROM pinned_apply_receipt;
    want := '039:s=rewrite:t=' || r.apply_rewrite_timeout_ms::text || ':f=' || r.marker_fp;
    got  := current_setting('application_name');
    IF got IS DISTINCT FROM want THEN
        RAISE EXCEPTION
          'stage marker did not round-trip (got %, want %) — the external monitor '
          'could not bind this stage to its receipt; refusing to proceed', got, want;
    END IF;
END $$;
ALTER TABLE personal.extracted_facts
    ADD COLUMN IF NOT EXISTS effective_from TIMESTAMPTZ
        GENERATED ALWAYS AS (COALESCE(valid_from, extracted_at)) STORED;

-- extracted_at is NULLABLE (023 declares only DEFAULT now(), not NOT NULL), so
-- a row with both valid_from and extracted_at NULL would yield a NULL
-- effective_from and therefore an unbounded-below tstzrange that overlaps every
-- sibling in its lineage — silently defeating the EXCLUDE constraint below.
-- NOT VALID so a hypothetical legacy NULL row does not block the apply; gate G3
-- measures the population rather than assuming it is empty.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='chk_facts_effective_from_known'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        ALTER TABLE personal.extracted_facts ADD CONSTRAINT chk_facts_effective_from_known
            CHECK (row_kind <> 'fact' OR effective_from IS NOT NULL) NOT VALID;
    END IF;
END $$;

-- ── backfill (deterministic, invents nothing) ────────────────────────────
-- Not a "heavy stage": these two UPDATEs take ROW EXCLUSIVE, not ACCESS
-- EXCLUSIVE, and they run under the still-armed apply_rewrite_timeout_ms —
-- inherited deliberately, since a backfill that outlasts the table rewrite it
-- follows is already outside the projected window. The stage marker is still
-- published so the monitor can tell backfill from rewrite (§4.4.3(ii)) — and it
-- carries the SAME `t=` as the rewrite marker, because that is the bound still
-- in force. A marker whose `t=` did not track the armed value would be worse
-- than no marker, since the monitor treats it as the externally visible proof
-- of arming.
SELECT set_config('application_name',
                  '039:s=backfill:t=' || r.apply_rewrite_timeout_ms::text
                                      || ':f=' || r.marker_fp, false)
  FROM pinned_apply_receipt r;
UPDATE personal.extracted_facts SET lineage_id = id WHERE lineage_id IS NULL;
UPDATE personal.extracted_facts
   SET row_kind = 'marker', disposition = 'marker'
 WHERE dense IS NULL AND btrim(fact_text) = '' AND row_kind = 'fact';

ALTER TABLE personal.extracted_facts ALTER COLUMN lineage_id SET NOT NULL;

-- ── constraints (036 conrelid-guarded idiom) ─────────────────────────────
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='chk_facts_disposition'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        -- rev 5: 'disputed' removed. Dispute is `dispute_id` + fact_disputes
        -- (§3.8), so it can no longer collide with successor topology.
        ALTER TABLE personal.extracted_facts ADD CONSTRAINT chk_facts_disposition
            CHECK (disposition IN ('live','superseded','retracted','marker'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='chk_facts_row_kind'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        ALTER TABLE personal.extracted_facts ADD CONSTRAINT chk_facts_row_kind
            CHECK (row_kind IN ('fact','marker'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='chk_facts_nonempty'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        ALTER TABLE personal.extracted_facts ADD CONSTRAINT chk_facts_nonempty
            CHECK (row_kind <> 'fact' OR length(btrim(fact_text)) > 0) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='chk_facts_validity_order'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        -- written over the raw expression, NOT the generated column: whether a
        -- CHECK may reference a generated column is a version-sensitive detail
        -- and this form is unambiguously legal. Semantically identical.
        ALTER TABLE personal.extracted_facts ADD CONSTRAINT chk_facts_validity_order
            CHECK (valid_to IS NULL OR valid_to >= COALESCE(valid_from, extracted_at));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='chk_facts_superseded_pairing'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        ALTER TABLE personal.extracted_facts ADD CONSTRAINT chk_facts_superseded_pairing
            CHECK ( (disposition='superseded' AND superseded_by IS NOT NULL AND valid_to IS NOT NULL)
                 OR (disposition<>'superseded' AND superseded_by IS NULL) ) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='chk_facts_retracted_pairing'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        ALTER TABLE personal.extracted_facts ADD CONSTRAINT chk_facts_retracted_pairing
            CHECK ( (disposition='retracted') = (retracted_at IS NOT NULL) ) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='chk_facts_attribution'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        ALTER TABLE personal.extracted_facts ADD CONSTRAINT chk_facts_attribution
            CHECK (attribution IS NULL OR attribution IN ('user','assistant','joint','unknown'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='chk_facts_confidence'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        ALTER TABLE personal.extracted_facts ADD CONSTRAINT chk_facts_confidence
            CHECK (confidence IS NULL OR (confidence BETWEEN 0 AND 1));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='chk_facts_time_basis'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        ALTER TABLE personal.extracted_facts ADD CONSTRAINT chk_facts_time_basis
            CHECK (time_basis IS NULL OR time_basis IN ('absolute','conv_relative','unknown'));
    END IF;
END $$;

-- ── GATE 1b: arm the GIST-BUILD stage bound (rev 7, SYN-R7-003) ──────────
-- HEAVY STAGE 2 of 2. The EXCLUDE constraint is deliberately added by its OWN
-- top-level statement rather than from inside the cheap-constraint DO block
-- above, for the same reason rev 6 moved the rollback's arming out of its
-- verifying DO (SYN-R6-003): a `PERFORM set_config('statement_timeout', …)`
-- inside a DO cannot bound that DO, because statement_timeout is armed when a
-- top-level statement STARTS. Arming here, in a statement that COMPLETES
-- first, is what makes the bound real.
SELECT set_config('statement_timeout', r.apply_gist_timeout_ms::text, true)
  FROM pinned_apply_receipt r;

DO $$
DECLARE r RECORD; st_ms BIGINT;
BEGIN
    IF pg_catalog.to_regclass('pg_temp.pinned_apply_receipt') IS NULL THEN
        RAISE EXCEPTION 'pinned_apply_receipt is gone (design §4.1 GATE 0b)';
    END IF;
    SELECT * INTO r FROM pinned_apply_receipt;
    SELECT setting::bigint INTO st_ms FROM pg_settings WHERE name = 'statement_timeout';
    IF st_ms IS DISTINCT FROM r.apply_gist_timeout_ms THEN
        RAISE EXCEPTION
          'gist_build stage not armed (statement_timeout=%ms want %ms) — refusing to '
          'build the GiST index unbounded', st_ms, r.apply_gist_timeout_ms;
    END IF;
END $$;

-- same marker contract as GATE 1a: stage, the ARMED bound, and the fixed-width
-- receipt fingerprint, published only after this backend verified the arming
-- itself — followed by the same round-trip check against silent truncation.
SELECT set_config('application_name',
                  '039:s=gist_build:t=' || r.apply_gist_timeout_ms::text
                                        || ':f=' || r.marker_fp, false)
  FROM pinned_apply_receipt r;

DO $$
DECLARE r RECORD; want TEXT; got TEXT;
BEGIN
    SELECT * INTO r FROM pinned_apply_receipt;
    want := '039:s=gist_build:t=' || r.apply_gist_timeout_ms::text || ':f=' || r.marker_fp;
    got  := current_setting('application_name');
    IF got IS DISTINCT FROM want THEN
        RAISE EXCEPTION 'stage marker did not round-trip (got %, want %)', got, want;
    END IF;
END $$;

-- the structural teeth (§3.5). Scope MUST equal "what effective_at can return,
-- minus disputed members" — rev 2 scoped it to disposition='live', which stopped
-- matching the predicate once superseded rows became temporally eligible
-- (SYN-R3-008); rev 5 replaces the disputed-relabelling exemption with the
-- row-local `dispute_id IS NULL` (SYN-R5-009). Builds a GiST index under ACCESS
-- EXCLUSIVE; the preflight has already measured the table and asserted the
-- window. This DO is a top-level statement that STARTS after the arming above
-- completed, so apply_gist_timeout_ms bounds it.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='extracted_facts_lineage_no_overlap'
                     AND conrelid='personal.extracted_facts'::regclass) THEN
        ALTER TABLE personal.extracted_facts
            ADD CONSTRAINT extracted_facts_lineage_no_overlap
            EXCLUDE USING gist (lineage_id WITH =, tstzrange(effective_from, valid_to) WITH &&)
            WHERE (row_kind = 'fact'
                   AND disposition IN ('live','superseded')
                   AND dispute_id IS NULL);
    END IF;
END $$;

-- ── §3.9 cascade repair (rev 6, SYN-R6-002) ──────────────────────────────
-- BEFORE DELETE, so every retained predecessor is relinked while OLD still
-- exists. Each UPDATE moves a row from one chk_facts_superseded_pairing-
-- satisfying state directly to another; NO intermediate row ever violates it,
-- which is required because a CHECK constraint cannot be deferred.
CREATE OR REPLACE FUNCTION personal.fact_cascade_relink() RETURNS TRIGGER
LANGUAGE plpgsql AS $fn$
DECLARE
    p RECORD;
    before_image jsonb;
BEGIN
    FOR p IN SELECT id, lineage_id, disposition, superseded_by, valid_to
               FROM personal.extracted_facts
              WHERE superseded_by = OLD.id
    LOOP
        before_image := jsonb_build_object(
            'disposition', p.disposition,
            'superseded_by', p.superseded_by,
            'valid_to', p.valid_to
        );
        IF OLD.superseded_by IS NOT NULL THEN
            -- relink to OLD's own successor. disposition stays 'superseded',
            -- valid_to is NOT rewritten (§3.9b). Target may itself be doomed in
            -- this same cascade — legal only because the self-FK is deferred;
            -- its own BEFORE DELETE will relink p again.
            UPDATE personal.extracted_facts
               SET superseded_by = OLD.superseded_by
             WHERE id = p.id;
            INSERT INTO personal.fact_cascade_repairs
                (action, deleted_conv_id, deleted_fact_id, lineage_id,
                 affected_fact_id, before_image, after_image)
            VALUES ('relink', OLD.conv_id, OLD.id, p.lineage_id, p.id,
                before_image,
                jsonb_build_object('disposition', p.disposition,
                                   'superseded_by', OLD.superseded_by,
                                   'valid_to', p.valid_to));
        ELSE
            -- OLD was the tail, so p becomes the tail. valid_to NOT rewritten,
            -- which deliberately leaves p 'live' with a closed interval (§3.3).
            UPDATE personal.extracted_facts
               SET superseded_by = NULL, disposition = 'live'
             WHERE id = p.id;
            INSERT INTO personal.fact_cascade_repairs
                (action, deleted_conv_id, deleted_fact_id, lineage_id,
                 affected_fact_id, before_image, after_image)
            VALUES ('close_tail', OLD.conv_id, OLD.id, p.lineage_id, p.id,
                before_image,
                jsonb_build_object('disposition', 'live',
                                   'superseded_by', NULL,
                                   'valid_to', p.valid_to));
        END IF;
    END LOOP;
    RETURN OLD;
END $fn$;

CREATE OR REPLACE TRIGGER trg_facts_cascade_relink
    BEFORE DELETE ON personal.extracted_facts
    FOR EACH ROW EXECUTE FUNCTION personal.fact_cascade_relink();

-- Dispute cleanup needs POST-deletion membership counts, so it is AFTER DELETE
-- at statement level, scoped by a transition table to the disputes actually
-- touched (§3.9c). Dispute cardinality is gate G10a, not a table constraint, so
-- nothing here needs deferral.
CREATE OR REPLACE FUNCTION personal.fact_cascade_dispute_cleanup() RETURNS TRIGGER
LANGUAGE plpgsql AS $fn$
DECLARE d RECORD; survivor BIGINT; n INT; would_overlap BOOLEAN; res TEXT;
BEGIN
    -- (c) undersized-dispute cleanup, with the rev-8 EXCLUDE-re-entry guard.
    FOR d IN SELECT DISTINCT dr.dispute_id, dr.conv_id AS del_conv, dr.id AS del_fact
               FROM deleted_rows dr WHERE dr.dispute_id IS NOT NULL
    LOOP
        SELECT count(*), min(id) INTO n, survivor
          FROM personal.extracted_facts WHERE dispute_id = d.dispute_id;
        IF n < 2 AND EXISTS (SELECT 1 FROM personal.fact_disputes
                              WHERE dispute_id = d.dispute_id AND resolved_at IS NULL) THEN
            -- rev 8 (XF-R8-005): clearing dispute_id returns the survivor to the
            -- EXCLUDE scope (§3.5). That is NOT unconditionally safe — while
            -- disputed the survivor was exempt and may legally overlap an
            -- UNDISPUTED row of the same lineage. If clearing would re-introduce
            -- that overlap, keep dispute_id set (the row stays exempt) and record
            -- 'member_deleted_overlap_retained'; the conversation delete then
            -- commits instead of aborting on 23P01.
            would_overlap := FALSE;
            IF survivor IS NOT NULL THEN
                SELECT EXISTS (
                    SELECT 1
                      FROM personal.extracted_facts s
                      JOIN personal.extracted_facts z
                        ON z.lineage_id = s.lineage_id AND z.id <> s.id
                       AND z.dispute_id IS NULL
                       AND tstzrange(z.effective_from, z.valid_to)
                           && tstzrange(s.effective_from, s.valid_to)
                     WHERE s.id = survivor
                ) INTO would_overlap;
            END IF;
            IF would_overlap THEN
                res := 'member_deleted_overlap_retained';   -- keep survivor exempt
            ELSE
                res := 'member_deleted';
                UPDATE personal.extracted_facts SET dispute_id = NULL
                 WHERE dispute_id = d.dispute_id;
            END IF;
            UPDATE personal.fact_disputes
               SET resolved_at = now(), resolved_by = 'cascade', resolution = res
             WHERE dispute_id = d.dispute_id;
            INSERT INTO personal.fact_cascade_repairs
                (action, deleted_conv_id, deleted_fact_id, lineage_id,
                 affected_fact_id, dispute_id, before_image, after_image)
            SELECT 'dispute_member_deleted', d.del_conv, d.del_fact, fd.lineage_id,
                   survivor, d.dispute_id,
                   jsonb_build_object('resolved_at', NULL, 'members', n + 1),
                   jsonb_build_object('resolution', res, 'members', n)
              FROM personal.fact_disputes fd WHERE fd.dispute_id = d.dispute_id;
        END IF;
    END LOOP;

    -- (e) decision-provenance logging (rev 8, XF-R8-004). Every decision whose
    -- target/resulting fact was just cascade-deleted had its FK SET NULL; the
    -- *_snap columns still hold the id, so the before-image is reconstructible.
    -- Log one decision_relink per nulled link; G8 (§7.4) asserts snap-non-NULL +
    -- this row exists for every NULL FK column, and is rerun here via G11(e).
    INSERT INTO personal.fact_cascade_repairs
        (action, deleted_conv_id, deleted_fact_id, lineage_id,
         affected_fact_id, before_image, after_image)
    SELECT 'decision_relink', dr.conv_id, dr.id, COALESCE(dr.lineage_id, -1),
           NULL,
           jsonb_build_object('decision_id', fd.decision_id,
                              'target_fact_id', fd.target_fact_id_snap,
                              'resulting_fact_id', fd.resulting_fact_id_snap),
           jsonb_build_object('target_fact_id', fd.target_fact_id,
                              'resulting_fact_id', fd.resulting_fact_id)
      FROM deleted_rows dr
      JOIN personal.fact_update_decisions fd
        ON (fd.target_fact_id    IS NULL AND fd.target_fact_id_snap    = dr.id)
        OR (fd.resulting_fact_id IS NULL AND fd.resulting_fact_id_snap = dr.id);

    -- rev 10 (BH-3): G11(e) is a raising postcondition over the tuples observed
    -- BEFORE the FK action, not over the same join that populated the audit.
    -- Creating the temp table here too makes a zero-row DELETE well-defined.
    CREATE TEMP TABLE IF NOT EXISTS fact_decision_relink_expected (
        deleted_fact_id BIGINT NOT NULL,
        decision_id UUID NOT NULL,
        link_kind TEXT NOT NULL CHECK (link_kind IN ('target','resulting')),
        PRIMARY KEY (deleted_fact_id, decision_id, link_kind)
    ) ON COMMIT DROP;
    IF EXISTS (
        SELECT 1
          FROM pg_temp.fact_decision_relink_expected e
          JOIN deleted_rows dr ON dr.id = e.deleted_fact_id
          JOIN personal.fact_update_decisions fd
            ON fd.decision_id = e.decision_id
         WHERE CASE e.link_kind
             WHEN 'target' THEN
                 fd.target_fact_id IS NOT NULL
                 OR fd.target_fact_id_snap IS DISTINCT FROM e.deleted_fact_id
                 OR NOT EXISTS (
                     SELECT 1 FROM personal.fact_cascade_repairs r
                      WHERE r.action = 'decision_relink'
                        AND r.deleted_fact_id = e.deleted_fact_id
                        AND r.before_image->>'decision_id' =
                            e.decision_id::text
                        AND (r.before_image->>'target_fact_id')::bigint =
                            e.deleted_fact_id
                 )
             WHEN 'resulting' THEN
                 fd.resulting_fact_id IS NOT NULL
                 OR fd.resulting_fact_id_snap IS DISTINCT FROM e.deleted_fact_id
                 OR NOT EXISTS (
                     SELECT 1 FROM personal.fact_cascade_repairs r
                      WHERE r.action = 'decision_relink'
                        AND r.deleted_fact_id = e.deleted_fact_id
                        AND r.before_image->>'decision_id' =
                            e.decision_id::text
                        AND (r.before_image->>'resulting_fact_id')::bigint =
                            e.deleted_fact_id
                 )
         END
    ) THEN
        RAISE EXCEPTION
          'G11(e): cascade-nulled decision FK lacks correct snapshot/audit row'
          USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    DELETE FROM pg_temp.fact_decision_relink_expected e
     USING deleted_rows dr
     WHERE e.deleted_fact_id = dr.id;

    RETURN NULL;
END $fn$;

CREATE OR REPLACE TRIGGER trg_facts_cascade_dispute_cleanup
    AFTER DELETE ON personal.extracted_facts
    REFERENCING OLD TABLE AS deleted_rows
    FOR EACH STATEMENT EXECUTE FUNCTION personal.fact_cascade_dispute_cleanup();

-- ── processing markers (§3.7) ────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS personal.fact_extraction_state (
    conv_id       TEXT NOT NULL REFERENCES personal.conversations(conv_id) ON DELETE CASCADE,
    model_version TEXT NOT NULL,
    outcome       TEXT NOT NULL CHECK (outcome IN ('facts','no_facts','no_transcript','failed')),
    run_id        UUID NOT NULL,
    fact_count    INT  NOT NULL DEFAULT 0,
    processed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (conv_id, model_version)
);

-- ── staged, append-only decision audit ───────────────────────────────────
CREATE TABLE IF NOT EXISTS personal.fact_update_decisions (
    decision_id       UUID PRIMARY KEY,
    run_id            UUID NOT NULL,
    conv_id           TEXT NOT NULL REFERENCES personal.conversations(conv_id) ON DELETE CASCADE,
    candidate_ordinal INT  NOT NULL,               -- §5.7 idempotency key input
    candidate_text    TEXT NOT NULL,
    evidence_digest   TEXT NOT NULL,               -- sha256 over resolved spans
    conv_content_digest TEXT NOT NULL,             -- sha256 over the sampled transcript
    subject_key       TEXT,
    operation         TEXT NOT NULL CHECK (operation IN ('ADD','UPDATE','RETRACT','NOOP','ABSTAIN')),
    applied_operation TEXT CHECK (applied_operation IN ('ADD','UPDATE','RETRACT','NOOP','ABSTAIN')),
    downgrade_rule    TEXT,                        -- which of R1..R6 fired, if any
    -- rev 8 (XF-R8-004): the FK columns keep referential integrity and SET NULL
    -- when a target fact is cascade-deleted (its conversation is deleted). But the
    -- SET NULL destroys the provenance link SILENTLY — a surviving decision D in
    -- conversation Y whose target was fact B in a DELETED conversation X loses all
    -- record of which fact it acted on. The two *_snap columns below mirror these
    -- at write time and are NEVER nulled (no FK), so the provenance survives the
    -- cascade; §3.9(e) logs the SET NULL before-image to fact_cascade_repairs and
    -- reruns G8 after every conversation deletion.
    target_fact_id    BIGINT REFERENCES personal.extracted_facts(id) ON DELETE SET NULL,
    resulting_fact_id BIGINT REFERENCES personal.extracted_facts(id) ON DELETE SET NULL,
    target_fact_id_snap    BIGINT,   -- rev 8, non-FK provenance snapshot, never nulled
    resulting_fact_id_snap BIGINT,   -- rev 8, non-FK provenance snapshot, never nulled
    -- rev 9 (XF-R9, codex re-review): rev 8 added the snapshot columns but left
    -- their POPULATION to prose ("the applier mirrors them"), so a forgetful
    -- writer would leave them NULL and the cascade would still erase provenance.
    -- These CHECKs make the guarantee STRUCTURAL, not applier-dependent: a
    -- decision may not carry a live FK without its snapshot. The SET NULL on the
    -- FK during cascade is still legal (snap stays non-NULL); only the write path
    -- is constrained. A BEFORE INSERT/UPDATE trigger (below) mirrors FK -> snap so
    -- the applier cannot omit it; the CHECK is the backstop if the trigger is ever
    -- dropped. Executable, not narrative (altitude rule).
    CONSTRAINT chk_dec_target_snap
        CHECK (target_fact_id IS NULL OR target_fact_id_snap = target_fact_id),
    CONSTRAINT chk_dec_resulting_snap
        CHECK (resulting_fact_id IS NULL OR resulting_fact_id_snap = resulting_fact_id),
    confidence        NUMERIC(3,2),
    rationale         TEXT,                        -- model text; never executed, never SQL
    evidence          JSONB NOT NULL DEFAULT '{}'::jsonb,
    classifier_model  TEXT NOT NULL,
    prompt_version    TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending','applying','applied','failed','rejected','needs_review')),
    claimed_by        TEXT,
    claimed_at        TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    applied_at        TIMESTAMPTZ
);

-- rev 10/BH-3: CREATE TABLE IF NOT EXISTS does not reconcile constraints on
-- an already-applied rev-9 database. Never silently overwrite a legacy
-- mismatched snapshot: it may be the only surviving original provenance.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM personal.fact_update_decisions
         WHERE (target_fact_id IS NOT NULL
                AND target_fact_id_snap IS DISTINCT FROM target_fact_id)
            OR (resulting_fact_id IS NOT NULL
                AND resulting_fact_id_snap IS DISTINCT FROM resulting_fact_id)
    ) THEN
        RAISE EXCEPTION
          'rev-9 decision snapshot mismatch requires explicit provenance repair; '
          'refusing to normalize silently';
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

CREATE INDEX IF NOT EXISTS fact_update_decisions_conv    ON personal.fact_update_decisions (conv_id);
CREATE INDEX IF NOT EXISTS fact_update_decisions_claim   ON personal.fact_update_decisions (status, claimed_at)
    WHERE status IN ('pending','applying');
CREATE INDEX IF NOT EXISTS fact_update_decisions_target
    ON personal.fact_update_decisions (target_fact_id)
    WHERE target_fact_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS fact_update_decisions_resulting
    ON personal.fact_update_decisions (resulting_fact_id)
    WHERE resulting_fact_id IS NOT NULL;

-- rev 10 (BH-3): a non-NULL FK is authoritative. Always overwrite its snapshot,
-- so a caller cannot inject false provenance. When ON DELETE SET NULL fires the
-- FK is NULL and this trigger deliberately leaves the correct OLD snapshot alone.
CREATE OR REPLACE FUNCTION personal.fact_decision_snap_mirror() RETURNS TRIGGER
LANGUAGE plpgsql AS $fn$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.target_fact_id_snap := NEW.target_fact_id;
        NEW.resulting_fact_id_snap := NEW.resulting_fact_id;
    ELSE
        NEW.target_fact_id_snap :=
            COALESCE(NEW.target_fact_id, OLD.target_fact_id_snap);
        NEW.resulting_fact_id_snap :=
            COALESCE(NEW.resulting_fact_id, OLD.resulting_fact_id_snap);
    END IF;
    RETURN NEW;
END $fn$;
CREATE OR REPLACE TRIGGER trg_fact_decision_snap_mirror
    BEFORE INSERT OR UPDATE
    ON personal.fact_update_decisions
    FOR EACH ROW EXECUTE FUNCTION personal.fact_decision_snap_mirror();

-- Capture the one piece the AFTER-statement transition table cannot recover:
-- which decision FK was non-NULL before the FK action ran. This executable
-- guard makes a corrupt pre-existing snapshot abort the conversation delete.
CREATE OR REPLACE FUNCTION personal.fact_decision_snap_predelete_guard()
RETURNS TRIGGER LANGUAGE plpgsql AS $fn$
BEGIN
    CREATE TEMP TABLE IF NOT EXISTS fact_decision_relink_expected (
        deleted_fact_id BIGINT NOT NULL,
        decision_id UUID NOT NULL,
        link_kind TEXT NOT NULL CHECK (link_kind IN ('target','resulting')),
        PRIMARY KEY (deleted_fact_id, decision_id, link_kind)
    ) ON COMMIT DROP;
    IF EXISTS (
        SELECT 1 FROM personal.fact_update_decisions d
         WHERE (d.target_fact_id = OLD.id
                AND d.target_fact_id_snap IS DISTINCT FROM OLD.id)
            OR (d.resulting_fact_id = OLD.id
                AND d.resulting_fact_id_snap IS DISTINCT FROM OLD.id)
    ) THEN
        RAISE EXCEPTION
          'decision provenance snapshot mismatch before cascading fact %', OLD.id
          USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    INSERT INTO pg_temp.fact_decision_relink_expected
        (deleted_fact_id, decision_id, link_kind)
    SELECT OLD.id, d.decision_id, 'target'
      FROM personal.fact_update_decisions d
     WHERE d.target_fact_id = OLD.id
    ON CONFLICT DO NOTHING;
    INSERT INTO pg_temp.fact_decision_relink_expected
        (deleted_fact_id, decision_id, link_kind)
    SELECT OLD.id, d.decision_id, 'resulting'
      FROM personal.fact_update_decisions d
     WHERE d.resulting_fact_id = OLD.id
    ON CONFLICT DO NOTHING;
    RETURN OLD;
END $fn$;
CREATE OR REPLACE TRIGGER trg_fact_decision_snap_predelete_guard
    BEFORE DELETE ON personal.extracted_facts
    FOR EACH ROW EXECUTE FUNCTION personal.fact_decision_snap_predelete_guard();

-- ── run progress / heartbeat (§5.10) ─────────────────────────────────────
CREATE TABLE IF NOT EXISTS personal.fact_run_progress (
    run_id            UUID PRIMARY KEY,
    stage             TEXT NOT NULL,               -- select|extract|classify|apply|done
    conversations_total     INT NOT NULL DEFAULT 0,
    conversations_completed INT NOT NULL DEFAULT 0,
    classifier_calls  INT NOT NULL DEFAULT 0,
    tokens_in         BIGINT NOT NULL DEFAULT 0,
    tokens_out        BIGINT NOT NULL DEFAULT 0,
    started_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_progress_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    deadline_at       TIMESTAMPTZ NOT NULL,
    status            TEXT NOT NULL DEFAULT 'running'
                      CHECK (status IN ('running','done','failed','timed_out','budget_exhausted')),
    detail            JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- ── retrieval-shaped btree indexes ───────────────────────────────────────
-- rev 5 (SYN-R5-008): the predicate MUST be implied by §5.4's by_subject query,
-- which filters effective_at(now()) — i.e. row_kind='fact' AND disposition NOT
-- IN ('retracted','marker') plus interval bounds. Rev 2-4 wrote
-- `disposition = 'live'`, which the query does NOT imply once superseded rows
-- became temporally eligible in rev 3, so PostgreSQL could not use this index
-- at all. Interval bounds are deliberately NOT in the index predicate: they are
-- non-IMMUTABLE (now()) and would make the index unusable for mode='as_of'.
-- Eligibility intervals are filtered AFTER the index lookup.
CREATE INDEX IF NOT EXISTS extracted_facts_subject_key ON personal.extracted_facts (subject_key)
    WHERE subject_key IS NOT NULL
      AND row_kind = 'fact'
      AND disposition NOT IN ('retracted','marker');
CREATE INDEX IF NOT EXISTS extracted_facts_lineage     ON personal.extracted_facts (lineage_id);
CREATE INDEX IF NOT EXISTS extracted_facts_dispute     ON personal.extracted_facts (dispute_id)
    WHERE dispute_id IS NOT NULL;
-- BEGIN GENERATED TEMPORAL FACT DIGEST FUNCTIONS
-- digest_algo=chunkfold-md5-v4 verifier=temporal-facts-digest-manifest-v2 manifest_sha256=27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
-- generated from digest_manifest.json sha256=27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
CREATE OR REPLACE FUNCTION personal.fact_digest_facts(
        chunk_rows INT DEFAULT 50000,
        deadline TIMESTAMPTZ DEFAULT NULL)
RETURNS TEXT LANGUAGE plpgsql STABLE AS $fn$
DECLARE
        cur_0 personal.extracted_facts.id%TYPE := NULL;
        last_id personal.extracted_facts.id%TYPE;
        acc TEXT := '';
        part TEXT;
        n INT;
        pages BIGINT := 0;
        rows_seen BIGINT := 0;
        rs CONSTANT TEXT := chr(30);
        gs CONSTANT TEXT := chr(29);
BEGIN
    -- digest_manifest_sha256: 27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
    -- digest_manifest_columns: id,conv_id,fact_text,dense,extracted_at,model_used,row_kind,disposition,lineage_id,superseded_by,retracted_at,subject_key,valid_from,valid_to,time_basis,attribution,confidence,dispute_id,decision_id
    IF chunk_rows IS NULL OR chunk_rows <= 0 THEN
        RAISE EXCEPTION 'chunk_rows must be a positive integer, got %', chunk_rows
          USING ERRCODE = 'invalid_parameter_value';
    END IF;
    LOOP
        IF deadline IS NOT NULL AND clock_timestamp() > deadline THEN
            RAISE EXCEPTION
              'fact_digest_facts exceeded its absolute deadline % after % pages / % rows',
              deadline, pages, rows_seen
              USING ERRCODE = 'query_canceled';
        END IF;
        WITH page AS (
            SELECT p.* FROM personal.extracted_facts p
             WHERE cur_0 IS NULL OR p.id > cur_0
             ORDER BY id
             LIMIT chunk_rows
        )
        SELECT count(*), (array_agg(id ORDER BY id DESC))[1],
               COALESCE(md5(string_agg((CASE WHEN p.id IS NULL THEN 'N' ELSE 'V' || octet_length(p.id::text)::text || ':' || p.id::text END) || (CASE WHEN p.conv_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.conv_id::text)::text || ':' || p.conv_id::text END) || (CASE WHEN p.fact_text IS NULL THEN 'N' ELSE 'V32:' || md5(p.fact_text::text) END) || (CASE WHEN p.dense IS NULL THEN 'N' ELSE 'V32:' || md5(p.dense::text) END) || (CASE WHEN p.extracted_at IS NULL THEN 'N' ELSE 'V' || octet_length(p.extracted_at::text)::text || ':' || p.extracted_at::text END) || (CASE WHEN p.model_used IS NULL THEN 'N' ELSE 'V' || octet_length(p.model_used::text)::text || ':' || p.model_used::text END) || (CASE WHEN p.row_kind IS NULL THEN 'N' ELSE 'V' || octet_length(p.row_kind::text)::text || ':' || p.row_kind::text END) || (CASE WHEN p.disposition IS NULL THEN 'N' ELSE 'V' || octet_length(p.disposition::text)::text || ':' || p.disposition::text END) || (CASE WHEN p.lineage_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.lineage_id::text)::text || ':' || p.lineage_id::text END) || (CASE WHEN p.superseded_by IS NULL THEN 'N' ELSE 'V' || octet_length(p.superseded_by::text)::text || ':' || p.superseded_by::text END) || (CASE WHEN p.retracted_at IS NULL THEN 'N' ELSE 'V' || octet_length(p.retracted_at::text)::text || ':' || p.retracted_at::text END) || (CASE WHEN p.subject_key IS NULL THEN 'N' ELSE 'V' || octet_length(p.subject_key::text)::text || ':' || p.subject_key::text END) || (CASE WHEN p.valid_from IS NULL THEN 'N' ELSE 'V' || octet_length(p.valid_from::text)::text || ':' || p.valid_from::text END) || (CASE WHEN p.valid_to IS NULL THEN 'N' ELSE 'V' || octet_length(p.valid_to::text)::text || ':' || p.valid_to::text END) || (CASE WHEN p.time_basis IS NULL THEN 'N' ELSE 'V' || octet_length(p.time_basis::text)::text || ':' || p.time_basis::text END) || (CASE WHEN p.attribution IS NULL THEN 'N' ELSE 'V' || octet_length(p.attribution::text)::text || ':' || p.attribution::text END) || (CASE WHEN p.confidence IS NULL THEN 'N' ELSE 'V' || octet_length(p.confidence::text)::text || ':' || p.confidence::text END) || (CASE WHEN p.dispute_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.dispute_id::text)::text || ':' || p.dispute_id::text END) || (CASE WHEN p.decision_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.decision_id::text)::text || ':' || p.decision_id::text END), rs ORDER BY id)), '')
          INTO n, last_id, part
          FROM page p;
        EXIT WHEN n = 0;
        acc := md5(acc || gs || part);
        cur_0 := last_id;
        pages := pages + 1;
        rows_seen := rows_seen + n;
    END LOOP;
    RETURN acc;
END $fn$;

-- generated from digest_manifest.json sha256=27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
CREATE OR REPLACE FUNCTION personal.fact_digest_decisions(
        chunk_rows INT DEFAULT 50000,
        deadline TIMESTAMPTZ DEFAULT NULL)
RETURNS TEXT LANGUAGE plpgsql STABLE AS $fn$
DECLARE
        cur_0 personal.fact_update_decisions.decision_id%TYPE := NULL;
        last_decision_id personal.fact_update_decisions.decision_id%TYPE;
        acc TEXT := '';
        part TEXT;
        n INT;
        pages BIGINT := 0;
        rows_seen BIGINT := 0;
        rs CONSTANT TEXT := chr(30);
        gs CONSTANT TEXT := chr(29);
BEGIN
    -- digest_manifest_sha256: 27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
    -- digest_manifest_columns: decision_id,run_id,conv_id,candidate_ordinal,candidate_text,evidence_digest,conv_content_digest,subject_key,operation,applied_operation,downgrade_rule,target_fact_id,resulting_fact_id,target_fact_id_snap,resulting_fact_id_snap,confidence,rationale,evidence,classifier_model,prompt_version,status,claimed_by,claimed_at,created_at,applied_at
    IF chunk_rows IS NULL OR chunk_rows <= 0 THEN
        RAISE EXCEPTION 'chunk_rows must be a positive integer, got %', chunk_rows
          USING ERRCODE = 'invalid_parameter_value';
    END IF;
    LOOP
        IF deadline IS NOT NULL AND clock_timestamp() > deadline THEN
            RAISE EXCEPTION
              'fact_digest_decisions exceeded its absolute deadline % after % pages / % rows',
              deadline, pages, rows_seen
              USING ERRCODE = 'query_canceled';
        END IF;
        WITH page AS (
            SELECT p.* FROM personal.fact_update_decisions p
             WHERE cur_0 IS NULL OR p.decision_id > cur_0
             ORDER BY decision_id
             LIMIT chunk_rows
        )
        SELECT count(*), (array_agg(decision_id ORDER BY decision_id DESC))[1],
               COALESCE(md5(string_agg((CASE WHEN p.decision_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.decision_id::text)::text || ':' || p.decision_id::text END) || (CASE WHEN p.run_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.run_id::text)::text || ':' || p.run_id::text END) || (CASE WHEN p.conv_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.conv_id::text)::text || ':' || p.conv_id::text END) || (CASE WHEN p.candidate_ordinal IS NULL THEN 'N' ELSE 'V' || octet_length(p.candidate_ordinal::text)::text || ':' || p.candidate_ordinal::text END) || (CASE WHEN p.candidate_text IS NULL THEN 'N' ELSE 'V' || octet_length(p.candidate_text::text)::text || ':' || p.candidate_text::text END) || (CASE WHEN p.evidence_digest IS NULL THEN 'N' ELSE 'V' || octet_length(p.evidence_digest::text)::text || ':' || p.evidence_digest::text END) || (CASE WHEN p.conv_content_digest IS NULL THEN 'N' ELSE 'V' || octet_length(p.conv_content_digest::text)::text || ':' || p.conv_content_digest::text END) || (CASE WHEN p.subject_key IS NULL THEN 'N' ELSE 'V' || octet_length(p.subject_key::text)::text || ':' || p.subject_key::text END) || (CASE WHEN p.operation IS NULL THEN 'N' ELSE 'V' || octet_length(p.operation::text)::text || ':' || p.operation::text END) || (CASE WHEN p.applied_operation IS NULL THEN 'N' ELSE 'V' || octet_length(p.applied_operation::text)::text || ':' || p.applied_operation::text END) || (CASE WHEN p.downgrade_rule IS NULL THEN 'N' ELSE 'V' || octet_length(p.downgrade_rule::text)::text || ':' || p.downgrade_rule::text END) || (CASE WHEN p.target_fact_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.target_fact_id::text)::text || ':' || p.target_fact_id::text END) || (CASE WHEN p.resulting_fact_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.resulting_fact_id::text)::text || ':' || p.resulting_fact_id::text END) || (CASE WHEN p.target_fact_id_snap IS NULL THEN 'N' ELSE 'V' || octet_length(p.target_fact_id_snap::text)::text || ':' || p.target_fact_id_snap::text END) || (CASE WHEN p.resulting_fact_id_snap IS NULL THEN 'N' ELSE 'V' || octet_length(p.resulting_fact_id_snap::text)::text || ':' || p.resulting_fact_id_snap::text END) || (CASE WHEN p.confidence IS NULL THEN 'N' ELSE 'V' || octet_length(p.confidence::text)::text || ':' || p.confidence::text END) || (CASE WHEN p.rationale IS NULL THEN 'N' ELSE 'V' || octet_length(p.rationale::text)::text || ':' || p.rationale::text END) || (CASE WHEN p.evidence IS NULL THEN 'N' ELSE 'V32:' || md5(p.evidence::text) END) || (CASE WHEN p.classifier_model IS NULL THEN 'N' ELSE 'V' || octet_length(p.classifier_model::text)::text || ':' || p.classifier_model::text END) || (CASE WHEN p.prompt_version IS NULL THEN 'N' ELSE 'V' || octet_length(p.prompt_version::text)::text || ':' || p.prompt_version::text END) || (CASE WHEN p.status IS NULL THEN 'N' ELSE 'V' || octet_length(p.status::text)::text || ':' || p.status::text END) || (CASE WHEN p.claimed_by IS NULL THEN 'N' ELSE 'V' || octet_length(p.claimed_by::text)::text || ':' || p.claimed_by::text END) || (CASE WHEN p.claimed_at IS NULL THEN 'N' ELSE 'V' || octet_length(p.claimed_at::text)::text || ':' || p.claimed_at::text END) || (CASE WHEN p.created_at IS NULL THEN 'N' ELSE 'V' || octet_length(p.created_at::text)::text || ':' || p.created_at::text END) || (CASE WHEN p.applied_at IS NULL THEN 'N' ELSE 'V' || octet_length(p.applied_at::text)::text || ':' || p.applied_at::text END), rs ORDER BY decision_id)), '')
          INTO n, last_decision_id, part
          FROM page p;
        EXIT WHEN n = 0;
        acc := md5(acc || gs || part);
        cur_0 := last_decision_id;
        pages := pages + 1;
        rows_seen := rows_seen + n;
    END LOOP;
    RETURN acc;
END $fn$;

-- generated from digest_manifest.json sha256=27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
CREATE OR REPLACE FUNCTION personal.fact_digest_extraction_state(
        chunk_rows INT DEFAULT 50000,
        deadline TIMESTAMPTZ DEFAULT NULL)
RETURNS TEXT LANGUAGE plpgsql STABLE AS $fn$
DECLARE
        cur_0 personal.fact_extraction_state.conv_id%TYPE := NULL;
        cur_1 personal.fact_extraction_state.model_version%TYPE := NULL;
        last_conv_id personal.fact_extraction_state.conv_id%TYPE;
        last_model_version personal.fact_extraction_state.model_version%TYPE;
        acc TEXT := '';
        part TEXT;
        n INT;
        pages BIGINT := 0;
        rows_seen BIGINT := 0;
        rs CONSTANT TEXT := chr(30);
        gs CONSTANT TEXT := chr(29);
BEGIN
    -- digest_manifest_sha256: 27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
    -- digest_manifest_columns: conv_id,model_version,outcome,run_id,fact_count,processed_at
    IF chunk_rows IS NULL OR chunk_rows <= 0 THEN
        RAISE EXCEPTION 'chunk_rows must be a positive integer, got %', chunk_rows
          USING ERRCODE = 'invalid_parameter_value';
    END IF;
    LOOP
        IF deadline IS NOT NULL AND clock_timestamp() > deadline THEN
            RAISE EXCEPTION
              'fact_digest_extraction_state exceeded its absolute deadline % after % pages / % rows',
              deadline, pages, rows_seen
              USING ERRCODE = 'query_canceled';
        END IF;
        WITH page AS (
            SELECT p.* FROM personal.fact_extraction_state p
             WHERE cur_0 IS NULL OR ROW(p.conv_id, p.model_version) > ROW(cur_0, cur_1)
             ORDER BY conv_id, model_version
             LIMIT chunk_rows
        )
        SELECT count(*), (array_agg(conv_id ORDER BY conv_id DESC, model_version DESC))[1], (array_agg(model_version ORDER BY conv_id DESC, model_version DESC))[1],
               COALESCE(md5(string_agg((CASE WHEN p.conv_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.conv_id::text)::text || ':' || p.conv_id::text END) || (CASE WHEN p.model_version IS NULL THEN 'N' ELSE 'V' || octet_length(p.model_version::text)::text || ':' || p.model_version::text END) || (CASE WHEN p.outcome IS NULL THEN 'N' ELSE 'V' || octet_length(p.outcome::text)::text || ':' || p.outcome::text END) || (CASE WHEN p.run_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.run_id::text)::text || ':' || p.run_id::text END) || (CASE WHEN p.fact_count IS NULL THEN 'N' ELSE 'V' || octet_length(p.fact_count::text)::text || ':' || p.fact_count::text END) || (CASE WHEN p.processed_at IS NULL THEN 'N' ELSE 'V' || octet_length(p.processed_at::text)::text || ':' || p.processed_at::text END), rs ORDER BY conv_id, model_version)), '')
          INTO n, last_conv_id, last_model_version, part
          FROM page p;
        EXIT WHEN n = 0;
        acc := md5(acc || gs || part);
        cur_0 := last_conv_id;
        cur_1 := last_model_version;
        pages := pages + 1;
        rows_seen := rows_seen + n;
    END LOOP;
    RETURN acc;
END $fn$;

-- generated from digest_manifest.json sha256=27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
CREATE OR REPLACE FUNCTION personal.fact_digest_disputes(
        chunk_rows INT DEFAULT 50000,
        deadline TIMESTAMPTZ DEFAULT NULL)
RETURNS TEXT LANGUAGE plpgsql STABLE AS $fn$
DECLARE
        cur_0 personal.fact_disputes.dispute_id%TYPE := NULL;
        last_dispute_id personal.fact_disputes.dispute_id%TYPE;
        acc TEXT := '';
        part TEXT;
        n INT;
        pages BIGINT := 0;
        rows_seen BIGINT := 0;
        rs CONSTANT TEXT := chr(30);
        gs CONSTANT TEXT := chr(29);
BEGIN
    -- digest_manifest_sha256: 27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
    -- digest_manifest_columns: dispute_id,lineage_id,opened_at,opened_by_decision,reason,resolved_at,resolved_by,resolution
    IF chunk_rows IS NULL OR chunk_rows <= 0 THEN
        RAISE EXCEPTION 'chunk_rows must be a positive integer, got %', chunk_rows
          USING ERRCODE = 'invalid_parameter_value';
    END IF;
    LOOP
        IF deadline IS NOT NULL AND clock_timestamp() > deadline THEN
            RAISE EXCEPTION
              'fact_digest_disputes exceeded its absolute deadline % after % pages / % rows',
              deadline, pages, rows_seen
              USING ERRCODE = 'query_canceled';
        END IF;
        WITH page AS (
            SELECT p.* FROM personal.fact_disputes p
             WHERE cur_0 IS NULL OR p.dispute_id > cur_0
             ORDER BY dispute_id
             LIMIT chunk_rows
        )
        SELECT count(*), (array_agg(dispute_id ORDER BY dispute_id DESC))[1],
               COALESCE(md5(string_agg((CASE WHEN p.dispute_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.dispute_id::text)::text || ':' || p.dispute_id::text END) || (CASE WHEN p.lineage_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.lineage_id::text)::text || ':' || p.lineage_id::text END) || (CASE WHEN p.opened_at IS NULL THEN 'N' ELSE 'V' || octet_length(p.opened_at::text)::text || ':' || p.opened_at::text END) || (CASE WHEN p.opened_by_decision IS NULL THEN 'N' ELSE 'V' || octet_length(p.opened_by_decision::text)::text || ':' || p.opened_by_decision::text END) || (CASE WHEN p.reason IS NULL THEN 'N' ELSE 'V' || octet_length(p.reason::text)::text || ':' || p.reason::text END) || (CASE WHEN p.resolved_at IS NULL THEN 'N' ELSE 'V' || octet_length(p.resolved_at::text)::text || ':' || p.resolved_at::text END) || (CASE WHEN p.resolved_by IS NULL THEN 'N' ELSE 'V' || octet_length(p.resolved_by::text)::text || ':' || p.resolved_by::text END) || (CASE WHEN p.resolution IS NULL THEN 'N' ELSE 'V' || octet_length(p.resolution::text)::text || ':' || p.resolution::text END), rs ORDER BY dispute_id)), '')
          INTO n, last_dispute_id, part
          FROM page p;
        EXIT WHEN n = 0;
        acc := md5(acc || gs || part);
        cur_0 := last_dispute_id;
        pages := pages + 1;
        rows_seen := rows_seen + n;
    END LOOP;
    RETURN acc;
END $fn$;

-- generated from digest_manifest.json sha256=27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
CREATE OR REPLACE FUNCTION personal.fact_digest_cascade_repairs(
        chunk_rows INT DEFAULT 50000,
        deadline TIMESTAMPTZ DEFAULT NULL)
RETURNS TEXT LANGUAGE plpgsql STABLE AS $fn$
DECLARE
        cur_0 personal.fact_cascade_repairs.repair_id%TYPE := NULL;
        last_repair_id personal.fact_cascade_repairs.repair_id%TYPE;
        acc TEXT := '';
        part TEXT;
        n INT;
        pages BIGINT := 0;
        rows_seen BIGINT := 0;
        rs CONSTANT TEXT := chr(30);
        gs CONSTANT TEXT := chr(29);
BEGIN
    -- digest_manifest_sha256: 27635aad7c727e74528fe4ff1b740b899586648bd22ba1ead275c668d9a7ab21
    -- digest_manifest_columns: repair_id,repaired_at,repair_txid,action,deleted_conv_id,deleted_fact_id,lineage_id,affected_fact_id,dispute_id,before_image,after_image
    IF chunk_rows IS NULL OR chunk_rows <= 0 THEN
        RAISE EXCEPTION 'chunk_rows must be a positive integer, got %', chunk_rows
          USING ERRCODE = 'invalid_parameter_value';
    END IF;
    LOOP
        IF deadline IS NOT NULL AND clock_timestamp() > deadline THEN
            RAISE EXCEPTION
              'fact_digest_cascade_repairs exceeded its absolute deadline % after % pages / % rows',
              deadline, pages, rows_seen
              USING ERRCODE = 'query_canceled';
        END IF;
        WITH page AS (
            SELECT p.* FROM personal.fact_cascade_repairs p
             WHERE cur_0 IS NULL OR p.repair_id > cur_0
             ORDER BY repair_id
             LIMIT chunk_rows
        )
        SELECT count(*), (array_agg(repair_id ORDER BY repair_id DESC))[1],
               COALESCE(md5(string_agg((CASE WHEN p.repair_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.repair_id::text)::text || ':' || p.repair_id::text END) || (CASE WHEN p.repaired_at IS NULL THEN 'N' ELSE 'V' || octet_length(p.repaired_at::text)::text || ':' || p.repaired_at::text END) || (CASE WHEN p.repair_txid IS NULL THEN 'N' ELSE 'V' || octet_length(p.repair_txid::text)::text || ':' || p.repair_txid::text END) || (CASE WHEN p.action IS NULL THEN 'N' ELSE 'V' || octet_length(p.action::text)::text || ':' || p.action::text END) || (CASE WHEN p.deleted_conv_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.deleted_conv_id::text)::text || ':' || p.deleted_conv_id::text END) || (CASE WHEN p.deleted_fact_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.deleted_fact_id::text)::text || ':' || p.deleted_fact_id::text END) || (CASE WHEN p.lineage_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.lineage_id::text)::text || ':' || p.lineage_id::text END) || (CASE WHEN p.affected_fact_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.affected_fact_id::text)::text || ':' || p.affected_fact_id::text END) || (CASE WHEN p.dispute_id IS NULL THEN 'N' ELSE 'V' || octet_length(p.dispute_id::text)::text || ':' || p.dispute_id::text END) || (CASE WHEN p.before_image IS NULL THEN 'N' ELSE 'V32:' || md5(p.before_image::text) END) || (CASE WHEN p.after_image IS NULL THEN 'N' ELSE 'V32:' || md5(p.after_image::text) END), rs ORDER BY repair_id)), '')
          INTO n, last_repair_id, part
          FROM page p;
        EXIT WHEN n = 0;
        acc := md5(acc || gs || part);
        cur_0 := last_repair_id;
        pages := pages + 1;
        rows_seen := rows_seen + n;
    END LOOP;
    RETURN acc;
END $fn$;
-- END GENERATED TEMPORAL FACT DIGEST FUNCTIONS

COMMENT ON COLUMN personal.extracted_facts.disposition IS
    'live|superseded|retracted|marker — CLOCK-INDEPENDENT graph label. "true now" is the effective_at(T) predicate, design §3.5. Dispute is dispute_id, NOT a disposition (design §3.8)';
COMMENT ON COLUMN personal.extracted_facts.dispute_id IS
    'open/closed dispute this observation belongs to; independent of successor topology (design §3.8)';
COMMENT ON COLUMN personal.extracted_facts.valid_from IS
    'event time; NULL = unknown and deliberately never invented (design §3.2)';
COMMENT ON COLUMN personal.extracted_facts.valid_to IS
    'end of validity; written once at supersession as the successor effective_from (design §3.4)';
-- rev 7 (SYN-R7-004): the rev-6 sweep updated prose and gates but left this
-- emitted comment saying "id of the root observation", which contradicts the
-- durable-opaque-key invariant that rev 6 established — founder deletion is
-- permitted (§3.9) and G5 no longer requires the key to reference a surviving
-- row. A schema comment is the definition an operator reads at `\d+`, so a stale
-- one is a live source of the exact misunderstanding rev 6 removed elsewhere.
COMMENT ON COLUMN personal.extracted_facts.lineage_id IS
    'opaque stable lineage key. Initially SEEDED from the founding observation id, but NOT a reference: it need not name a surviving fact row (the founder may be deleted by conversation cascade) and is never re-pointed. Legacy rows seed from their own id. Design 3.6 and 3.9';

INSERT INTO personal.feature_flags (flag_name, enabled, disabled_reason)
VALUES ('temporal_facts_retrieval', FALSE,
        'pending shadow validation and the knowledge-update eval gate')
ON CONFLICT (flag_name) DO NOTHING;

COMMIT;
