-- Migration 049: ghost memory states (gh #330).
--
-- Additive. Live rows stay awake: dormant_at defaults to NULL, absent_runs
-- to 0. Withdrawn rows use the existing deleted_at; readers that already
-- hide deleted_at IS NOT NULL keep that meaning. withdrawn_reason names the
-- gate (scope_private, shared_restricted, not_allowlisted, file_missing).
--
-- agent_dub already updates ghost_memories. It could not read
-- agent.ghost_read_log (migration 009 revokes INSERT/UPDATE/DELETE and never
-- grants SELECT). The nightly sleep rule reads that log, so the dub role
-- gains SELECT only. agent_read_mcp gains no new write.
--
-- search_ghost_ranked grows a seventh argument, default FALSE, and a
-- dormant_at result column. Calls with five or six arguments keep working.
-- current_project and source_project are compared by agent.same_ghost_project,
-- created in this file. It calls the existing personal.canonical_project_slug.
-- Stored rows are not rewritten. An exact text match still matches. Two names
-- that both canonicalise to __unresolved__ do not match. An SSH remote with no
-- slash, an HTTPS remote, and a checkout with no remote then name one
-- repository. A CLAUDE.md title is not a remote and is not rewritten.
-- There is no later migration for this helper: a database that has the
-- 7-argument search also has the helper.
--
-- ALTER TYPE ADD VALUE cannot run inside the runner's single transaction
-- (no_tx). It is committed on its own before the rest of this file.
--
-- Rollback: psql -v ON_ERROR_STOP=1 -f migrations/049_ghost_memory_states_down.sql
-- The enum value file_missing stays: PostgreSQL cannot drop one label.

ALTER TYPE agent.dub_action ADD VALUE IF NOT EXISTS 'file_missing';

BEGIN;

ALTER TABLE agent.ghost_memories
    ADD COLUMN IF NOT EXISTS dormant_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS absent_runs SMALLINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS withdrawn_reason TEXT;

GRANT SELECT ON agent.ghost_read_log TO agent_dub;

DROP FUNCTION IF EXISTS agent.search_ghost_ranked(TEXT, vector, TEXT, BOOLEAN, INT, BOOLEAN);
DROP FUNCTION IF EXISTS agent.search_ghost_ranked(TEXT, vector, TEXT, BOOLEAN, INT, BOOLEAN, BOOLEAN);

CREATE FUNCTION agent.same_ghost_project(p_a TEXT, p_b TEXT)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
SET search_path = pg_catalog, personal
AS $$
    SELECT p_a IS NOT DISTINCT FROM p_b
        OR (
            personal.canonical_project_slug(p_a, p_a)
                = personal.canonical_project_slug(p_b, p_b)
            AND personal.canonical_project_slug(p_a, p_a) <> '__unresolved__'
        );
$$;

REVOKE ALL ON FUNCTION agent.same_ghost_project(TEXT, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.same_ghost_project(TEXT, TEXT) TO agent_dub;

CREATE FUNCTION agent.search_ghost_ranked(
    p_query_text         TEXT,
    p_query_vec          vector(1024),
    p_current_project    TEXT,
    p_include_restricted BOOLEAN,
    p_n_results          INT,
    p_include_security   BOOLEAN DEFAULT TRUE,
    p_exclude_foreign_dormant BOOLEAN DEFAULT FALSE
)
RETURNS TABLE (
    id                   BIGINT,
    chassis_id           agent.chassis_id,
    source_project       TEXT,
    memory_slug          TEXT,
    memory_type          TEXT,
    title                TEXT,
    body                 TEXT,
    scope                agent.memory_scope,
    activation_count     INT,
    last_activated_at    TIMESTAMPTZ,
    first_dubbed_at      TIMESTAMPTZ,
    last_dubbed_at       TIMESTAMPTZ,
    base_score           DOUBLE PRECISION,
    recency_factor       DOUBLE PRECISION,
    semantic_sim         DOUBLE PRECISION,
    rank_score           DOUBLE PRECISION,
    dormant_at           TIMESTAMPTZ
)
LANGUAGE sql
SECURITY DEFINER
STABLE
-- pg_catalog FIRST (= CVE-2018-1058 mitigation); agent for ghost_* tables;
-- public for pgvector operators (<=>).
SET search_path = pg_catalog, agent, public
AS $$
    WITH candidates AS (
        SELECT
            m.id,
            m.chassis_id,
            m.source_project,
            m.memory_slug,
            m.memory_type,
            m.title,
            m.body,
            m.scope,
            m.dense,
            m.fts,
            m.first_dubbed_at,
            m.last_dubbed_at,
            m.dormant_at,
            COALESCE(t.activation_count, 0)         AS activation_count,
            COALESCE(t.incident_prevention, 0)      AS incident_prevention,
            COALESCE(t.user_endorsement, 0)         AS user_endorsement,
            COALESCE(t.user_correction, 0)          AS user_correction,
            COALESCE(t.prediction_error_ewma, 0.0)  AS prediction_error_ewma,
            t.last_activated_at
        FROM agent.ghost_memories m
        LEFT JOIN agent.ghost_telemetry t ON t.memory_pk = m.id
        WHERE m.deleted_at IS NULL
          -- Session start passes TRUE so a dormant row of another project
          -- never takes a slot. The default FALSE keeps search_ghost_memory
          -- on the 5-arg call, which still returns dormant rows.
          AND (
              NOT p_exclude_foreign_dormant
              OR m.dormant_at IS NULL
              OR agent.same_ghost_project(m.source_project, p_current_project)
          )
          -- Session start passes FALSE so a security_topic row never takes a
          -- slot. The default TRUE keeps search_ghost_memory on the 5-arg call.
          AND (p_include_security OR NOT m.security_topic)
          AND (
              m.scope = 'shared'
              OR (
                  p_include_restricted
                  AND m.scope = 'shared-restricted'
                  AND m.id IN (
                      SELECT memory_pk
                      FROM agent.ghost_restricted_allowlist
                      WHERE allowed_project = p_current_project
                  )
              )
          )
          -- NOTE: no FTS pre-filter here (= gh #34). FTS is one RRF leg below,
          -- not a gate, so semantic-only matches survive.
    ),
    enriched AS (
        SELECT
            c.*,
            (c.activation_count    * 0.2
             + c.incident_prevention * 0.5
             + c.user_endorsement    * 0.3
             - c.user_correction     * 0.4
             - c.prediction_error_ewma * 0.2
             + CASE WHEN c.scope IN ('shared', 'shared-restricted') THEN 0.1 ELSE 0.0 END
            ) AS base_score,
            exp(
                -EXTRACT(EPOCH FROM (NOW() - COALESCE(c.last_activated_at, c.first_dubbed_at)))
                / (30.0 * 86400)
            ) AS recency_factor,
            -- GREATEST(.., 0) clamps negative/NaN semantic_sim (zero-vec dense →
            -- NaN cosine). Surfaced for caller display; NOT the rank driver.
            CASE
                WHEN p_query_vec IS NOT NULL AND c.dense IS NOT NULL
                THEN GREATEST(1.0 - (c.dense <=> p_query_vec), 0.0)
                ELSE 0.0
            END AS semantic_sim
        FROM candidates c
    ),
    -- Relevance leg 1: dense cosine rank (only when a query vector is supplied).
    dense_ranked AS (
        SELECT id, ROW_NUMBER() OVER (ORDER BY dense <=> p_query_vec) AS rnk
        FROM enriched
        WHERE p_query_vec IS NOT NULL AND dense IS NOT NULL
        LIMIT 100
    ),
    -- Relevance leg 2: FTS ts_rank (only when query text matches any token).
    fts_ranked AS (
        SELECT id,
               ROW_NUMBER() OVER (
                   ORDER BY ts_rank(fts, websearch_to_tsquery('simple', p_query_text)) DESC
               ) AS rnk
        FROM enriched
        WHERE p_query_text IS NOT NULL
          AND p_query_text <> ''
          AND fts @@ websearch_to_tsquery('simple', p_query_text)
        LIMIT 100
    )
    SELECT
        e.id,
        e.chassis_id,
        e.source_project,
        e.memory_slug,
        e.memory_type,
        e.title,
        e.body,
        e.scope,
        e.activation_count,
        e.last_activated_at,
        e.first_dubbed_at,
        e.last_dubbed_at,
        e.base_score,
        e.recency_factor,
        e.semantic_sim,
        -- RRF over the two relevance legs (query mode) PLUS an importance term
        -- that is active ONLY in list mode (= no query) so the empty-query
        -- overview still ranks by base_score * recency. In query mode importance
        -- is a tiebreaker (ORDER BY), keeping relevance the lead signal.
        (
            COALESCE(1.0 / (60 + dr.rnk), 0.0)
            + COALESCE(1.0 / (60 + fr.rnk), 0.0)
            + CASE
                  WHEN p_query_vec IS NULL
                       AND (p_query_text IS NULL OR p_query_text = '')
                  THEN e.base_score * e.recency_factor
                  ELSE 0.0
              END
        ) AS rank_score,
        e.dormant_at
    FROM enriched e
    LEFT JOIN dense_ranked dr ON dr.id = e.id
    LEFT JOIN fts_ranked  fr ON fr.id = e.id
    WHERE
        -- list mode: every in-scope memory is a candidate (importance overview)
        (p_query_vec IS NULL AND (p_query_text IS NULL OR p_query_text = ''))
        -- query mode: only memories matching at least one relevance leg
        OR dr.id IS NOT NULL
        OR fr.id IS NOT NULL
    ORDER BY rank_score DESC,
             e.base_score * e.recency_factor DESC,
             e.last_dubbed_at DESC
    LIMIT GREATEST(1, LEAST(p_n_results, 50));
$$;

COMMENT ON FUNCTION agent.search_ghost_ranked(TEXT, vector, TEXT, BOOLEAN, INT, BOOLEAN, BOOLEAN) IS
    'Hybrid ghost ranking via RRF (gh #34), plus p_include_security (gh #334) and p_exclude_foreign_dormant (gh #330). The current-project exception uses agent.same_ghost_project. SECURITY DEFINER, search_path pinned.';

GRANT EXECUTE ON FUNCTION agent.search_ghost_ranked(TEXT, vector, TEXT, BOOLEAN, INT, BOOLEAN, BOOLEAN)
    TO agent_read_mcp;


COMMIT;
