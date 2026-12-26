-- Declare the production library.chunks ANN index in migrations (gh #214).
-- Ingest scripts REINDEX this index and do not duplicate its build parameters.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lib_chunks_dense
    ON library.chunks USING hnsw (dense halfvec_ip_ops)
    WITH (m = 16, ef_construction = 64);

-- IF NOT EXISTS also accepts a stale or INVALID same-named index. Refuse to
-- ledger the migration unless the deployed object has the declared contract.
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid
    WHERE i.indexrelid = to_regclass('library.idx_lib_chunks_dense')
      AND i.indrelid = 'library.chunks'::regclass
      AND i.indisvalid
      AND i.indisready
      AND pg_get_indexdef(i.indexrelid)
          LIKE '%USING hnsw (dense halfvec_ip_ops)%'
      AND c.reloptions @> ARRAY['m=16', 'ef_construction=64']
  ) THEN
    RAISE EXCEPTION 'library.idx_lib_chunks_dense does not match the canonical '
      'HNSW contract. Drop it CONCURRENTLY and re-run migration 044b.';
  END IF;
END $$;
