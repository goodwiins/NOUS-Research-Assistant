# Engineering standards

What the maintainability PR series actually established (its plan,
`docs/plans/2026-07-15-maintainability-foundation.md`, is no longer in the tree;
it was added in commit `ac946992b`) and enforces today — not aspirational guidance. Each doc
is tight on purpose: rules plus the commands that check them, linked to the
real module names and test files that own each guard. If a rule here isn't
backed by a test, a CI gate, or a pre-commit hook, it doesn't belong here —
file it as a proposal instead.

- **[backend.md](backend.md)** — router/service/transaction boundaries in
  `backend/src/api/threads/workspace_routes/` +
  `backend/src/services/threads/`, the tenant/access-scope funnel, and the
  backend quality ratchets.
- **[frontend.md](frontend.md)** — chat state ownership across
  TanStack Query / Zustand (`@/store/chat-store`) / component state,
  generated vs. hand-authored HTTP types, the frontend quality ratchets, and
  the Node/pnpm toolchain.
- **[testing.md](testing.md)** — test layout, how to move a quality floor,
  and the mutation-verification rule for race/idempotency tests.
- **[data-isolation-matrix.md](data-isolation-matrix.md)** — the
  two-account allow/deny matrix for documents, citations, search, chat and
  exports, row by row, with the test (or open issue) behind each row.
- **[api-contracts.md](api-contracts.md)** — the OpenAPI → generated
  TypeScript pipeline and the adopt-on-touch migration rule.
- **[trigger-credentials.md](trigger-credentials.md)** — Trigger.dev agent
  tickets, service identity, backend scopes, and environment configuration.
- **[agent-approvals.md](agent-approvals.md)** — native approval receipts,
  exact-action claims, client migration, and checkpoint conformance tests.
- **[gotchas.md](gotchas.md)** — operational invariants preserved from the
  retired root `CLAUDE.md` (#1491). Exempt from the enforced-rule bar above:
  these are hard-won environment/API/tenancy facts, not CI-backed rules.
- **[research-protocols.md](research-protocols.md)** — immutable methods versions,
  independent approval, retained decisions, and approved execution plans.
- **[research-project-migration.md](research-project-migration.md)** — canonical
  collection/project identities, access and decision roles, and retained-history
  backfill operations.
- **[paper-discovery.md](paper-discovery.md)** — scholarly-provider selection,
  bounded search behavior and provider configuration.
- **[harness-bridge.md](harness-bridge.md)** — local Codex pairing, scoped MCP,
  artifact publication, recovery and live acceptance prerequisites.
- **[typesafe-routing.md](typesafe-routing.md)** — opt-in routing configuration,
  offline replay, validation gates, and rollback; Azure remains the default.
- **[nous-loop.md](nous-loop.md)** — canonical, cross-runtime workflow for one
  evidence-driven self-improvement tick. Its static contract is enforced by
  `tests/unit/scripts/test_nous_loop_contract.py`; agent pressure tests verify
  the judgment-heavy behavior when the workflow changes.
- **[verification.md](verification.md)** — user-level verification gate:
  feature map, flow checkpoints, QA-runner evidence, and the `nous-loop.md`
  step 7b stop gate. Enforced by `scripts/ci/check_feature_map.py` and
  `tests/unit/scripts/test_nous_verify_contract.py`. Per-feature flow charts
  live in [flows/README.md](flows/README.md).

Future internal workspace packages must be declared with the pnpm
`workspace:` protocol (`"pkg": "workspace:*"`) so installs can never fall
back to the public registry.

## Architecture guards

Static regression tests that fail loudly if a boundary above erodes:

- `backend/tests/unit/architecture/test_workspace_boundaries.py` — each
  workspace route handler owns at most one commit (and each resource module at
  least one), never rolls back/flushes/refreshes, and doesn't reach sideways
  into a sibling resource module; leaf thread services are flush-only; the
  compatibility shim resolves to the composed routers. Route modules may still
  issue read-only `select()`s; that is deliberately not banned.
- `backend/tests/unit/architecture/test_agent_api_boundaries.py` — modules
  under `src/api/agent` never commit/roll back/flush/refresh, open their own
  sessions, or reference thread/workspace columns (scope goes through
  `workspace_access`), and helper modules never import the `execute` router
  module back. It scans each top-level function, class and module-level
  statement (sessions only inside functions and classes), and it catches only
  the `from .execute` and `from src.api.agent.execute` import forms; recorded
  debt lives in a shrink-only allowlist keyed by module, top-level name and
  rule.
- `backend/tests/unit/architecture/test_maintenance_contracts.py` — every
  scope/access getter in `workspace_access.py` requires the caller's
  identity (fails closed).
- `frontend/src/test/architecture/__tests__/maintenanceContracts.test.ts` —
  the chat route imports no API service directly, `chat-store.ts` stays a
  thin facade, and presentation components under `components/chat` don't
  import generated OpenAPI types directly when a domain adapter exists.

## Ownership

See [`.github/CODEOWNERS`](../../.github/CODEOWNERS).

[Back to documentation home](../README.md).
