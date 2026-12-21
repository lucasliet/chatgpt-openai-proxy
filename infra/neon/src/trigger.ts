export interface ScheduledTrigger {
  invocationId: string;
  scheduledAt: string;
}

/**
 * Checks whether an unknown JSON value is an object rather than an array.
 * @param value JSON value to inspect.
 * @returns Whether the value can be read as a string-keyed object.
 */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Checks that a required envelope field contains text.
 * @param value Envelope field to inspect.
 * @returns Whether the value is a non-empty string.
 */
function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.length > 0;
}

/**
 * Checks the numeric retry-count fields in the trigger envelope.
 * @param value Envelope field to inspect.
 * @returns Whether the value is an integer greater than or equal to zero.
 */
function isNonNegativeInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

/**
 * Validates the scheduled-trigger envelope without accepting any SQL input.
 * @param value Parsed request JSON supplied by the caller.
 * @returns Correlation fields for a valid schedule invocation, or null when invalid.
 */
export function parseScheduledTrigger(value: unknown): ScheduledTrigger | null {
  if (!isRecord(value) || value.version !== 1) {
    return null;
  }
  if (!isNonEmptyString(value.invocation_id) || !isRecord(value.trigger)) {
    return null;
  }
  if (
    value.trigger.type !== "schedule" ||
    !isNonEmptyString(value.trigger.id) ||
    !isNonEmptyString(value.trigger.name)
  ) {
    return null;
  }
  if (!isRecord(value.data) || !isNonEmptyString(value.data.scheduled_at)) {
    return null;
  }
  if (Number.isNaN(Date.parse(value.data.scheduled_at))) {
    return null;
  }
  if (!Array.isArray(value.previous_attempts)) {
    return null;
  }
  if (!isNonNegativeInteger(value.previous_attempts_omitted)) {
    return null;
  }
  return {
    invocationId: value.invocation_id,
    scheduledAt: value.data.scheduled_at,
  };
}
