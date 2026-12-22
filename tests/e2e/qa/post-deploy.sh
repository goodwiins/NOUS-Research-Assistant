#!/usr/bin/env bash
# Run from the checkout root. Keep this allowlist separate from --suite all defaults.
set -euo pipefail
umask 077
if [[ $# != 2 || ! $1 =~ ^[0-9a-f]{40}$ || ( $2 != --allow-writes && $2 != --list ) ]]; then
  echo 'Usage: bash tests/e2e/qa/post-deploy.sh EXPECTED_BACKEND_SHA --list|--allow-writes' >&2
  exit 2
fi
expected=$1
check_backend() {
  node --input-type=module - "$expected" <<'JS'
const health = await fetch('https://dev-api.goodwiinz.tech/health', {
  signal: AbortSignal.timeout(15000), redirect: 'error',
});
const body = await health.json();
if (!health.ok || body.status !== 'healthy' || body.git_sha !== process.argv[2]) {
  console.error('The public backend is unhealthy or running a different release.');
  process.exit(2);
}
JS
}
if [[ $2 == --allow-writes ]]; then
  check_backend
  if [[ -z ${NOUS_QA_EMAIL:-} || -z ${NOUS_QA_PASSWORD:-} ]]; then
    # Run anonymous probes and let the runner record each signed-in case as
    # BLOCKED. Its incomplete report exits 2 even if all public probes pass.
    echo 'Authenticated checks require the dedicated NOUS QA account.' >&2
  fi
fi
pnpm qa:nous --suite all "$2" \
  --base-url https://goodwiinz.tech --api-url https://dev-api.goodwiinz.tech/api/v1 \
  --expected-backend-sha "$expected" --max-turns 9 --timeout-ms 150000 \
  --output-dir .verify-artifacts/post-deploy \
  --scenario smoke.login-availability \
  --scenario smoke.dashboard-protection \
  --scenario smoke.backend-health-identity \
  --scenario workflow.login-authenticated \
  --scenario workflow.capability-discovery \
  --scenario workflow.responsive-navigation \
  --scenario workflow.reload-persistence \
  --scenario workflow.chat-send-stream-reload \
  --scenario workflow.project-creation-via-chat \
  --scenario workflow.hitl-deny \
  --scenario workflow.document-upload-and-attachment \
  --scenario workflow.workspace-conversation-thread-lifecycle \
  --scenario workflow.q-and-a-memory \
  --scenario workflow.message-pagination-order \
  --scenario workflow.q-and-a-thread-isolation \
  --scenario workflow.unicode-message \
  --scenario workflow.history-search-and-draft-isolation \
  --scenario workflow.export-markdown \
  --scenario workflow.export-pdf-signature \
  --scenario workflow.stop-active-run \
  --scenario workflow.pdf-chat-selection-stream-reload \
  --scenario adversarial.mobile-keyboard-controls
if [[ $2 == --allow-writes ]]; then check_backend; fi
