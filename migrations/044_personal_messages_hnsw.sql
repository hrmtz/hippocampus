-- Declare the production personal.messages ANN index in migrations (gh #214).
-- This definition is the source of truth for its build parameters.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_dense
    ON personal.messages USING hnsw (dense halfvec_ip_ops)
    WITH (m = 16, ef_construction = 64);

-- IF NOT EXISTS also accepts a stale or INVALID same-named index. Refuse to
-- ledger the migration unless the deployed object has the declared contract.
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid
    WHERE i.indexrelid = to_regclass('personal.idx_messages_dense')
      AND i.indrelid = 'personal.messages'::regclass
      AND i.indisvalid
      AND i.indisready
      AND pg_get_indexdef(i.indexrelid)
          LIKE '%USING hnsw (dense halfvec_ip_ops)%'
      AND c.reloptions @> ARRAY['m=16', 'ef_construction=64']
  ) THEN
    RAISE EXCEPTION 'personal.idx_messages_dense does not match the canonical '
      'HNSW contract. Drop it CONCURRENTLY and re-run migration 044.';
  END IF;
END $$;

-- Clean up the unusable index that the former optional 009b migration could
-- have created. The current search function cannot use this base-table index.
DROP INDEX CONCURRENTLY IF EXISTS agent.idx_ghost_dense_bge_m3;
