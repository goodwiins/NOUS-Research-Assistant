# GitHub Actions secrets

Which repository secrets the workflows read.
Checked against `.github/workflows/*.yml` on 2026-10-17. There are no
`staging` or `production` GitHub Environments in use: no workflow declares an
`environment:`, and the earlier `STAGING_SSH_KEY`, `STAGING_HOST`,
`STAGING_USER`, `STAGING_DEPLOY_PATH`, `STAGING_API_URL` and Docker Hub secrets
are not referenced by any workflow. No workflow deploys the backend; see
[workflows/README.md](workflows/README.md).

Set secrets under **Settings -> Secrets and variables -> Actions**. Never paste
a secret value into an issue, PR, log or document. Which secrets are actually
set in the repository is **not verified** from files; only code that reads them
is.

## Secrets read by workflows

| Secret | Workflow | Purpose |
| --- | --- | --- |
| `SUPABASE_DB_URL` | `supabase-migrations.yml` | Connection string for `supabase db push` against the hosted Supabase project. |
| `OPENCODE_API_KEY` | `opencode.yml` | Key for the `/oc` and `/opencode` comment bot, restricted to owner, member and collaborator comments. |
| `CODECOV_TOKEN` | `test-pipeline.yml` | Coverage upload. |
| `LANGSMITH_API_KEY`, `AZURE_OPENAI_*`, `EVAL_DATABASE_URL`, `EVAL_NEO4J_*`, `EVAL_REDIS_URL` | `agent-eval.yml` | Weekly agent regression eval. It runs on a `[self-hosted, linux]` runner; see [../infrastructure/runner/README.md](../infrastructure/runner/README.md) for the unverified runner status. |

No workflow reads `INFISICAL_CLIENT_ID` or `INFISICAL_CLIENT_SECRET` since
`trigger-deploy.yml` was retired, so the owner may delete them from the
repository settings.

## AWS access

No workflow uses AWS. `docker-build.yml` used to assume the IAM role
`nous-github-ecr-push` through GitHub OIDC to push images to ECR; it was
removed with `release-dev.yml` and `verify-dev-health.yml` when the AWS account
was suspended (GOO-1044). The owner may delete the `RELEASE_PR_TOKEN` secret
and the `DEV_API_HEALTH_URL` variable from the repository settings.

## Not secrets

The frontend deploys through Vercel; its environment is configured there, not
in GitHub. Application runtime secrets (database, Redis, Supabase, LangSmith)
live in Infisical and AWS Secrets Manager, not GitHub; see
[../docs/infrastructure/infisical-setup.md](../docs/infrastructure/infisical-setup.md).
The `secret-scan.yml` workflow (gitleaks) needs no secret.

## Repository settings

Keep **Release Gate** required on `develop`; see
[workflows/README.md](workflows/README.md).
