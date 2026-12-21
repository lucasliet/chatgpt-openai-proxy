import { attachDatabasePool } from "@neon/functions";
import { Pool } from "pg";
import { createUsagePurgeApp } from "./handler.js";
import { purgeExpiredUsage } from "./purge.js";

const connectionString =
  process.env.USAGE_RETENTION_DATABASE_URL ??
  process.env.DATABASE_URL_UNPOOLED ??
  process.env.DATABASE_URL;

if (!connectionString) {
  throw new Error(
    "USAGE_RETENTION_DATABASE_URL, DATABASE_URL_UNPOOLED, or DATABASE_URL is required",
  );
}

const pool = new Pool({ connectionString, max: 1 });
attachDatabasePool(pool);

export default createUsagePurgeApp(() => purgeExpiredUsage(pool));
