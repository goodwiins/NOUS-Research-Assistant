// The other tests in this folder mock @trigger.dev/sdk, so nothing loaded the
// real package. A pnpm override held @trigger.dev/core at 4.5.6 while the SDK
// moved to 4.8.10 (which depends on core 4.8.10 exactly), and the real import
// failed with ERR_PACKAGE_PATH_NOT_EXPORTED for '@trigger.dev/core/webhooks'.
//
// These checks load the real SDK and keep the three Trigger.dev versions in
// step: the SDK, the core it resolves, and the CLI the root scripts run. The
// Trigger.dev docs require the CLI and the @trigger.dev/* packages to match;
// `deploy` fails on a mismatch.
// Run: node --experimental-transform-types --experimental-test-module-mocks \
//        --test tests/trigger/*.test.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const rootManifestPath = fileURLToPath(
  new URL("../../package.json", import.meta.url),
);
const rootManifest = JSON.parse(readFileSync(rootManifestPath, "utf8"));
const requireFromRoot = createRequire(rootManifestPath);
const sdkManifestPath = requireFromRoot.resolve(
  "@trigger.dev/sdk/package.json",
);
const sdkManifest = JSON.parse(readFileSync(sdkManifestPath, "utf8"));

test("the real @trigger.dev/sdk loads", async () => {
  const sdk = await import("@trigger.dev/sdk");
  assert.equal(typeof sdk.task, "function");
  assert.equal(typeof sdk.defineConfig, "function");
});

test("the SDK resolves the @trigger.dev/core version it declares", () => {
  const corePath = createRequire(sdkManifestPath).resolve(
    "@trigger.dev/core/package.json",
  );
  const core = JSON.parse(readFileSync(corePath, "utf8"));
  assert.equal(
    core.version,
    sdkManifest.dependencies["@trigger.dev/core"],
    "a pnpm override or stale lockfile is holding @trigger.dev/core at another version",
  );
});

test("the trigger.dev CLI in the root scripts matches the SDK version", () => {
  for (const name of ["trigger:dev", "trigger:deploy"]) {
    const pinned = /trigger\.dev@(\S+)/.exec(rootManifest.scripts[name])?.[1];
    assert.equal(
      pinned,
      sdkManifest.version,
      `${name} runs trigger.dev@${pinned}`,
    );
  }
});
