-- Run without a transaction: DROP INDEX CONCURRENTLY is transaction-forbidden.
DROP INDEX CONCURRENTLY IF EXISTS library.idx_lib_chunks_dense;
