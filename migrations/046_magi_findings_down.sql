-- Reverses migration 046.
-- Both tables are fully recomputable from write-once MAGI artifacts, so this
-- loss is tolerated. Drop the dependent findings table before run telemetry.

BEGIN;

DROP TABLE IF EXISTS personal.magi_findings;
DROP TABLE IF EXISTS personal.magi_harvest_runs;

COMMIT;
