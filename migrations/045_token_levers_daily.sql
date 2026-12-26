-- Migration 045: daily token-lever metrics (personal.token_levers_daily)
--
-- Continuous measurement for token-reduction levers:
-- (a) tool-call bundling adoption rate (singleton vs >=2 tool_use per API
--     response) so a regression is noticed, and
-- (b) daily top fat tool_results (the "offenders" feeding most of the context
--     inflow) so the next lever target is enumerated automatically.
--
-- Aggregated per-day across Claude Code sessions (~/.claude/projects
-- transcripts) by the operator job (cron, one host only).
-- One row per day; reruns upsert, so the table is always recomputable from
-- local logs. Complements personal.token_burn_daily (037): that ledger
-- tracks how MUCH is burned per provider, this one tracks WHY (bundling
-- shape + offender list) for the Claude provider.

BEGIN;

CREATE TABLE IF NOT EXISTS personal.token_levers_daily (
    day               DATE             NOT NULL,
    sessions          INTEGER          NOT NULL DEFAULT 0,  -- analyzed session files attributed to this day (by mtime)
    responses         INTEGER          NOT NULL DEFAULT 0,  -- API responses (assistant turns with usage)
    singleton_rate    DOUBLE PRECISION NOT NULL DEFAULT 0,  -- tool-bearing messages with exactly 1 tool_use / all tool-bearing
    at_least_two_rate DOUBLE PRECISION NOT NULL DEFAULT 0,  -- bundling adoption: >=2 tool_use messages / all tool-bearing
    cache_read        BIGINT           NOT NULL DEFAULT 0,  -- cache_read_input_tokens sum
    cache_creation    BIGINT           NOT NULL DEFAULT 0,  -- cache_creation_input_tokens sum
    output_tokens     BIGINT           NOT NULL DEFAULT 0,
    top_offenders     JSONB            NOT NULL DEFAULT '[]'::jsonb,  -- top 10 fat tool_results: [{chars, tool_name, label}]
    computed_at       TIMESTAMPTZ      NOT NULL DEFAULT now(),
    PRIMARY KEY (day)
);

COMMENT ON TABLE personal.token_levers_daily IS
    'Per-day Claude Code token-lever metrics (bundling adoption + fat tool_result offenders), aggregated from local session logs by the operator job.';

COMMIT;
