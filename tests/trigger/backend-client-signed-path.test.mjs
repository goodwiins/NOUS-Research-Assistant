// GOO-479: the service JWT's `path` claim must match the backend's ASGI path,
// which never carries a query string or fragment.
// Run: node --experimental-transform-types --experimental-test-module-mocks \
//        --test tests/trigger/*.test.mjs
import assert from "node:assert/strict";
import { afterEach, mock, test } from "node:test";

// Backend calls need the Trigger service identity; these are test values.
process.env.TRIGGER_SERVICE_SIGNING_KEY ??=
  "trigger-service-test-key-at-least-32-bytes";
process.env.TRIGGER_SERVICE_USER_ID ??= "9f181a6c-dcc0-42d8-b810-b20ad1d42bee";

const quiet = { info() {}, warn() {}, error() {}, log() {} };
mock.module("@trigger.dev/sdk", { namedExports: { logger: quiet } });

const { backendClient } =
  await import("../../src/trigger/_lib/backend-client.ts");

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

function captureCalls() {
  const calls = [];
  globalThis.fetch = async (url, init) => {
    const auth = init?.headers?.Authorization ?? "";
    const claims = JSON.parse(
      Buffer.from(auth.split(" ")[1].split(".")[1], "base64url").toString(),
    );
    calls.push({ url, claims });
    return new Response("{}", { status: 200 });
  };
  return calls;
}

test("the signed path drops the query string but the request keeps it", async () => {
  const calls = captureCalls();
  await backendClient.get("/api/v1/workers/status?verbose=1&x=%2F");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].claims.path, "/api/v1/workers/status");
  assert.equal(calls[0].claims.method, "GET");
  assert.match(
    String(calls[0].url),
    /\/api\/v1\/workers\/status\?verbose=1&x=%2F$/,
  );
});

test("the signed path drops a fragment", async () => {
  const calls = captureCalls();
  await backendClient.post("/api/v1/arxiv/search#top", {});
  assert.equal(calls[0].claims.path, "/api/v1/arxiv/search");
  assert.equal(calls[0].claims.method, "POST");
});

test("a plain path is signed unchanged", async () => {
  const calls = captureCalls();
  await backendClient.post("/api/v1/arxiv/ingest", {});
  assert.equal(calls[0].claims.path, "/api/v1/arxiv/ingest");
});
