import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { afterEach, beforeEach, mock, test } from "node:test";

const quiet = { info() {}, warn() {}, error() {} };
let childPayloads = [];
mock.module("@trigger.dev/sdk", {
  namedExports: {
    logger: quiet,
    task: (definition) => ({
      ...definition,
      batchTriggerAndWait: async (items) => {
        childPayloads = items;
        return { runs: [{ ok: true, output: { status: "completed" } }] };
      },
    }),
    metadata: { set() {} },
    wait: { for: async () => {} },
  },
});
registerHooks({
  resolve(specifier, context, next) {
    if (specifier.startsWith(".") && !/\.[cm]?[jt]s$/.test(specifier)
      && context.parentURL?.includes("/src/trigger/")) {
      return next(`${specifier}.ts`, context);
    }
    return next(specifier, context);
  },
});

const { batchProcessDocuments } = await import("../../src/trigger/documents/batch-process.ts");
const { orchestrateDocumentProcessing } = await import("../../src/trigger/documents/process-document.ts");
const originalFetch = globalThis.fetch;
const originalRoleKey = process.env.SUPABASE_SERVICE_ROLE_KEY;
beforeEach(() => { process.env.SUPABASE_SERVICE_ROLE_KEY = "service-role-secret"; });
afterEach(() => {
  globalThis.fetch = originalFetch;
  if (originalRoleKey === undefined) delete process.env.SUPABASE_SERVICE_ROLE_KEY;
  else process.env.SUPABASE_SERVICE_ROLE_KEY = originalRoleKey;
});

const documentId = "22222222-2222-4222-8222-222222222222";
const capability = "c".repeat(43);
const payload = {
  documentIds: [documentId], priority: "normal",
  capability,
};

test("worker validates the batch cap before any backend call", async () => {
  let calls = 0;
  globalThis.fetch = async () => { calls++; throw new Error("unexpected fetch"); };
  await assert.rejects(batchProcessDocuments.run({ ...payload, documentIds: Array(26).fill(documentId) }));
  assert.equal(calls, 0);
});

test("worker sends only its scoped capability to the backend", async () => {
  // The worker catches fetch errors, so inspect the request after it returns.
  const requests = [];
  globalThis.fetch = async (url, init) => {
    requests.push({ url, headers: { ...init.headers } });
    return Response.json({ detail: "Invalid processing request" }, { status: 400 });
  };
  const result = await batchProcessDocuments.run(payload);
  assert.equal(result.status, "failed");
  assert.equal(requests.length, 1);
  assert.equal(new URL(requests[0].url).pathname, `/api/v1/processing/trigger-batch/documents/${documentId}/process`);
  assert.equal(requests[0].headers["X-Trigger-Batch-Capability"], capability);
  assert.equal(requests[0].headers.Authorization, undefined);
});

test("worker carries only the scoped capability into child polling", async () => {
  childPayloads = [];
  globalThis.fetch = async () => Response.json({ job_id: "job_123" });
  const result = await batchProcessDocuments.run(payload);
  assert.equal(result.completed, 1);
  assert.deepEqual(childPayloads, [{
    payload: { jobId: "job_123", documentId, capability },
  }]);
});

test("child polling uses the job-scoped capability", async () => {
  const requests = [];
  globalThis.fetch = async (url, init) => {
    requests.push({ url, headers: { ...init.headers } });
    return Response.json({ detail: "Processing job not found" }, { status: 404 });
  };
  const result = await orchestrateDocumentProcessing.run({
    jobId: "job_123", documentId, capability,
  });
  assert.equal(result.status, "not_found");
  assert.equal(requests.length, 1);
  assert.equal(new URL(requests[0].url).pathname, "/api/v1/processing/trigger-batch/jobs/job_123");
  assert.equal(requests[0].headers["X-Trigger-Batch-Capability"], capability);
  assert.equal(requests[0].headers.Authorization, undefined);
});
