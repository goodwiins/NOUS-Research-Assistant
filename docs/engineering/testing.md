# Testing standards

## Layout

- `backend/tests/unit/` — fast, isolated unit tests.
- `backend/tests/unit/ci/` — contract tests for the CI toolchain/quality
  gates themselves (Node/pnpm versions, changed-file selection, tsconfig
  exclusion ratchet, OpenAPI generation, workflow escape comments).
- `backend/tests/unit/architecture/` — structural regression guards over
  the codebase's own module boundaries (`test_workspace_boundaries.py`,
  `test_maintenance_contracts.py`).
- `backend/tests/unit/services/threads/` — service-layer behavior
  (authorization, transaction order, response loading) for the workspace
  resource services.
- `backend/tests/api/threads/` — route-level behavior tests (permissions,
  cross-org denial, filter parity) reused rather than duplicated by the
  route-contract characterization tests.
- Frontend: `__tests__/` colocated next to the hook/component/store it
  covers; `frontend/src/test/quality/__tests__/` (ratchet comparator
  tests); `frontend/src/test/architecture/__tests__/` (structural guards);
  `tests/e2e/` (Playwright).

## Moving a quality floor

Ratchets (`frontend/quality-baseline.json`, Ruff `F821`/`F823`, the
tsconfig exclusion list) only ever move in the stricter direction, and only
as an explicit, reviewed edit landing in the same PR that earns it — never
as a side effect of a passing run. The one exception is the bundle budget
(`bundle` in `frontend/quality-baseline.json`): features legitimately add
code, so a PR may raise a ceiling it needs, with the reason in its
description. See the Ratchets section of [frontend.md](frontend.md).

1. Run the ratchet's own measuring command (see the Ratchets section of
   [backend.md](backend.md) or [frontend.md](frontend.md)).
2. Edit the committed baseline (`frontend/quality-baseline.json`, or the
   ratchet's stated location) to the new value — never to a number the
   current tree doesn't already satisfy.
3. Commit the baseline edit together with the change that earned it. Don't
   fold an unrelated floor-move into an unrelated PR.

A ratchet moving that you can't explain in the PR description is a
regression, not progress — treat it as a bug in the change, not a lucky
baseline update.

## Mutation verification (race / idempotency tests)

A test that asserts a race guard or an idempotency guard must be proven to
fail when the guard is removed — a test that can't be observed to fail
isn't exercising the guard, whatever it claims to assert. Procedure (see the
[chat store/hooks examples](../testing/chat-mutation-checks.md) and the
[durable operation examples](../testing/agent-orchestration-mutation-checks.md)):

1. Temporarily disable the guard in source (comment out the check, or
   neutralize the condition it depends on).
2. Run the named focused test and confirm it fails — and read the failure
   message; it should name the actual defect the guard prevents, not a
   generic mismatch.
3. Restore the guard exactly; confirm `git diff` on the source file is
   empty.
4. Rerun the focused test and confirm it passes again.

Do this once per guard whenever you add or change a race/idempotency test,
and record the guard's file:line plus the exact focused command — in the
test file itself, or in an adjacent doc like
`docs/testing/chat-mutation-checks.md` — so the next person doesn't have to
rediscover which line the test is actually protecting.

## Commands

```sh
(cd backend && pytest tests/ --cov=src)   # full backend suite with coverage; run from backend/
pytest -q backend/tests/unit/ci backend/tests/unit/architecture
pytest -q backend/tests/unit/api backend/tests/api/threads
pytest -q backend/tests/unit/services/threads
pnpm --dir frontend test
pnpm --dir tests/e2e exec playwright test --project=chromium
make docs-snippets   # or: python3 scripts/docs/check_doc_snippets.py [--strict] [PATH ...]
```

`make docs-snippets` is a report-only syntax check of the `python` and
`bash`/`sh`/`shell` blocks in the living docs (`README.md`, `docs/guides/`,
`docs/api/`, `docs/engineering/`); a block whose info string carries `notest`
is skipped. In CI it is the `Doc snippet syntax (report-only)` step of the
`lightweight-checks` job in `.github/workflows/test-pipeline.yml`: on pull
requests it checks only the changed Markdown files (listed with
`scripts/ci/changed_source_files.py --kind markdown`), on pushes it checks all
in-scope docs, and it writes its output to the job summary. It is report-only
there too: no `--strict`, and the step never fails the job.

`backend/pytest.ini` applies to every `pytest ... backend/...` run. It sets
`--strict-markers`, so use only registered markers (`unit`, `integration`,
`e2e`, `slow`, `resilience`, `regression`, `smoke`, ...). Three markers need LLM
credentials and are not part of a default local run: `golden` (local golden-case
agent regression), `langsmith` (LangSmith dataset evaluation) and `eval` (slow
agent benchmarks).

## CI job map

`.github/workflows/test-pipeline.yml` ("Test Pipeline") runs on pushes and PRs
to `main` and `develop`, and on manual dispatch. The ids below are the job ids in
the file; `test-summary` ("Release Gate") runs `scripts/ci/assert_required_jobs.py`
over the others.

| Job id | Display name | Covers |
| --- | --- | --- |
| `ci-plan` | CI Plan | Chooses the CI profile that decides which jobs are required. |
| `lightweight-checks` | Lightweight Checks | Directory docs lint, doc snippet syntax check (report-only), feature-map upkeep, script/NOUS instruction contracts, CI selection regressions. |
| `lint-backend` | Lint Backend | ruff (blocking), black, isort and mypy on changed files; directory docs lint. |
| `lint-frontend` | Lint Frontend | Type check and the frontend quality ratchet; full lint is advisory. |
| `migration-check` | Alembic Migration Check | Alembic head and migration checks. |
| `openapi-contract` | OpenAPI Contract Ratchet | `backend/openapi.json` drift and breaking-change checks. |
| `unit-tests` | Unit Tests | Backend unit suite without the `requires_postgres` tests; those run in the PostgreSQL lane of the integration job. Installs `redis-server` (packaged service disabled) so the isolated-Redis admission tests run instead of skipping. |
| `golden-replay` | Golden Replay | Deterministic graph replay and [Luna routing checks](../../backend/tests/eval/README.md), no credentials. |
| `integration-tests` | Integration Tests (sharded) | Backend integration tests. |
| `resilience-tests` | Resilience Tests | Retry, circuit-breaker and bulkhead tests. |
| `frontend-tests` | Frontend Tests | Vitest suite. On PRs only, also the credential-free Playwright configs in [Pull-request browser checks](#pull-request-browser-checks). |
| `security-scan` | Security Scan | Bandit on `backend/src` and `safety` on `backend/requirements-cpu-lock.txt`. |
| `e2e-tests` | E2E Tests | `tests/e2e` Playwright tests on the docker stack (backend, frontend, GoTrue, seeded users). PRs run only the `@smoke` tests of the `chromium` project; pushes run the whole `chromium` project. Before the tests, checks the frontend image against the bundle budget. |
| `test-summary` | Release Gate | Requires the selected jobs to pass and validates every skip. |

Every `continue-on-error: true` and `|| true` in `test-pipeline.yml` must carry
a same-line or directly-preceding comment that says why the failure may be
ignored. `backend/tests/unit/ci/test_workflow_escape_comments.py` enforces this.

`.github/workflows/agent-eval.yml` ("Agent Regression Eval") is separate: a
weekly (Monday 06:00 UTC) and manually dispatched LangSmith golden-set sweep on a
GitHub-hosted runner (`ubuntu-latest`), using the credentials the `golden`, `langsmith` and `eval`
markers need. The recorded agent-flow harness is described in
[`evals/README.md`](../../evals/README.md).

## Pull-request browser checks

The `frontend-tests` step "Run credential-free chat, artifact and accessibility
browser checks" runs only on pull requests. Each command runs from `frontend/`
without credentials. A config either starts `next dev` with stub env
(`NEXT_PUBLIC_VISUAL_TEST_FIXTURES=1`, a fake Supabase URL and anon key) and
fulfils API calls with `page.route`, or serves its fixture through routes only.

| Config | Covers |
| --- | --- |
| `playwright.replay-privacy.config.ts` | Sentry replay payload keeps tokens, link targets and artifact iframes out. |
| `playwright.replay-router.config.ts` | Replay guard and URL strip against the real Next router. |
| `playwright.chat-mobile-controls.config.ts --project=chromium-375` | Chat header controls at a 375px viewport. |
| `playwright.artifact-isolation.config.ts` | Sandboxed artifact HTML, CSP `img-src` and CSP `connect-src`. |
| `playwright.artifact-sharing.config.ts` | Artifact share dialog, revocation and pinned PDF bytes under the parent CSP. |
| `playwright.response-layout.config.ts --ignore-snapshots` | Layout and axe scan of the chat response renderer at 4 viewports. The committed screenshot baselines (generated on macOS) are not compared. |
| `playwright.a11y-smoke.config.ts` | axe scan (WCAG 2.0/2.1 A and AA) of `/login`; fails on any serious or critical violation. |

Reproduce a command as the PR lane runs it, without retries. In CI,
`playwright.response-layout.config.ts` and
`playwright.chat-mobile-controls.config.ts` allow 1 retry; the other configs
allow none. Keep no `.env`, `.env.local` or `.env.development.local` in
`frontend/` and export no credentials:

```sh
cd frontend
CI=true pnpm exec playwright test --config=playwright.a11y-smoke.config.ts --retries=0
```

These spec groups stay out of the PR lane:

- Live keys or a live deployment: `nous-flows/chat-terminal-reconciliation.spec.ts`,
  `nous-flows/research-journey.live.spec.ts`, `agent-qa/live-agent-qa*.spec.ts`,
  and `smoke/agent-chat-smoke.spec.ts`. Each self-skips when its credentials
  are absent.
- Local backend services: `research-engine/daily-research-brief.spec.ts`
  runs in its own [Daily Research Brief browser lifecycle](#daily-research-brief-browser-lifecycle)
  workflow. It requires a disposable PostgreSQL database in
  `ORCHESTRATION_TEST_DATABASE_URL` and starts a local FastAPI fixture.
  The Playwright config pins the test cookie name used after login.
  Missing prerequisites fail the suite.
- Seeded backend stack: `nous-flows/nous-critical-flows.spec.ts` and the
  `tests/e2e` `accessibility` project log in as seeded users.
- Separate mock proxy: `nous-flows/research-project-identity.spec.ts` needs
  `mock-project-identity-harness.mjs` running beside the app.
- Legacy `frontend/playwright.config.ts` suites (`accessibility/*`,
  `user-workflows/*`, `cross-browser/*`, `error-handling/*`, `monitoring/*`,
  `multimodal/*`, `realtime/*`, visual regression): they need global setup,
  login and routes that the stub environment does not serve.
- Failed the local proof: `playwright.agent-citations.config.ts` fails every
  run because its routes do not stub
  `/api/v2/conversations/{id}/threads`, so the chat drops the conversation.
  `playwright.pdf-preview.config.ts` (`channel: 'chromium'`) crashes Chromium
  between tests on macOS.

A spec joins the PR lane only after the same local proof: its command passes 5
separate runs with `--retries=0` and 0 failures, and the only skips come from
the spec's own `test.skip`.

## Daily Research Brief browser lifecycle

`frontend/playwright.daily-brief.config.ts` runs only
`frontend/e2e/research-engine/daily-research-brief.spec.ts` on Chromium. It
starts Next with `dev:offline` on its own port (`DAILY_BRIEF_NEXT_PORT`,
default 3110, `reuseExistingServer: false`); the spec starts the
`create_e2e_app` fixture backend with the repository's `.venv` Python on
`DAILY_BRIEF_E2E_PORT` (default 8765). The fixture uses the real research
routers on a throwaway PostgreSQL schema with controlled connectors and model,
and signs in the `@example.test` owner, supervisor and intruder users. Each
scenario opens its seeded project from `/projects`, saves the brief in the
`?tab=workflow` tab, has the supervisor approve the protocol draft in a second
browser context, and starts the run.

`.github/workflows/daily-brief-e2e.yml` runs it on pull requests that touch
research-engine frontend or backend code. It is not a required check
(GOO-806) and is not part of `test-pipeline.yml`, the CI planner or the
Release Gate. The app typecheck excludes browser specs. The workflow checks
both the spec and its Playwright config before installing Chromium. Run the
same check from the repository root with the workspace dependencies installed.

```sh
pnpm --dir frontend type-check --project tsconfig.daily-brief.json
```

Run the browser lifecycle against a disposable PostgreSQL database.

```sh
cd frontend
ORCHESTRATION_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/daily_brief_e2e \
DAILY_RESEARCH_BRIEF_ENABLED=true CI=true \
pnpm exec playwright test --config=playwright.daily-brief.config.ts --retries=0
```
