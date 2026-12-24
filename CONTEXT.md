# Where to go

Find your task, open what its row names, and stop there. Open more only when
one of those files sends you on. The folder's own `AGENTS.md` always applies.

| If you are changing | Open | Then check with |
|---|---|---|
| The agent: graph, tools, approvals, runs, stream events | [`backend/src/services/agent/AGENTS.md`](backend/src/services/agent/AGENTS.md) | the tests its cards name |
| Other backend routes, services or queries | [`backend/AGENTS.md`](backend/AGENTS.md), [`backend.md`](docs/engineering/backend.md) | `pytest -q backend/tests/unit/architecture backend/tests/unit/api` |
| Who can see what (tenant scope) | [`gotchas.md`](docs/engineering/gotchas.md) "Tenant scope", [`data-isolation-matrix.md`](docs/engineering/data-isolation-matrix.md) | the test behind the matrix row |
| Tables or migrations | [`gotchas.md`](docs/engineering/gotchas.md) "Database & environment" | `(cd backend && python ../scripts/ci/check_alembic.py)` |
| A request or response shape | [`api-contracts.md`](docs/engineering/api-contracts.md) | `python scripts/ci/generate_openapi.py --check` |
| The web app | [`frontend/AGENTS.md`](frontend/AGENTS.md), [`frontend.md`](docs/engineering/frontend.md) | `pnpm --dir frontend type-check`, then the nearest `vitest` file |
| The terminal client | [`terminal/README.md`](terminal/README.md) | the commands in that README |
| The local Codex bridge | [`packages/harness-bridge/README.md`](packages/harness-bridge/README.md), [`harness-bridge.md`](docs/engineering/harness-bridge.md) | `pnpm --filter @nous/harness-bridge test` |
| Scheduled jobs in `src/trigger/` | [`src/AGENTS.md`](src/AGENTS.md) | the commands in that file |
| Deployment of the live backend | [`deployment/nous-home/README.md`](deployment/nous-home/README.md) | `python3 -m pytest tests/unit/scripts/test_nous_home_*.py --confcutdir=tests/unit/scripts`. The README's own commands act on the live machine: do not run them as a check |
| Tests or CI | [`testing.md`](docs/engineering/testing.md) | `scripts/ci/run_local_ci.sh` |
| Documentation | [`docs/AGENTS.md`](docs/AGENTS.md) | `make docs-lint` |

- **Finding a file:** the [code maps](docs/CODEMAPS/README.md).
- **Repository layout, commands and architecture:** [`CLAUDE.md`](CLAUDE.md).
  It applies to every agent, not only Claude.
- **`docs/plans/`, `docs/audits/` and `docs/archive/`** are dated records. Skip
  them unless your task is about one.
