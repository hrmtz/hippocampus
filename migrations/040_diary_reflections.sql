-- 040_diary_reflections.sql
-- Diary reflective memory — subjective-testimony slow layer, Slice 1 storage
-- (gh #115; design docs/designs/DIARY_REFLECTIVE_MEMORY.md, Slice 0 contract
-- from gh #113).
--
-- ADDITIVE ONLY. This file creates storage objects and disabled feature flags.
-- It contains NO triggers, NO functions, NO writer/reader runtime behavior,
-- NO facts/ghost/connector surface, and NO promotion path. Enums are
-- constrained TEXT (design §5.1) so the down migration stays reversible.
-- The file is idempotent (IF NOT EXISTS + ON CONFLICT DO NOTHING) so a reapply
-- never clobbers operator flag state (design §5.6).
-- Transaction-safe (no_tx=false).
BEGIN;

-- ── 1. personal.diary_reflections — subjective testimony rows ─────────────
-- Invariants enforced structurally (design §3, §5.2):
--   I4 writer identity never erased: family/model/runtime/host non-empty
--      (the literal 'unknown' is the honest historical marker); codename is
--      the only nullable identity field.
--   confidence hard ceiling 0.800: testimony never becomes established fact.
--   I7 contradictions coexist: deliberately NO unique constraint on
--      (lineage_id, state); supersession is optional and explicit.
CREATE TABLE IF NOT EXISTS personal.diary_reflections (
    id              UUID PRIMARY KEY,
    entry_date      DATE NOT NULL
        REFERENCES personal.diary(entry_date) ON DELETE RESTRICT,

    writer_family   TEXT NOT NULL
        CONSTRAINT chk_dref_writer_family_nonempty CHECK (btrim(writer_family) <> ''),
    writer_model    TEXT NOT NULL
        CONSTRAINT chk_dref_writer_model_nonempty CHECK (btrim(writer_model) <> ''),
    writer_runtime  TEXT NOT NULL
        CONSTRAINT chk_dref_writer_runtime_nonempty CHECK (btrim(writer_runtime) <> ''),
    writer_host     TEXT NOT NULL
        CONSTRAINT chk_dref_writer_host_nonempty CHECK (btrim(writer_host) <> ''),
    writer_codename TEXT,

    subject_kind    TEXT NOT NULL
        CONSTRAINT chk_dref_subject_kind CHECK (subject_kind IN
            ('user', 'relationship', 'self', 'workflow')),
    epistemic_kind  TEXT NOT NULL
        CONSTRAINT chk_dref_epistemic_kind CHECK (epistemic_kind IN
            ('observation', 'hypothesis', 'affect', 'tension', 'process_claim')),
    statement       TEXT NOT NULL
        CONSTRAINT chk_dref_statement CHECK (
            btrim(statement) <> '' AND length(statement) <= 1200),
    confidence      NUMERIC(4,3) NOT NULL
        CONSTRAINT chk_dref_confidence CHECK (confidence >= 0 AND confidence <= 0.800),

    lineage_id      UUID NOT NULL,
    valid_from      TIMESTAMPTZ NOT NULL,
    valid_to        TIMESTAMPTZ,
    state           TEXT NOT NULL DEFAULT 'active'
        CONSTRAINT chk_dref_state CHECK (state IN
            ('active', 'superseded', 'disputed', 'retracted', 'dormant')),
    superseded_by   UUID
        REFERENCES personal.diary_reflections(id) DEFERRABLE,

    grounding_status TEXT NOT NULL DEFAULT 'unreviewed'
        CONSTRAINT chk_dref_grounding_status CHECK (grounding_status IN
            ('unreviewed', 'supported', 'rejected', 'inconclusive', 'not_applicable')),
    evidence_digest CHAR(64),
    dense           halfvec(1024),
    fts             TSVECTOR GENERATED ALWAYS AS
                    (to_tsvector('simple', coalesce(statement, ''))) STORED,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT chk_dref_validity_order
        CHECK (valid_to IS NULL OR valid_to > valid_from),
    CONSTRAINT chk_dref_superseded_pairing
        CHECK ((state = 'superseded') = (superseded_by IS NOT NULL)),
    CONSTRAINT chk_dref_superseded_not_self
        CHECK (superseded_by IS NULL OR superseded_by <> id),
    CONSTRAINT chk_dref_evidence_digest_format
        CHECK (evidence_digest IS NULL OR evidence_digest ~ '^[0-9a-f]{64}$'),
    -- Confidence/grounding fail closed (design §5.2): unreviewed caps at
    -- 0.350, supported requires a bound evidence digest, rejected caps at
    -- 0.100; affect rows may use not_applicable.
    CONSTRAINT chk_dref_grounding_confidence CHECK (
        (grounding_status = 'unreviewed' AND confidence <= 0.350)
        OR (grounding_status = 'supported' AND evidence_digest IS NOT NULL)
        OR (grounding_status = 'rejected' AND confidence <= 0.100)
        OR grounding_status IN ('inconclusive', 'not_applicable')
    )
);

COMMENT ON TABLE personal.diary_reflections IS
    'Subjective testimony written by prior agent instances (gh #115). '
    'NOT fact or instruction; no direct write path to facts or ghost memory.';

CREATE INDEX IF NOT EXISTS diary_reflections_fts_gin
    ON personal.diary_reflections USING gin (fts);
CREATE INDEX IF NOT EXISTS diary_reflections_entry_date
    ON personal.diary_reflections (entry_date DESC, id);
CREATE INDEX IF NOT EXISTS diary_reflections_lineage
    ON personal.diary_reflections (lineage_id, valid_from DESC);
CREATE INDEX IF NOT EXISTS diary_reflections_state_grounding
    ON personal.diary_reflections (state, grounding_status);
-- No HNSW at diary scale (design §5.2): dense search is a bounded sequential
-- candidate scan, matching the diary layer.

-- ── 2. personal.diary_reflection_evidence — immutable snapshots ───────────
-- Deliberately NO foreign key to conversations/messages (design §5.3):
-- message deletion must not erase writer provenance or silently delete the
-- evidence record. Stored values are validated immutable snapshots taken
-- before a candidate may be emitted.
CREATE TABLE IF NOT EXISTS personal.diary_reflection_evidence (
    reflection_id UUID NOT NULL
        REFERENCES personal.diary_reflections(id) ON DELETE CASCADE,
    conv_id       TEXT NOT NULL,
    message_id    BIGINT NOT NULL,
    message_seq   INT NOT NULL,
    evidence_kind TEXT NOT NULL
        CONSTRAINT chk_drev_kind CHECK (evidence_kind IN
            ('user_utterance', 'user_action', 'user_correction')),
    excerpt_hash  CHAR(64) NOT NULL
        CONSTRAINT chk_drev_excerpt_hash CHECK (excerpt_hash ~ '^[0-9a-f]{64}$'),
    content_hash  CHAR(64) NOT NULL
        CONSTRAINT chk_drev_content_hash CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (reflection_id, message_id),
    CONSTRAINT uq_drev_excerpt UNIQUE (reflection_id, excerpt_hash)
);

COMMENT ON TABLE personal.diary_reflection_evidence IS
    'Immutable evidence snapshots bound to a reflection (gh #115). '
    'content_hash deduplicates copied evidence so repetition cannot amplify '
    'confidence.';

-- ── 3. personal.diary_reflection_access_log — read audit ──────────────────
-- The raw query is never stored, only its SHA-256. applied_top_k records the
-- post-clamp value (design §5.4).
CREATE TABLE IF NOT EXISTS personal.diary_reflection_access_log (
    id            BIGSERIAL PRIMARY KEY,
    tool          TEXT NOT NULL
        CONSTRAINT chk_dral_tool CHECK (tool = 'search_reflections'),
    query_hash    CHAR(64) NOT NULL
        CONSTRAINT chk_dral_query_hash CHECK (query_hash ~ '^[0-9a-f]{64}$'),
    mode          TEXT NOT NULL
        CONSTRAINT chk_dral_mode CHECK (mode IN ('current', 'history')),
    result_ids    UUID[] NOT NULL DEFAULT '{}',
    result_count  INT NOT NULL
        CONSTRAINT chk_dral_result_count CHECK (result_count BETWEEN 0 AND 10),
    applied_top_k INT NOT NULL
        CONSTRAINT chk_dral_applied_top_k CHECK (applied_top_k BETWEEN 1 AND 10),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_dral_result_cardinality
        CHECK (result_count = cardinality(result_ids))
);

COMMENT ON TABLE personal.diary_reflection_access_log IS
    'Audit of explicit search_reflections reads (gh #115). Audit insertion is '
    'in the same transaction as the read; failure fails closed (design §5.4).';

-- ── 4. personal.diary_reflection_import_receipts ──────────────────────────
-- Immutable identity record plus one lifecycle transition (imported ->
-- rolled_back). No FK to reflection rows, so exact imported IDs remain
-- auditable after a receipt-bound rollback (design §5.5). The artifact
-- digest PRIMARY KEY makes a rolled-back artifact non-reimportable.
CREATE TABLE IF NOT EXISTS personal.diary_reflection_import_receipts (
    artifact_digest CHAR(64) PRIMARY KEY
        CONSTRAINT chk_drir_artifact_digest CHECK (artifact_digest ~ '^[0-9a-f]{64}$'),
    normalization_version TEXT NOT NULL,
    entry_date      DATE NOT NULL,
    reflection_ids  UUID[] NOT NULL
        CONSTRAINT chk_drir_ids_cardinality
            CHECK (cardinality(reflection_ids) BETWEEN 1 AND 8),
    reflection_count INT NOT NULL
        CONSTRAINT chk_drir_count CHECK (reflection_count BETWEEN 1 AND 8),
    row_set_digest  CHAR(64) NOT NULL
        CONSTRAINT chk_drir_row_set_digest CHECK (row_set_digest ~ '^[0-9a-f]{64}$'),
    importer_version TEXT NOT NULL,
    state           TEXT NOT NULL
        CONSTRAINT chk_drir_state CHECK (state IN ('imported', 'rolled_back')),
    imported_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    rolled_back_at  TIMESTAMPTZ,
    CONSTRAINT chk_drir_count_cardinality
        CHECK (reflection_count = cardinality(reflection_ids)),
    CONSTRAINT chk_drir_rollback_pairing
        CHECK ((state = 'rolled_back') = (rolled_back_at IS NOT NULL))
);

COMMENT ON TABLE personal.diary_reflection_import_receipts IS
    'Digest-bound human-reviewed import receipts (gh #115). A rolled-back '
    'artifact digest cannot be imported again (design §5.5).';

-- ── 5. Feature flags — all four seeded OFF (design §5.6, invariant I9) ────
-- ON CONFLICT DO NOTHING preserves an operator's prior choice on idempotent
-- reapplication. The exact disabled_reason marker doubles as the conservative
-- down-migration ownership predicate: 040 down deletes a flag row only while
-- it is still false AND still carries this exact seed reason.
INSERT INTO personal.feature_flags (flag_name, enabled, disabled_reason)
VALUES
    ('diary_reflection_store', FALSE,
     'seeded disabled by migration 040; no runtime consumer authorized'),
    ('diary_reflection_compiler', FALSE,
     'seeded disabled by migration 040; no runtime consumer authorized'),
    ('diary_reflection_retrieval', FALSE,
     'seeded disabled by migration 040; no runtime consumer authorized'),
    ('diary_reflection_inject', FALSE,
     'seeded disabled by migration 040; no runtime consumer authorized')
ON CONFLICT (flag_name) DO NOTHING;

-- No GRANTs: the stdio server uses the operator connection; connector and
-- public roles get nothing (design §5.6). Multi-user mode rejects the future
-- tool because these tables have no owner column.

COMMIT;
