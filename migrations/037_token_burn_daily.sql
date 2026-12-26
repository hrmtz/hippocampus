-- Migration 037: per-day LLM token burn ledger (personal.token_burn_daily)
--
-- Daily aggregation of new-work tokens (input + cache-creation; cache READS
-- excluded) across the local CLI fleets — Kimi (~/.kimi-code wire.jsonl),
-- Claude (~/.claude/projects transcripts), Codex (~/.codex/sessions rollouts).
-- Written by scripts/token_burn_daily.py (cron). One row per (day, provider);
-- reruns upsert, so the table is always recomputable from local logs.
--
-- Deploy order: apply this migration BEFORE restarting hippocampus-mcp /
-- -sse / -connector — the get_token_burn tool is capability-gated on this
-- table at boot (a server started pre-migration hides the tool until its
-- next restart).

BEGIN;

CREATE TABLE IF NOT EXISTS personal.token_burn_daily (
    day           DATE        NOT NULL,
    provider      TEXT        NOT NULL,              -- kimi | claude | codex
    input_tokens  BIGINT      NOT NULL DEFAULT 0,    -- new-work input (cache reads excluded)
    output_tokens BIGINT      NOT NULL DEFAULT 0,
    computed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (day, provider)
);

COMMENT ON TABLE personal.token_burn_daily IS
    'Per-day LLM token burn by provider, aggregated from local CLI session logs by scripts/token_burn_daily.py.';

COMMIT;
