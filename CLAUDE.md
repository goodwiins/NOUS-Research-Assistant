# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Where the rules live

Rules live in `AGENTS.md` files plus `docs/engineering/`, and this file is the map. Read the closest contract before editing.

Claude Code skips `AGENTS.md` files in a repo that has a `CLAUDE.md`, so the root contract and the task routing table are imported here:

@AGENTS.md
@CONTEXT.md

- Root `AGENTS.md` → `docs/engineering/README.md`, then `{backend,frontend,testing,api-contracts,gotchas}.md`. Each rule there names the test or CI gate that enforces it.
- Most top-level directories have their own `AGENTS.md` (`backend/`, `frontend/`, `tests/`, `docs/`, `src/`, ...; not `terminal/` or `packages/`). Each has a one-line `CLAUDE.md` beside it that imports it, so Claude Code loads it when you first read a file in that directory. Codex loads only those between the root and the folder it was started in, so there read the nearest one before editing. It adds to the root file and never overrides it.
- "NOUS loop" / "self-improvement tick" requests: read `docs/engineering/nous-loop.md` completely first. It is the canonical workflow, with its own evidence, review and terminal-outcome (`merged` / `ready-for-human` / `dry`) gates.
- `docs/plans/`, `docs/audits/`, `docs/archive/` and `evals/baselines/` are dated records, not live contracts. Don't edit history to match new code; add a dated amendment.
- Some READMEs are stale and may still describe removed systems such as Qdrant. Check the code before trusting one.

## Repo shape

pnpm monorepo (Node 24, `pnpm@10.18.2`, one root `pnpm-lock.yaml`; no `npm` fallbacks) plus a Python backend.

- `backend/` — FastAPI + LangGraph. Entry `backend/src/main.py`, agent graph in `backend/src/services/agent/`, Alembic in `backend/alembic/`, committed OpenAPI snapshot `backend/openapi.json`.
- `frontend/` — Next.js app (App Router under `frontend/app` and `frontend/src`), Vitest unit tests, Playwright E2E.
- `terminal/` and `./nous` — terminal client. `./nous` talks to the live backend by default; set `NOUS_API_URL` to use a local one.
- `packages/chat-runtime/` — shared chat runtime workspace package. `packages/harness-bridge/` — local Codex pairing and scoped MCP (`docs/engineering/harness-bridge.md`).
- `evals/` — agent eval harness and recorded baselines. `tests/` — root cross-system suites, Playwright, k6 load tests. `backend/tests/` — backend tests.
- `src/trigger/` — Trigger.dev jobs. The root `trigger.config.ts` (`dirs: ["./src/trigger"]`) loads this tree. Tasks are deployed by hand from the repo root with `pnpm trigger:deploy`; no CI workflow deploys them. `frontend/trigger.config.ts` is an identical copy that loads only `frontend/src/trigger/example.ts` when run from `frontend/`; see `src/AGENTS.md`.
- `deployment/nous-home/` — the live backend's deploy and backup scripts. `.github/workflows/` — CI. `infrastructure/` — Helm, Argo CD and Terraform for retired clusters.

## Commands

Run from the repo root. Use the existing `backend/.venv`; local dev does not use Docker.

```sh
# Before pushing: every blocking CI gate against the base branch (add --frontend for the pnpm gates)
scripts/ci/run_local_ci.sh [--base origin/develop] [--skip-tests] [--frontend]

# Backend
ruff check backend/src                                  # F821/F823 are blocking repo-wide
pytest -q backend/tests/unit/architecture backend/tests/unit/api
pytest -q backend/tests/unit/services/threads backend/tests/api/threads
pytest -q backend/tests/unit/path/to/test_x.py -k name  # single test
python scripts/ci/generate_openapi.py --check           # OpenAPI drift (offline, in-memory SQLite)
(cd backend && python ../scripts/ci/check_alembic.py)   # single head + revision-id length
make docs-lint                                          # directory README/doc.md lint

# Frontend
pnpm install --frozen-lockfile
pnpm --dir frontend dev:offline                         # `dev` wraps `infisical run`; needs Infisical
pnpm --dir frontend lint | type-check | test
pnpm --dir frontend exec vitest run path/to/file.test.ts  # single test
pnpm --dir frontend lint:changed                        # blocking ratchet; needs an ESLint JSON report, so use run_local_ci.sh --frontend
pnpm --dir frontend quality:exclusions
pnpm --dir frontend generate:api-types                  # rebuild src/types/generated/api.d.ts
pnpm --dir tests/e2e exec playwright test --project=chromium   # browser + running app required
```

- `pytest -q backend/...` picks up `backend/pytest.ini`, which uses `--strict-markers`, so use the registered markers (`unit`, `integration`, `e2e`, `regression`, ...).
- Lint with CI's pinned versions: `ruff==0.15.15 black==26.5.1 isort==5.13.2 mypy==1.7.1`. `backend/requirements.dev.txt` pins newer ones, whose results differ from CI. The header of `run_local_ci.sh` has the full `pip install` line.
- CI's Lint Backend gate is ruff, black and isort on changed files, plus mypy on added files only. Full-tree black, isort, mypy and frontend lint are advisory.
- Don't trust the root `Makefile` for verification. Its `test`/`lint`/`shell` targets `exec` into docker-compose containers, and `validate` points at a missing path (the script is in `backend/scripts/validation/`). `backend/Makefile` runs pytest directly.
- Report a check that needs unavailable services (DB, browser, credentials) as `NOT RUN`, never as passing.
- Don't run `tests/load/run-shared-dev-max.sh --full` without explicit authorization. It is disruptive.

## Architecture (big picture)

**Request path.** Web app and CLI call the same FastAPI API. Who commits depends on the area, and `get_db` never does. Details: `docs/engineering/backend.md`.
- **Default:** the router delegates the transaction to a service and makes no `commit`/`rollback`/`flush`/`refresh` call. Some unguarded routers, such as `src/api/research/projects.py`, still commit inline.
- **Workspace/thread API:** the route handler owns the request's single commit. A `backend/src/api/threads/workspace_routes/*` handler calls `await db.commit()` at most once, at the end of a write; the `backend/src/services/threads/*` leaf services only flush.
- **Exception:** `ChatService` commits in the functions in `CHAT_SERVICE_COMMIT_ALLOWLIST`, such as `create_message_standalone`. A handler that delegates its write to one of them must not commit too.
- **Missing commit:** a write handler that leaves out its commit returns 2xx and is rolled back. `test_workspace_boundaries.py` checks only for at least one commit per module, so it does not catch this.
- **Agent API** (`backend/src/api/agent`): routers never commit, open sessions, or query thread/workspace columns; services own that. Recorded exceptions are allowlisted.
- **Access:** all workspace scope and access checks go through `workspace_access.py`.
- `backend/tests/unit/architecture/` enforces these boundaries, plus the ones for integrations, artifacts, harness and document files. Run it after touching a router or service.

**Agent.** The LangGraph graph is built in `services/agent/_builders.py` (`graph.py` is the re-export facade; `backend/langgraph.json` points at `create_graph`). Flow: `preprocessing_node` (RAG + intent + memory recall in parallel) → research/writing/data subgraphs (`subgraphs/`, each with its own planner, compactor and reflection gate) or the main `planner → llm ⇄ tool` loop (capped by `MAX_TOOL_LOOPS`; each subgraph sets its own cap) → reflection gate → `memory_save_node`.
- Tools tagged `ToolPolicyTag.DESTRUCTIVE` in `tools.py` (creating projects, notes and drafts, ingesting papers, running code, forgetting memory) hit `interrupt_node`, a human-in-the-loop pause persisted in the Postgres checkpoint. The client resumes it via `/api/v1/agent/confirm/{job_id}`.
- Runs are durable. `agent_submission_service` commits the message, `agent_runs` row and outbox record in one transaction. `run_event_store` is the append-only event ledger that SSE streams replay from. `agent_run_service` owns the run-status projection.
- Tools carry only scalar ids (`user_id`/`organization_id`/`thread_id`) in the graph config. `tool_session.py` opens a fresh session and re-loads the user org-scoped per call. Never put the request session or ORM user into the config.

**Tenancy.** Two different scopes; mixing them up is a security bug.
- Workspaces, conversations and threads are membership-based (public / member / owner). Soft-delete does not cascade, so every child getter re-checks all ancestors' `is_deleted`.
- Documents, content-hash dedup and search suggestions are organization-scoped. Every such query must filter `organization_id`.
- Project (Collection) ownership is `Workspace.owner_id`; Collection has no `owner_id`. Agent tools must verify project ownership before using a client-supplied `project_id`.

**API contract pipeline.** FastAPI/Pydantic is the source of truth. `generate_openapi.py` produces `backend/openapi.json`, then `generate:api-types` produces `frontend/src/types/generated/api.d.ts`. Never hand-edit either. A schema change and both regenerated files land in the same PR. `oasdiff` blocks ERR-level breaking changes unless the PR carries the `api-breaking-approved` label. In the frontend, alias generated shapes on touch (`types/api/workspace-contract.ts` is the example); don't re-type them or cast with `as unknown as`.

**Frontend state.** One cache owner per server entity. TanStack Query owns request-backed data. The sanctioned exceptions are the chat Zustand store, for the chat transcript, and `authStore`, for the session and the `/auth/me` profile.
- Import only from `@/store/chat-store`, never from `store/chat/*`.
- The backend is the sole persisted-chat writer, so hooks must not add a second create-message call. Terminal reconciliation belongs to `chat-store`'s `refreshMessages`.
- `app/(dashboard)/chat/page.tsx` is a composition root: no service imports, no business logic.
- Ratchets (`frontend/quality-baseline.json`, tsconfig exclusions) only move stricter, in the PR that earns the move. Exception: a PR may raise a `bundle` ceiling it needs, with the reason in its description.

**Retrieval and data.** The live stack is self-contained: PostgreSQL 17 with pgvector, Redis (cache and Celery broker), Neo4j (knowledge graph) and SeaweedFS (S3-compatible document storage).
- Retrieval uses PostgreSQL full-text search. `DOCUMENT_EMBEDDINGS_ENABLED` and `SEMANTIC_SEARCH_ENABLED` add pgvector semantic search; both default to off in code and are on in `.env.nous-home.example`.
- Knowledge-base reads in `services/do_kb/retrieval.py` are dormant. They use Bedrock only when `BEDROCK_KB_ID` is set and DigitalOcean only when `DO_KB_ENABLED` is on; the live stack uses neither. Qdrant is removed.
- The agent checkpointer URL must be `postgresql://` (psycopg v3), not `postgresql+asyncpg://`.

**Deploy.** The backend runs on the owner's Mac mini as the Compose project `nous-home`. `deployment/nous-home/` deploys the newest `develop` commit whose Test Pipeline passed, so a merge to `develop` can go live without another step; CI itself does not deploy. The frontend deploys separately via Vercel.
- Never point the live stack at AWS or DigitalOcean. The AWS account is suspended, and `deploy.sh` rejects a compose config that contains those endpoints.
- The Terraform, Helm, Argo CD and Kubernetes files, including every `values-*.yaml`, describe no live system. A setting there says nothing about what production does.
- Details: `deployment/nous-home/README.md` and `docs/engineering/gotchas.md`.

## Non-obvious rules worth repeating

- Public HTTP errors use stable safe messages, never raw exception text. Sort/filter identifiers come from validated enums (`src/shared/enums.py`), never interpolated into SQL.
- Count queries must apply the same filters as the result query (shared `_apply_*_filters` helpers), or `total` and `has_more` drift.
- Every `AIMessage` with `tool_calls` needs matching `ToolMessage`s. `_sanitize_messages` inserts `{"status": "skipped"}` placeholders after cancellations.
- Keep compatibility exports (e.g. `backend/src/api/threads/workspaces.py`) until every caller has migrated. Removing one is its own deliberate change.
