import type { Pool } from "pg";

export const PURGE_EXPIRED_USAGE_SQL = `
WITH retention AS (
    SELECT (
        date_trunc('hour', CURRENT_TIMESTAMP AT TIME ZONE 'UTC')
        - INTERVAL '30 days'
    ) AT TIME ZONE 'UTC' AS cutoff
), deleted AS (
    DELETE FROM public.proxy_usage
    WHERE hour <= (SELECT cutoff FROM retention)
    RETURNING 1
)
SELECT
    (SELECT cutoff FROM retention) AS cutoff,
    count(*) AS deleted_count
FROM deleted;
`;

export interface UsagePurgeResult {
  cutoff: string;
  deletedCount: number;
}

interface UsagePurgeRow {
  cutoff: Date | string;
  deleted_count: string | number;
}

/**
 * Converts PostgreSQL driver values into a safe execution summary.
 * @param row Single row returned by the deletion CTE.
 * @returns The ISO UTC cutoff and non-negative number of deleted buckets.
 */
function parsePurgeRow(row: UsagePurgeRow | undefined): UsagePurgeResult {
  if (!row) {
    throw new Error("Usage purge returned no result row");
  }
  const cutoff = row.cutoff instanceof Date ? row.cutoff : new Date(row.cutoff);
  const deletedCount = Number(row.deleted_count);
  if (Number.isNaN(cutoff.getTime())) {
    throw new Error("Usage purge returned an invalid cutoff");
  }
  if (!Number.isSafeInteger(deletedCount) || deletedCount < 0) {
    throw new Error("Usage purge returned an invalid deleted count");
  }
  return { cutoff: cutoff.toISOString(), deletedCount };
}

/**
 * Deletes expired hourly buckets and commits before returning the execution summary.
 * @param pool PostgreSQL pool bound to the intended branch and database.
 * @returns The committed cutoff and deletion count.
 */
export async function purgeExpiredUsage(pool: Pool): Promise<UsagePurgeResult> {
  const client = await pool.connect();
  try {
    await client.query("BEGIN");
    await client.query("SET LOCAL statement_timeout = '10s'");
    await client.query("SET LOCAL lock_timeout = '2s'");
    const result = await client.query<UsagePurgeRow>(PURGE_EXPIRED_USAGE_SQL);
    const summary = parsePurgeRow(result.rows[0]);
    await client.query("COMMIT");
    return summary;
  } catch (error) {
    try {
      await client.query("ROLLBACK");
    } catch (rollbackError) {
      throw new AggregateError(
        [error, rollbackError],
        "Usage purge and rollback failed",
      );
    }
    throw error;
  } finally {
    client.release();
  }
}
