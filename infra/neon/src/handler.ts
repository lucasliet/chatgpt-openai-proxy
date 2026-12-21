import { Hono } from "hono";
import type { UsagePurgeResult } from "./purge.js";
import { parseScheduledTrigger } from "./trigger.js";

export type UsagePurge = () => Promise<UsagePurgeResult>;

/**
 * Selects a non-sensitive error label for structured logs.
 * @param error Value thrown by the transaction.
 * @returns The error class name without connection details or SQL values.
 */
function errorName(error: unknown): string {
  return error instanceof Error ? error.name : "UnknownError";
}

/**
 * Creates the scheduled POST handler with an injectable purge transaction.
 * @param purgeExpiredUsage Transaction to execute after trigger validation.
 * @returns A Hono application that exposes only the scheduled POST route.
 */
export function createUsagePurgeApp(purgeExpiredUsage: UsagePurge): Hono {
  const app = new Hono();

  app.post("/", async (context) => {
    const invocationHeader = context.req.header("x-neon-trigger-invocation-id");
    if (!invocationHeader) {
      return context.json({ error: "not a trigger call" }, 401);
    }

    let payload: unknown;
    try {
      payload = await context.req.json();
    } catch {
      return context.json({ error: "invalid schedule trigger envelope" }, 400);
    }
    const trigger = parseScheduledTrigger(payload);
    if (!trigger) {
      return context.json({ error: "invalid schedule trigger envelope" }, 400);
    }
    if (trigger.invocationId !== invocationHeader) {
      return context.json({ error: "trigger invocation mismatch" }, 401);
    }

    const startedAt = performance.now();
    try {
      const result = await purgeExpiredUsage();
      const durationMs = Math.round(performance.now() - startedAt);
      console.log(
        JSON.stringify({
          event: "usage_purge",
          status: "success",
          invocation_id: trigger.invocationId,
          scheduled_at: trigger.scheduledAt,
          cutoff: result.cutoff,
          deleted_count: result.deletedCount,
          duration_ms: durationMs,
        }),
      );
      return context.json({
        ok: true,
        scheduled_at: trigger.scheduledAt,
        cutoff: result.cutoff,
        deleted_count: result.deletedCount,
      });
    } catch (error) {
      const durationMs = Math.round(performance.now() - startedAt);
      console.error(
        JSON.stringify({
          event: "usage_purge",
          status: "error",
          invocation_id: trigger.invocationId,
          scheduled_at: trigger.scheduledAt,
          duration_ms: durationMs,
          error: errorName(error),
        }),
      );
      return context.json({ error: "usage purge failed" }, 500);
    }
  });

  return app;
}
