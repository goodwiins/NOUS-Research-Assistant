# Archived deployment guides

Deployment, Docker, CI and runbook guides retired from [`docs/deployment/`](../../deployment/README.md) on 2026-11-29. They were written for earlier deployment generations (Docker Compose on a single host, DigitalOcean Kubernetes with `doctl`, an `npm` frontend build and a Qdrant vector store). The live target is AWS EKS, the frontend uses `pnpm`, and Qdrant is removed. Their text is preserved unchanged as history. Do not follow their commands; start with the [AWS deployment overview](../../deployment/aws-overview.md) and the [current engineering contracts](../../engineering/README.md).

[Archive home](../README.md) · [Documentation home](../../README.md)

## Documents

| File | Subject | Why archived |
| --- | --- | --- |
| [CI_CD_BEST_PRACTICES.md](CI_CD_BEST_PRACTICES.md) | CI/CD best practices for the RAG system | Starts Qdrant (`qdrant/qdrant:latest` service); predates the current workflows |
| [DEPLOYMENT.md](DEPLOYMENT.md) | Deployment guide for the multimodal RAG system | Uses `npm install` and `npm start`; lists Qdrant among the databases |
| [DEPLOYMENT_GUIDE.md](DEPLOYMENT_GUIDE.md) | Deployment guide (second copy) | Sets `QDRANT_URL=http://host:6333`; written for Docker Compose and DigitalOcean setups |
| [DEPLOYMENT_TRADITIONAL.md](DEPLOYMENT_TRADITIONAL.md) | Traditional deployment without Docker | Sets `QDRANT_URL=http://localhost:6333`; Qdrant is removed |
| [DOCKER_OR_NOT.md](DOCKER_OR_NOT.md) | Docker decision guide | Runs `docker-compose.services-only.yml`, which does not exist; prices a DigitalOcean Droplet |
| [DOCKER_SETUP.md](DOCKER_SETUP.md) | Docker setup | Says production runs on DOKS (DigitalOcean Kubernetes); the live environment is the AWS EKS dev cluster, and the separate production application was retired (see the [AWS deployment overview](../../deployment/aws-overview.md)) |
| [FIX_STARTUP_ISSUES.md](FIX_STARTUP_ISSUES.md) | Fixing startup issues | Removes a `rag_rag_qdrant_data` volume and uses `npm run dev` |
| [OPERATIONS_RUNBOOK.md](OPERATIONS_RUNBOOK.md) | Operations runbook (deployment copy) | Targets DOKS and DO Spaces with `doctl`; calls scripts such as `scripts/restore-all-databases.sh` that do not exist |
| [PACKAGE_MANAGEMENT_FIX.md](PACKAGE_MANAGEMENT_FIX.md) | Package management conflict resolution | Uses `npm` workspaces and `npm run`; the frontend uses `pnpm` |
| [SENTRY_BACKEND_RUNBOOK.md](SENTRY_BACKEND_RUNBOOK.md) | Backend Sentry finish-up plan | Targets the retired DOKS cluster `do-nyc3-rag-system-cluster` with `doctl` |
| [TODO-CI-SETUP.md](TODO-CI-SETUP.md) | CI/CD setup TODO list | Configures `deploy.yml` for DigitalOcean Kubernetes with `DIGITALOCEAN_ACCESS_TOKEN`; `.github/workflows/deploy.yml` does not exist |
| [document_upload_deployment.md](document_upload_deployment.md) | Document upload feature deployment guide | Starts Qdrant (`qdrant/qdrant:v1.3.0` image) and uses `npm install` |
