# CI workflows

CI tests and gates changes; it does not deploy the backend. The AWS dev stack
was retired after its account was suspended, and NOUS now runs on the owner's
Mac (GOO-1044). `release-dev.yml`, `docker-build.yml` and
`verify-dev-health.yml`, which built images for ECR, proposed
`values-aws.yaml` promotions and polled the AWS dev health endpoint, were
removed with it.

`develop` requires **Release Gate** from GitHub Actions and **Require branches
to be up to date before merging**.

## Workflow responsibilities

| Workflow | Trigger | Responsibility |
| --- | --- | --- |
| `test-pipeline.yml` | Push, pull request, or manual dispatch | Select affected PR checks; run full CI on protected-branch pushes and manual runs; publish the exact `Release Gate` result. |
| [nous-post-deploy.yml](nous-post-deploy.yml) | Successful `nous-home/deploy` status or manual dispatch on `develop` | Run the [live QA suite](../../tests/e2e/qa/README.md#post-deployment-checks) against the reported commit. This runs after deployment, outside Release Gate. |
| `helm-validate.yml` | Push and pull request | Validate the Helm chart and environment values. |
| `daily-brief-e2e.yml` | Pull request touching research-engine frontend or backend code, or manual dispatch | Run the Daily Research Brief browser lifecycle (`frontend/playwright.daily-brief.config.ts`) against the `create_e2e_app` fixture backend and a PostgreSQL service. Not a required check (GOO-806): it is outside `test-pipeline.yml`, the CI planner and the Release Gate. |
| `workflow-lint.yml` | Workflow changes | Run `actionlint` across all workflows. |
| `supabase-migrations.yml` | Push to `develop` touching `supabase/migrations/`, or manual dispatch | Apply pending Supabase migrations to the hosted project with `supabase db push` (repository secret `SUPABASE_DB_URL`; the job runs only on `develop`). |
| `agent-eval.yml` | Weekly schedule (Monday 06:00 UTC) or manual dispatch | LangSmith golden-set regression sweep against the compiled agent graph, run with the live dev KB flag (`DO_KB_ENABLED=false`); it records the rerun count in the job summary. Runs on a GitHub-hosted runner (`ubuntu-latest`) with Redis as a service container. |
| `opencode.yml` | `/oc` or `/opencode` issue or review comments from an owner, member or collaborator | Runs the opencode assistant; uses `OPENCODE_API_KEY`. |
| `secret-scan.yml` | Pull request or push on `main`/`develop`, or manual dispatch | Gitleaks scan of the repository history. |

The frontend deploys separately through Vercel. Its draft claims/release
controls discover available operations from the deployed backend schema and
stay unavailable until the required operations exist.

See also [the secrets reference](../SECRETS_SETUP.md).

The retired manual staging/production deploy paths and duplicate deployment
workflow tree have been removed. Trigger.dev tasks are deployed by hand with
`pnpm trigger:deploy`, outside CI.

## Change-based PR checks

Test Pipeline always runs and publishes **Release Gate**, including for
documentation-only PRs. `CI Plan` reads the complete PR diff against the merge
base of the live target branch. It includes deleted paths and both sides of a
rename. Check selection depends on affected files, never the number of changed
lines: a one-line dependency or workflow change still gets full CI.

| PR profile | Changes | Blocking checks |
| --- | --- | --- |
| Documentation | Allowlisted root and directory docs, Markdown under `docs/`, and Claude command instructions | Directory-doc lint, script/NOUS contracts, CI selection and Release Gate regressions |
| Frontend | Frontend files without shared dependency/build changes | Lightweight checks, frontend lint/types, frontend/terminal/harness tests, E2E smoke |
| Backend | Backend files without shared dependency/build changes | Lightweight checks, backend lint, migration and OpenAPI contracts, security, unit/golden/integration/resilience tests, E2E smoke |
| Full | Mixed frontend/backend changes, generated API contract artifacts, CI/scripts, shared dependencies/build files, infrastructure, unknown paths, or an empty diff | Lightweight checks and every existing blocking job |

Markdown under `backend/src/` or `frontend/src/` is runtime content and stays in
its code profile. The [supported agent workflows guide](../../docs/operations/agent-supported-workflows.md)
also uses the backend profile because backend tests validate its limits and
relative links. Combining that guide with frontend changes selects full CI.

Every push to `develop`/`main` and every manual dispatch also uses full CI.
The optimization currently applies to PRs only.

Release Gate requires exact success from CI Plan, Lightweight Checks, and all
selected jobs. Only explicitly unselected jobs may be skipped; their summary
rows say **not selected**. Missing results, failures, cancellations, unknown
profiles/dependencies, and inconsistent plan outputs block the gate. The branch
rule still requires Release Gate and an up-to-date branch.

Run the selection and gate regressions without backend services:

```bash
python3 -m pytest backend/tests/unit/ci/test_ci_scope.py \
  backend/tests/unit/ci/test_release_gate.py \
  --noconftest -c /dev/null -q -p no:cacheprovider --no-cov
```

## Local validation

Run the same workflow validator used in CI:

```bash
actionlint
```

For chart or values changes, lint and render each
real base-plus-environment combination. The base values file is intentionally
incomplete and does not lint on its own.

```bash
chart=infrastructure/helm/knowledge-graph-analytics
for env in dev staging production aws; do
  helm lint "$chart" -f "$chart/values.yaml" -f "$chart/values-$env.yaml"
  helm template rag "$chart" \
    -f "$chart/values.yaml" -f "$chart/values-$env.yaml" >/dev/null
done
bash "$chart/tests/backend_image_digest_render_test.sh"
python3 "$chart/tests/deployment_consistency_render_test.py"
```
