-- Migration 046: recurring MAGI review findings sedimentation
--
-- Both tables are populated only by the operator job.  The
-- findings table is a credential-bearing surface: harvested prose is scrubbed
-- before INSERT and must remain excluded from generic search/dub surfaces.

BEGIN;

CREATE TABLE IF NOT EXISTS personal.magi_findings (
    sighting_key     TEXT PRIMARY KEY,
    artifact_digest TEXT NOT NULL,
    content_hash     TEXT NOT NULL,
    first_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    observed_at      TIMESTAMPTZ,
    canonical_repo   TEXT NOT NULL,
    campaign_id      TEXT NOT NULL,
    doc_slug         TEXT,
    artifact_key     TEXT NOT NULL,
    artifact_sha     TEXT,
    round            INTEGER,
    reviewer         TEXT NOT NULL,
    finding_id       TEXT,
    severity_raw     TEXT NOT NULL,
    severity_norm    TEXT NOT NULL,
    shape            TEXT NOT NULL CHECK (shape IN ('full', 'reduced')),
    title             TEXT NOT NULL,
    title_norm        TEXT NOT NULL,
    location          TEXT,
    location_norm     TEXT,
    rationale         TEXT,
    required_fix      TEXT,
    parent_verdict    TEXT CHECK (parent_verdict IN ('verified', 'disputed', 'unreviewed')),
    verdict_round     INTEGER,
    dropped           BOOLEAN NOT NULL DEFAULT false,
    source_path       TEXT NOT NULL,
    source_mtime      TIMESTAMPTZ,
    first_run_id      BIGINT
);

CREATE INDEX IF NOT EXISTS magi_findings_content_hash_idx
    ON personal.magi_findings (content_hash);
CREATE INDEX IF NOT EXISTS magi_findings_campaign_idx
    ON personal.magi_findings (campaign_id);

CREATE TABLE IF NOT EXISTS personal.magi_harvest_runs (
    run_id                       BIGSERIAL PRIMARY KEY,
    started_at                   TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    finished_at                  TIMESTAMPTZ,
    exit_code                    INTEGER,
    mode                         TEXT NOT NULL CHECK (mode IN ('backfill', 'incremental')),
    dirs_found                   INTEGER,
    dirs_skipped_worktree        INTEGER,
    dirs_canonical               INTEGER,
    files_seen                   INTEGER,
    files_parsed                 INTEGER,
    files_findings_bearing       INTEGER,
    findings_seen                INTEGER,
    findings_new                 INTEGER,
    text_rewritten               INTEGER,
    unparsed                     INTEGER,
    skipped_no_title             INTEGER,
    no_findings                  INTEGER,
    reduced_shape                INTEGER,
    doc_slug_underivable         INTEGER,
    observed_at_null             INTEGER,
    dropped_credential           INTEGER,
    verdict_coverage             NUMERIC,
    verification_applied         INTEGER,
    verification_nomatch         INTEGER,
    verification_underspecified  INTEGER,
    recurring_candidates         INTEGER,
    within_campaign_churn        INTEGER
);

COMMENT ON TABLE personal.magi_findings IS
    'Credential-bearing MAGI finding sediment populated by the operator job; excluded from generic search and ghost dub by convention.';
COMMENT ON TABLE personal.magi_harvest_runs IS
    'Run telemetry for the operator job.';
COMMENT ON COLUMN personal.magi_findings.sighting_key IS
    'SHA256 JSON tuple: canonical repo, campaign, source relpath, raw artifact digest, reviewer, finding id or ordinal.';
COMMENT ON COLUMN personal.magi_findings.content_hash IS
    'SHA256 exact identity of redacted normalized finding content; recurrence groups separately by title_norm across distinct artifact_key values.';
COMMENT ON COLUMN personal.magi_findings.first_run_id IS
    'Informational originating run id; intentionally no FK so old run telemetry may be pruned.';

COMMIT;
