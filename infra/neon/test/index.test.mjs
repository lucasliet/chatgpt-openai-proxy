import assert from "node:assert/strict";
import test from "node:test";

test("requires the dedicated database URL instead of administrative fallbacks", async () => {
  const dedicated = process.env.USAGE_RETENTION_DATABASE_URL;
  const direct = process.env.DATABASE_URL_UNPOOLED;
  const pooled = process.env.DATABASE_URL;
  delete process.env.USAGE_RETENTION_DATABASE_URL;
  process.env.DATABASE_URL_UNPOOLED =
    "postgresql://owner@database.example.test/admin";
  process.env.DATABASE_URL = "postgresql://owner@database.example.test/admin";

  try {
    await assert.rejects(
      import("../dist/src/index.js"),
      /USAGE_RETENTION_DATABASE_URL is required/,
    );
  } finally {
    if (dedicated === undefined) {
      delete process.env.USAGE_RETENTION_DATABASE_URL;
    } else {
      process.env.USAGE_RETENTION_DATABASE_URL = dedicated;
    }
    if (direct === undefined) {
      delete process.env.DATABASE_URL_UNPOOLED;
    } else {
      process.env.DATABASE_URL_UNPOOLED = direct;
    }
    if (pooled === undefined) {
      delete process.env.DATABASE_URL;
    } else {
      process.env.DATABASE_URL = pooled;
    }
  }
});
