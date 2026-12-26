-- 045_token_levers_daily_down.sql
-- Reverses migration 045. Drops ONLY the token-lever metrics table; the
-- table is fully recomputable from local session logs via
-- scripts/token_levers_daily.py --days N, so this down is loss-tolerant.
-- Transaction-safe (runs with psql -1 like the up file).

BEGIN;

DROP TABLE IF EXISTS personal.token_levers_daily;

COMMIT;
