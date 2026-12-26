-- Down for 043 — explicit judgement signals (gh #234)
--
-- Rollback invariant: a telemetry counter and the evidence justifying it are
-- removed together, never one without the other.
--
-- Restoring the 009 CHECK forces the prevention evidence rows out, and leaving
-- incident_prevention behind would keep those memories ranked on judgement
-- whose audit trail no longer exists — unfalsifiable weight, which is worse
-- than losing the signal. So the counter is decremented by exactly the number
-- of prevention rows being deleted.
--
-- endorsement and correction counts are NOT touched: their evidence kinds
-- survive the restored CHECK, so counter and evidence stay consistent without
-- intervention. Those are operator judgements and re-deriving them is
-- impossible, so they are deliberately preserved.

BEGIN;

REVOKE EXECUTE ON FUNCTION
    agent.record_ghost_signal(TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM agent_read_mcp;

DROP FUNCTION IF EXISTS
    agent.record_ghost_signal(TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT);

WITH doomed AS (
    SELECT memory_pk, count(*)::INT AS n
    FROM agent.ghost_evidence
    WHERE signal_kind = 'prevention'
    GROUP BY memory_pk
)
UPDATE agent.ghost_telemetry t
SET incident_prevention = GREATEST(t.incident_prevention - d.n, 0),
    updated_at          = NOW()
FROM doomed d
WHERE t.memory_pk = d.memory_pk;

DELETE FROM agent.ghost_evidence WHERE signal_kind = 'prevention';

ALTER TABLE agent.ghost_evidence
    DROP CONSTRAINT IF EXISTS ghost_evidence_signal_kind_check;

ALTER TABLE agent.ghost_evidence
    ADD CONSTRAINT ghost_evidence_signal_kind_check
    CHECK (signal_kind IN ('endorsement', 'correction', 'activation'));

COMMIT;
