# Archived operations guides

Operations runbooks, performance guides and the monitoring and observability collections retired from [`docs/operations/`](../../operations/README.md) on 2026-11-29. They were written for the Docker Compose stack, with Qdrant, an `npm` frontend build and `cd RAG_system` paths, and their status banners already mark them as historical, superseded or design records. Their text is preserved unchanged as history. Do not follow their commands; use the [AWS on-call commands](../../operations/aws-on-call.md), the [current operations index](../../operations/README.md) and the [current engineering contracts](../../engineering/README.md).

[Archive home](../README.md) · [Documentation home](../../README.md)

## Documents

| File | Subject | Why archived |
| --- | --- | --- |
| [OPERATIONS_RUNBOOK.md](OPERATIONS_RUNBOOK.md) | Operations runbook (operations copy) | Bannered superseded; restarts `qdrant` with `docker-compose restart` and lists `/backups/qdrant/` |
| [PERFORMANCE_OPTIMIZATION_GUIDE.md](PERFORMANCE_OPTIMIZATION_GUIDE.md) | Performance optimization implementation guide | Uses `npm run build` and `npm ci`; the frontend uses `pnpm` |

## Collections

| Collection | Subject | Why archived |
| --- | --- | --- |
| [Monitoring](monitoring/README.md) | Seven Prometheus, alerting and troubleshooting guides for the knowledge graph analytics dashboard | `RUN_MONITORING.md` uses `cd RAG_system`, `npm install` and `npm run dev`; every file carries a historical banner |
| [Observability](observability/README.md) | Five observability architecture, deployment and runbook guides | `observability-deployment-guide.md` sets `QDRANT_API_KEY` and starts Qdrant with `docker-compose up -d postgres redis neo4j qdrant` |
