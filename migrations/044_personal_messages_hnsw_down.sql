-- Run without a transaction: DROP INDEX CONCURRENTLY is transaction-forbidden.
DROP INDEX CONCURRENTLY IF EXISTS personal.idx_messages_dense;
