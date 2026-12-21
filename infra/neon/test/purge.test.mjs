import assert from "node:assert/strict";
import test from "node:test";
import {
  PURGE_EXPIRED_USAGE_SQL,
  purgeExpiredUsage,
} from "../dist/src/purge.js";

/**
 * Creates a transactional SQL double that records statements and release calls.
 * @param row Result returned for the fixed purge statement.
 * @param failingStatement Optional statement that should reject.
 * @returns The fake pool, statement log, and release counter.
 */
function createPoolDouble(row, failingStatement = null) {
  const statements = [];
  let releases = 0;
  const client = {
    async query(statement) {
      statements.push(statement);
      if (statement === failingStatement) {
        throw new Error("database unavailable");
      }
      if (statement === PURGE_EXPIRED_USAGE_SQL) {
        return { rows: [row] };
      }
      return { rows: [] };
    },
    release() {
      releases += 1;
    },
  };
  return {
    statements,
    releases: () => releases,
    pool: { connect: async () => client },
  };
}

const resultRow = {
  cutoff: new Date("2026-09-04T12:00:00.000Z"),
  deleted_count: "2",
};

test("commits the fixed deletion before returning its summary", async () => {
  const { pool, statements, releases } = createPoolDouble(resultRow);

  const result = await purgeExpiredUsage(pool);

  assert.deepEqual(result, {
    cutoff: "2026-09-04T12:00:00.000Z",
    deletedCount: 2,
  });
  assert.deepEqual(statements, [
    "BEGIN",
    "SET LOCAL statement_timeout = '10s'",
    "SET LOCAL lock_timeout = '2s'",
    PURGE_EXPIRED_USAGE_SQL,
    "COMMIT",
  ]);
  assert.equal(releases(), 1);
});

test("rolls back a failed deletion and releases the client", async () => {
  const { pool, statements, releases } = createPoolDouble(
    resultRow,
    PURGE_EXPIRED_USAGE_SQL,
  );

  await assert.rejects(purgeExpiredUsage(pool), /database unavailable/);

  assert.equal(statements.includes("COMMIT"), false);
  assert.equal(statements.at(-1), "ROLLBACK");
  assert.equal(releases(), 1);
});

test("does not report success when commit fails", async () => {
  const { pool, statements, releases } = createPoolDouble(resultRow, "COMMIT");

  await assert.rejects(purgeExpiredUsage(pool), /database unavailable/);

  assert.equal(statements.at(-1), "ROLLBACK");
  assert.equal(releases(), 1);
});

test("rolls back a malformed database result", async () => {
  const { pool, statements, releases } = createPoolDouble({
    cutoff: "invalid",
    deleted_count: "not-a-number",
  });

  await assert.rejects(purgeExpiredUsage(pool), /invalid cutoff/);

  assert.equal(statements.includes("COMMIT"), false);
  assert.equal(statements.at(-1), "ROLLBACK");
  assert.equal(releases(), 1);
});

test("keeps the cutoff independent from payload input", () => {
  assert.equal(PURGE_EXPIRED_USAGE_SQL.includes("$1"), false);
  assert.equal(PURGE_EXPIRED_USAGE_SQL.includes("CURRENT_TIMESTAMP"), true);
  assert.equal(PURGE_EXPIRED_USAGE_SQL.includes("hour <="), true);
  assert.equal(PURGE_EXPIRED_USAGE_SQL.includes("INTERVAL '30 days'"), true);
  assert.equal(PURGE_EXPIRED_USAGE_SQL.includes("public.proxy_usage"), true);
});
