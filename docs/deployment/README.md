# Deployment references

Deployment designs and recorded release procedures. The live target is AWS EKS. The older Docker, CI and DigitalOcean-era guides were moved to the [archived deployment guides](../archive/deployment/README.md) on 2026-11-29. For the current target and rollout boundaries start with the AWS overview and the Helm chart contract.

[Documentation home](../README.md) · [Current engineering contracts](../engineering/README.md)

## Current

| File | Subject |
| --- | --- |
| [aws-overview.md](aws-overview.md) | Live AWS dev deployment: Argo CD applications, release flow, migration wave order, rollback |
| [Chart contract](../../infrastructure/helm/knowledge-graph-analytics/README.md) | Secrets, database migrations, values files |
| [CI and release workflows](../../.github/workflows/README.md) | Release Gate, `release-dev.yml`, workflow table |
| [AWS on-call commands](../operations/aws-on-call.md) | Read-only first-response commands |
| [Terraform](../../infrastructure/terraform/README.md) | AWS resources (EKS, RDS, ECR, ACM, OIDC, backup) |

## Dated records (not rewritten)

| File | Subject |
| --- | --- |
| [2026-09-17-chat-audit-release.md](2026-09-17-chat-audit-release.md) | Chat audit release preparation, 2026-09-17 |
| [2026-10-01-deployment-consistency-repair.md](2026-10-01-deployment-consistency-repair.md) | Deployment consistency repair, 2026-10-01 |

## Historical guides (bannered, kept for reference)

These were written for earlier deployment generations. Each file starts with a status banner and the text is otherwise unedited. They stay in `docs/deployment/` because backend tests (`backend/tests/unit/scripts/test_backup_and_restore_restore.py`) read them.

| File | Subject |
| --- | --- |
| [PRODUCTION_DEPLOYMENT_GUIDE.md](PRODUCTION_DEPLOYMENT_GUIDE.md) | Production Deployment Guide |
| [RUNBOOKS.md](RUNBOOKS.md) | Runbooks |
