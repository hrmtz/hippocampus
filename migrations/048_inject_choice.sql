-- Migration 048: session-start inject choice (gh #334).
--
-- Additive. No existing row is rewritten: the new boolean columns default
-- to false and the folder-rule table ships empty.
--
-- personal.inject_folder_rules is the injection-only list (conversations in
-- such a folder are still stored). no_inject skips the start injection.
-- allow_security lets a folder receive security_topic rows at start.
-- Prefix shape matches conversation_inject_excluded_paths (absolute, trailing
-- slash). The injection role's SELECT mirrors migration 017.
--
-- agent_read_mcp has no table SELECT on personal.conversations (migration
-- 015). It receives the new flag only, so the hook can filter before LIMIT
-- without seeing summary_text.
--
-- agent.search_ghost_ranked applies LIMIT inside the function. A sixth
-- argument, default TRUE, drops security_topic rows from the candidate set
-- before that LIMIT. The 5-argument call used by search_ghost_memory is
-- unchanged and still returns those rows. agent_dub's table-level INSERT
-- and UPDATE from migration 009 already cover the new ghost column.
--
-- personal.cwd_matches_prefix is the SQL form of classify_cwd for the recent
-- topics statement, which cannot fetch the rules and then match in Python
-- without a second round trip. It returns false when the cwd cannot be
-- placed; the hook treats that as a skip only when a no_inject row exists.
--
-- Rollback: psql -v ON_ERROR_STOP=1 -f migrations/048_inject_choice_down.sql

BEGIN;

CREATE TABLE IF NOT EXISTS personal.inject_folder_rules (
    path_prefix TEXT PRIMARY KEY
        CHECK (path_prefix ~ '^/.*/$'),
    rule        TEXT NOT NULL
        CHECK (rule IN ('no_inject', 'allow_security')),
    reason      TEXT,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE agent.ghost_memories
    ADD COLUMN IF NOT EXISTS security_topic BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE personal.conversations
    ADD COLUMN IF NOT EXISTS security_topic BOOLEAN NOT NULL DEFAULT FALSE;

GRANT SELECT ON personal.inject_folder_rules TO agent_read_mcp;

GRANT SELECT (conv_id, security_topic)
    ON personal.conversations TO agent_read_mcp;

-- Lexical components, the same rules as excluded_paths._components.
CREATE OR REPLACE FUNCTION personal.path_components(p_path text, p_clamp boolean)
RETURNS text[]
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog
AS $fn$
DECLARE
    part text;
    parts text[] := ARRAY[]::text[];
BEGIN
    IF p_path IS NULL OR left(p_path, 1) <> '/' THEN
        RETURN NULL;
    END IF;
    FOREACH part IN ARRAY string_to_array(p_path, '/') LOOP
        IF part IS NULL OR part = '' OR part = '.' THEN
            NULL;
        ELSIF part <> '..' THEN
            parts := parts || part;
        ELSIF cardinality(parts) > 0 THEN
            parts := parts[1:cardinality(parts) - 1];
        ELSIF NOT p_clamp THEN
            RETURN NULL;
        END IF;
    END LOOP;
    RETURN parts;
END;
$fn$;

CREATE OR REPLACE FUNCTION personal.cwd_prefix_hit(p_cwd text[], p_prefix text[])
RETURNS boolean
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog
AS $fn$
DECLARE
    n int;
    i int;
    fold boolean;
    left_part text;
    right_part text;
BEGIN
    IF p_cwd IS NULL OR p_prefix IS NULL THEN
        RETURN false;
    END IF;
    n := cardinality(p_prefix);
    IF n = 0 THEN
        RETURN true;  -- a prefix that normalises to the root matches every cwd
    END IF;
    IF cardinality(p_cwd) < n THEN
        RETURN false;
    END IF;
    fold := lower(p_cwd[1]) = 'users' OR lower(p_prefix[1]) = 'users';
    FOR i IN 1..n LOOP
        left_part := p_cwd[i];
        right_part := p_prefix[i];
        IF fold THEN
            left_part := lower(normalize(left_part, NFC));
            right_part := lower(normalize(right_part, NFC));
        END IF;
        IF left_part IS DISTINCT FROM right_part THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
END;
$fn$;

CREATE OR REPLACE FUNCTION personal.cwd_matches_prefix(p_cwd text, p_prefix text)
RETURNS boolean
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog
AS $fn$
DECLARE
    cwd text[];
    pref text[];
    mirror text[];
BEGIN
    cwd := personal.path_components(p_cwd, false);
    pref := personal.path_components(p_prefix, true);
    IF cwd IS NULL OR pref IS NULL THEN
        RETURN false;
    END IF;
    IF personal.cwd_prefix_hit(cwd, pref) THEN
        RETURN true;
    END IF;
    mirror := NULL;
    IF cardinality(pref) >= 2 AND pref[1] = 'home' THEN
        mirror := ARRAY['Users']::text[] || pref[2:cardinality(pref)];
    ELSIF cardinality(pref) >= 2 AND lower(pref[1]) = 'users' THEN
        mirror := ARRAY['home']::text[] || pref[2:cardinality(pref)];
    END IF;
    RETURN mirror IS NOT NULL AND personal.cwd_prefix_hit(cwd, mirror);
END;
$fn$;

DROP FUNCTION IF EXISTS agent.search_ghost_ranked(TEXT, vector, TEXT, BOOLEAN, INT);
DROP FUNCTION IF EXISTS agent.search_ghost_ranked(TEXT, vector, TEXT, BOOLEAN, INT, BOOLEAN);

CREATE FUNCTION agent.search_ghost_ranked(
    p_query_text         TEXT,
    p_query_vec          vector(1024),
    p_current_project    TEXT,
    p_include_restricted BOOLEAN,
    p_n_results          INT,
    p_include_security   BOOLEAN DEFAULT TRUE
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
    rank_score           DOUBLE PRECISION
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
            COALESCE(t.activation_count, 0)         AS activation_count,
            COALESCE(t.incident_prevention, 0)      AS incident_prevention,
            COALESCE(t.user_endorsement, 0)         AS user_endorsement,
            COALESCE(t.user_correction, 0)          AS user_correction,
            COALESCE(t.prediction_error_ewma, 0.0)  AS prediction_error_ewma,
            t.last_activated_at
        FROM agent.ghost_memories m
        LEFT JOIN agent.ghost_telemetry t ON t.memory_pk = m.id
        WHERE m.deleted_at IS NULL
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
        ) AS rank_score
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

COMMENT ON FUNCTION agent.search_ghost_ranked(TEXT, vector, TEXT, BOOLEAN, INT, BOOLEAN) IS
    'Hybrid ghost ranking via RRF (gh #34), plus p_include_security (gh #334). Default TRUE keeps the 5-arg search call. FALSE removes security_topic rows before LIMIT. SECURITY DEFINER, search_path pinned.';

GRANT EXECUTE ON FUNCTION agent.search_ghost_ranked(TEXT, vector, TEXT, BOOLEAN, INT, BOOLEAN)
    TO agent_read_mcp;

COMMIT;
