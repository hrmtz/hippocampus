-- ===========================================================================
-- 043 — explicit judgement signals for the ghost ranking layer (gh #234)
-- ===========================================================================
-- agent.rank_ghost weighs five telemetry terms. Only activation_count has ever
-- had a writer, so the other four have been zero on every row since 009 shipped
-- the schema, and base_score has effectively been 0.2 * activation_count.
--
-- This adds the missing intake for the three explicit ones:
--
--     incident_prevention  (+0.5)   this memory prevented a real incident
--     user_endorsement     (+0.3)   the user affirmed it is worth keeping high
--     user_correction      (-0.4)   the user says it is wrong or misleading
--
-- prediction_error_ewma (-0.2) is deliberately NOT wired here. the ghost-layer design
-- specifies only "relevance feedback で更新" and never defines what counts as
-- error; guessing at it is exactly the inference-from-conversation the design
-- forbids. It stays zero until it is designed.
--
-- Load-bearing constraint (the ghost-layer design): these signals are
-- explicit-only. Nothing may mine them out of conversation text — a short agreement or a stock
-- phrase must never become an endorsement. The function below is the sole
-- writer and it only ever runs from a caller that was told to write, which is
-- also why it takes a note: an unexplainable signal is a mined one.
--
-- Intake is an MCP tool rather than the slash command the design names, because
-- slash commands are Claude Code only and the ghost layer is chassis-crossing by
-- construction (agent.ghost_memories.chassis_id).
-- the explicit-only constraint above is unchanged.

BEGIN;

-- ---------------------------------------------------------------------------
-- (1) ghost_evidence must be able to record a prevention
-- ---------------------------------------------------------------------------
-- 009 allowed ('endorsement', 'correction', 'activation') only. incident
-- prevention had a telemetry column but no evidence kind to justify it.
ALTER TABLE agent.ghost_evidence
    DROP CONSTRAINT IF EXISTS ghost_evidence_signal_kind_check;

ALTER TABLE agent.ghost_evidence
    ADD CONSTRAINT ghost_evidence_signal_kind_check
    CHECK (signal_kind IN
           ('endorsement', 'correction', 'activation', 'prevention'));

-- ---------------------------------------------------------------------------
-- (2) the writer
-- ---------------------------------------------------------------------------
-- Resolution is by (slug, source_project) because memory_slug is not unique —
-- 009 keys on (chassis_id, source_project, memory_slug, embed_model), and the
-- MCP search output shows the caller a slug and a project, not an id. When even
-- that is ambiguous (the same slug dubbed by two chassis, or under two embed
-- models, inside one project) source_project cannot separate the candidates, so
-- the returned rows carry the chassis and the primary key, and p_memory_pk
-- accepts that key on retry. The key is provably unique and is only ever
-- learned from a candidate list the caller was already allowed to see.
--
-- Ambiguity does not write. The function returns every candidate with
-- written = FALSE rather than silently crediting one of them.
--
-- Visibility is scope = 'shared' only, and NOT the scope predicate used by
-- agent.bump_activation. Parity with bump would be wrong here: bump receives
-- opaque ids that visibility-filtered search already returned, whereas this
-- function resolves a caller-supplied slug against the whole table. Accepting
-- 'shared-restricted' without the project + agent.ghost_restricted_allowlist
-- predicate that agent.search_ghost_ranked applies would turn it into an
-- existence-and-write oracle for exactly the memories the allowlist exists to
-- fence off. Restricted memories are therefore not ratable through this path;
-- widening it later requires carrying the allowlist predicate, not relaxing
-- this filter.
--
-- No temp relation is used anywhere below, and every table reference is
-- schema-qualified. pg_temp is searched before the pinned search_path when
-- resolving relations, so an unqualified name here would let a caller
-- pre-create the object — and any trigger on it would then run as the function
-- owner. Keep it that way: candidate sets travel as arrays.
CREATE OR REPLACE FUNCTION agent.record_ghost_signal(
    p_slug           TEXT,
    p_kind           TEXT,
    p_note           TEXT,
    p_source_project TEXT DEFAULT NULL,
    p_conv_id        TEXT DEFAULT NULL,
    p_memory_pk      BIGINT DEFAULT NULL
)
RETURNS TABLE (
    memory_pk      BIGINT,
    source_project TEXT,
    chassis_id     TEXT,
    written        BOOLEAN,
    new_count      INT
)
LANGUAGE plpgsql
SECURITY DEFINER
-- pg_catalog FIRST (= CVE-2018-1058 mitigation); agent for the ghost_* tables.
SET search_path = pg_catalog, agent, public
AS $$
-- The RETURNS TABLE names (memory_pk, source_project, chassis_id) are also
-- column names in ghost_telemetry and ghost_memories, which makes every
-- unqualified use of them below ambiguous. Resolve to the column: the OUT
-- values are only ever produced by the RETURN QUERY statements, which qualify
-- everything, while the locals carry v_/p_ prefixes that can never collide.
#variable_conflict use_column
DECLARE
    v_ids      BIGINT[];
    v_matches  INT;
    v_target   BIGINT;
    v_project  TEXT;
    v_chassis  TEXT;
    v_new      INT;
BEGIN
    -- NULL NOT IN (...) is NULL, not TRUE, so a bare NOT IN would let a NULL
    -- kind through to the CASE arms below and land on user_correction.
    IF p_kind IS NULL
       OR p_kind NOT IN ('endorsement', 'correction', 'prevention') THEN
        RAISE EXCEPTION 'unknown signal kind: %', coalesce(p_kind, '<null>')
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    -- A signal nobody can explain later is indistinguishable from a mined one.
    IF p_note IS NULL OR btrim(p_note) = '' THEN
        RAISE EXCEPTION 'a % signal requires a note', p_kind
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    IF p_memory_pk IS NULL AND (p_slug IS NULL OR btrim(p_slug) = '') THEN
        RAISE EXCEPTION 'either a slug or a memory key is required'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    SELECT array_agg(m.id ORDER BY m.source_project, m.id)
      INTO v_ids
      FROM agent.ghost_memories m
     WHERE m.deleted_at IS NULL
       AND m.scope = 'shared'
       AND (
             (p_memory_pk IS NOT NULL AND m.id = p_memory_pk)
             OR (
                  p_memory_pk IS NULL
                  AND m.memory_slug = p_slug
                  AND (p_source_project IS NULL
                       OR m.source_project = p_source_project)
                )
           );

    v_matches := coalesce(array_length(v_ids, 1), 0);

    IF v_matches = 0 THEN
        RETURN;  -- no rows: caller reports "no such memory"
    END IF;

    IF v_matches > 1 THEN
        RETURN QUERY
            SELECT m.id, m.source_project, m.chassis_id::TEXT, FALSE, NULL::INT
              FROM agent.ghost_memories m
             WHERE m.id = ANY(v_ids)
             ORDER BY m.source_project, m.id;
        RETURN;
    END IF;

    v_target := v_ids[1];
    SELECT m.source_project, m.chassis_id::TEXT
      INTO v_project, v_chassis
      FROM agent.ghost_memories m
     WHERE m.id = v_target;

    INSERT INTO agent.ghost_telemetry AS t (
        memory_pk, incident_prevention, user_endorsement, user_correction,
        updated_at
    )
    VALUES (
        v_target,
        CASE WHEN p_kind = 'prevention'  THEN 1 ELSE 0 END,
        CASE WHEN p_kind = 'endorsement' THEN 1 ELSE 0 END,
        CASE WHEN p_kind = 'correction'  THEN 1 ELSE 0 END,
        NOW()
    )
    ON CONFLICT (memory_pk) DO UPDATE
    SET incident_prevention = t.incident_prevention
                              + CASE WHEN p_kind = 'prevention'  THEN 1 ELSE 0 END,
        user_endorsement    = t.user_endorsement
                              + CASE WHEN p_kind = 'endorsement' THEN 1 ELSE 0 END,
        user_correction     = t.user_correction
                              + CASE WHEN p_kind = 'correction'  THEN 1 ELSE 0 END,
        updated_at          = NOW()
    RETURNING CASE p_kind
                  WHEN 'prevention'  THEN t.incident_prevention
                  WHEN 'endorsement' THEN t.user_endorsement
                  ELSE                    t.user_correction
              END
    INTO v_new;

    -- last_activated_at is intentionally untouched. Judging a memory is not the
    -- same event as retrieving it, and folding the two would let an endorsement
    -- reset the recency decay of a memory nobody has actually surfaced.

    INSERT INTO agent.ghost_evidence
        (memory_pk, conv_id, signal_kind, signal_source, note)
    VALUES
        (v_target, p_conv_id, p_kind, 'explicit_command', btrim(p_note));

    RETURN QUERY SELECT v_target, v_project, v_chassis, TRUE, v_new;
END;
$$;

COMMENT ON FUNCTION
    agent.record_ghost_signal(TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT) IS
    'Record an explicit judgement signal (endorsement | correction | prevention) against one ghost memory: increments the matching agent.ghost_telemetry column and appends an agent.ghost_evidence row with signal_source=explicit_command. Requires a note. Resolves by memory_slug, narrowed by source_project, or directly by p_memory_pk; returns every candidate with written=FALSE instead of writing when resolution is ambiguous, and no rows when nothing visible matches. Visibility is scope=shared only and deliberately NOT the bump_activation predicate: this resolves a caller-supplied slug against the whole table, so admitting shared-restricted without the search-side project/allowlist check would make it an existence-and-write oracle. Uses no temp relation and only schema-qualified names, so a caller cannot interpose an object that would run as the function owner. Does NOT touch last_activated_at or activation_count. SECURITY DEFINER with pinned search_path so agent_read_mcp can call it.';

-- ---------------------------------------------------------------------------
-- (3) grant
-- ---------------------------------------------------------------------------
-- Same shape as 020: the MCP role gets EXECUTE only. It still holds no direct
-- write privilege on ghost_telemetry or ghost_evidence, so this function is the
-- entire write surface and the audit row cannot be written without the
-- telemetry row, or vice versa.
GRANT EXECUTE ON FUNCTION
    agent.record_ghost_signal(TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO agent_read_mcp;

COMMIT;
