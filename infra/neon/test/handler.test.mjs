import assert from "node:assert/strict";
import test from "node:test";
import { createUsagePurgeApp } from "../dist/src/handler.js";

const invocationId = "invocation-1";
const purgeResult = {
  cutoff: "2026-09-04T12:00:00.000Z",
  deletedCount: 2,
};

/**
 * Builds the complete Neon schedule envelope used by handler tests.
 * @returns A valid scheduled-trigger request body.
 */
function validEnvelope() {
  return {
    version: 1,
    invocation_id: invocationId,
    trigger: { type: "schedule", id: "trigger-1", name: "usagepurge" },
    data: { scheduled_at: "2026-10-04T12:00:00Z" },
    previous_attempts: [],
    previous_attempts_omitted: 0,
  };
}

/**
 * Sends a validly encoded trigger request with the Neon invocation header.
 * @param app Hono application under test.
 * @param envelope Request body to encode.
 * @param header Invocation ID sent independently from the body.
 * @returns The HTTP response promise.
 */
function postEnvelope(app, envelope, header = invocationId) {
  return app.request("/", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-neon-trigger-invocation-id": header,
    },
    body: JSON.stringify(envelope),
  });
}

test("returns the purge summary after the transaction resolves", async (t) => {
  t.mock.method(console, "log", () => {});
  let resolvePurge;
  let settled = false;
  const app = createUsagePurgeApp(
    () =>
      new Promise((resolve) => {
        resolvePurge = resolve;
      }),
  );

  const responsePromise = postEnvelope(app, validEnvelope()).then(
    (response) => {
      settled = true;
      return response;
    },
  );
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(settled, false);

  resolvePurge(purgeResult);
  const response = await responsePromise;
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), {
    ok: true,
    scheduled_at: "2026-10-04T12:00:00Z",
    cutoff: purgeResult.cutoff,
    deleted_count: 2,
  });
});

test("rejects a request without the Neon invocation header", async () => {
  let purges = 0;
  const app = createUsagePurgeApp(async () => {
    purges += 1;
    return purgeResult;
  });

  const response = await app.request("/", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(validEnvelope()),
  });

  assert.equal(response.status, 401);
  assert.equal(purges, 0);
});

test("rejects a header and body invocation mismatch", async () => {
  let purges = 0;
  const app = createUsagePurgeApp(async () => {
    purges += 1;
    return purgeResult;
  });

  const response = await postEnvelope(
    app,
    validEnvelope(),
    "another-invocation",
  );

  assert.equal(response.status, 401);
  assert.equal(purges, 0);
});

test("rejects malformed JSON", async () => {
  let purges = 0;
  const app = createUsagePurgeApp(async () => {
    purges += 1;
    return purgeResult;
  });

  const response = await app.request("/", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-neon-trigger-invocation-id": invocationId,
    },
    body: "{",
  });

  assert.equal(response.status, 400);
  assert.equal(purges, 0);
});

const invalidEnvelopes = [
  ["an empty object", {}],
  ["an unsupported version", { ...validEnvelope(), version: 2 }],
  [
    "a non-schedule trigger",
    {
      ...validEnvelope(),
      trigger: {
        type: "storage_object_created",
        id: "trigger-1",
        name: "usagepurge",
      },
    },
  ],
  [
    "an invalid schedule timestamp",
    { ...validEnvelope(), data: { scheduled_at: "not-a-date" } },
  ],
  ["missing retry metadata", { ...validEnvelope(), previous_attempts: null }],
];

for (const [name, envelope] of invalidEnvelopes) {
  test(`rejects ${name}`, async () => {
    let purges = 0;
    const app = createUsagePurgeApp(async () => {
      purges += 1;
      return purgeResult;
    });

    const response = await postEnvelope(app, envelope);

    assert.equal(response.status, 400);
    assert.equal(purges, 0);
  });
}

test("returns a sanitized error when the transaction fails", async (t) => {
  const logs = [];
  t.mock.method(console, "error", (line) => logs.push(line));
  const app = createUsagePurgeApp(async () => {
    throw new Error("private connection details");
  });

  const response = await postEnvelope(app, validEnvelope());

  assert.equal(response.status, 500);
  assert.deepEqual(await response.json(), { error: "usage purge failed" });
  assert.equal(
    response.headers.get("content-type").includes("application/json"),
    true,
  );
  assert.equal(logs.length, 1);
  assert.equal(logs[0].includes("private connection details"), false);
  assert.equal(JSON.parse(logs[0]).error, "Error");
});

test("does not route other HTTP methods to the purge", async () => {
  let purges = 0;
  const app = createUsagePurgeApp(async () => {
    purges += 1;
    return purgeResult;
  });

  const response = await app.request("/", { method: "GET" });

  assert.equal(response.status, 404);
  assert.equal(purges, 0);
});
