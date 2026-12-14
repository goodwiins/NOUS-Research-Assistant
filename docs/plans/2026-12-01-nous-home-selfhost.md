# Plan: nous-home — migrate NOUS from AWS us-east-1 to Mac mini

Originally drafted 2026-12-01 as a DigitalOcean staging-mirror sketch; updated 2026-12-08 on PR #2436 for self-hosting NOUS on the Mac mini (`nous-home`). **2026-12-08 update:** The AWS account is no longer active, so the RDS/EKS/S3 rehearsal copy, EKS write-freeze, and 14-day AWS rollback window are superseded by a **fresh Alembic-initialized PostgreSQL 17 database** on the Mac mini, non-AWS secrets sourced read-only from Infisical, Supabase cloud Auth preserved for user accounts, Vercel frontend pointed at the mini via Cloudflare Tunnel, and encrypted off-box `restic` backups.

## 0. Approved Goal & Architectural Decisions

Move the NOUS backend, Celery worker, Celery beat, PostgreSQL, Neo4j, Redis, and S3-compatible object storage from AWS `us-east-1` to the Mac mini (`nous-home`).

1. **Keep Supabase cloud Auth.** Existing users retain their accounts and sessions. The local backend uses Supabase Auth for JWT verification only; `SUPABASE_DB_URL` is forced empty so it never overrides the local PostgreSQL `DATABASE_URL`.
2. **Disable AWS Bedrock on the mini.** `BEDROCK_KB_ID` and `BEDROCK_KB_DATA_SOURCE_ID` (and `DO_KB_ENABLED` / `DO_KB_PRIMARY_READ`) are forced empty/false; retrieval runs through PostgreSQL full-text search.
3. **Keep the frontend on Vercel.** No frontend container runs on the Mac mini. At cutover, point Vercel (`goodwiinz.tech` / `www.goodwiinz.tech`) at the mini's public API URL.
4. **Publish the API through a Cloudflare Tunnel.** Never open or forward router ports. All local Compose service ports bind strictly to `127.0.0.1`.

## 1. Verified Source (AWS us-east-1) & Target (Mac mini)

### Production source (AWS `us-east-1`)

Sources: [`values-aws.yaml`](../../infrastructure/helm/knowledge-graph-analytics/values-aws.yaml), [`gotchas.md`](../engineering/gotchas.md), Terraform configuration.

- **EKS cluster:** `nous-dev-cluster`, namespace `multimodal-rag-system`, ArgoCD app `nous-dev-aws`.
- **Current public API:** `https://dev-api.goodwiinz.tech` behind an AWS ALB.
- **PostgreSQL:** RDS PostgreSQL 16 (`nous-postgres.cqvm2i08i6qf.us-east-1.rds.amazonaws.com`, database `nous_merged_preflight`); credentials managed in AWS Secrets Manager.
- **Object storage:** S3 bucket `nous-development-storage-3ilp9pj2`. Database rows store `s3://nous-development-storage-3ilp9pj2/<key>`; the local object store preserves this exact bucket name.
- **Redis:** AWS ElastiCache (TLS). Not migrated—local Redis starts empty.
- **Neo4j:** `neo4j:5.26-community` running in EKS.
- **Retrieval:** Bedrock knowledge base `GGYNMOGZAH` (`BEDROCK_KB_ID` / `BEDROCK_KB_DATA_SOURCE_ID`) — disabled on `nous-home`.
- **Auth & Frontend:** Supabase cloud Auth; frontend hosted on Vercel (`https://goodwiinz.tech`).

### Target host (Mac mini — `nous-home`)

- **Hardware:** `Mac17,16` (Apple M5 Pro), 24 GiB unified memory, LocalHostName `Abdelghafours-Mac-Mini`, FileVault On.
- **Power management (`pmset -g custom`):** `sleep 0`, `disksleep 0`, `autorestart 1`, `womp 1`, `powernap 0`.
- **Container runtime isolation:** Dedicated Colima profile `nous-home` (`6 CPUs`, `12 GiB RAM`, `100 GiB` sparse disk, `vz` + Rosetta), managed by a profile-specific user LaunchAgent (`~/Library/LaunchAgents/com.nous-home.colima.plist`). The pre-existing `default` Colima profile (which holds legacy `nous-mini` containers and volumes) stays **stopped**; all NOUS Docker commands pass `--context colima-nous-home` explicitly. Native MLX remains untouched.
- **Operator tools:** PostgreSQL 17 client tools (`/opt/homebrew/opt/postgresql@17/bin/pg_dump` / `psql`, used explicitly over older default `psql`), `cloudflared`, `restic`, `rclone`, `gitleaks`.

## 2. Local Stack & Compose Architecture

Canonical Compose file: [`docker-compose.nous-home.yml`](../../config/docker-compose/docker-compose.nous-home.yml).
PostgreSQL 17 init SQL: [`nous-home-postgres-init.sql`](../../config/docker-compose/nous-home-postgres-init.sql).
Environment template: [`.env.nous-home.example`](../../.env.nous-home.example).

| Service | Image / build | Limits | Ports (`127.0.0.1` only) | Notes |
|---|---|---|---|---|
| `postgres` | `pgvector/pgvector:pg17` | 2G, 2 CPU | `127.0.0.1:5432:5432` | PG 17 + `pgvector` (required by `jd01_document_embeddings` HNSW), `pg_trgm`, `uuid-ossp`, `pgcrypto`, and `NOLOGIN` stub roles (`anon`, `authenticated`, `service_role`) |
| `redis` | `redis:7-alpine` | 512M, 0.5 CPU | `127.0.0.1:6379:6379` | `--requirepass`, `--appendonly yes`; starts empty |
| `neo4j` | `neo4j:5.26-community` | 2G, 1 CPU | `127.0.0.1:7474`, `:7687` | Heap `1g`, pagecache `512m`, APOC plugin enabled |
| `minio` | Pinned `chrislusf/seaweedfs@sha256:...` | 512M, 0.5 CPU | `127.0.0.1:9000:9000` | S3-compatible object store; service keeps name `minio` (`http://minio:9000`) |
| `minio-init` | `amazon/aws-cli:latest` | 256M, 0.5 CPU | — | One-shot bucket creation for `nous-development-storage-3ilp9pj2` against `http://minio:9000` |
| `backend` | [`Dockerfile.prod`](../../backend/docker/Dockerfile.prod) (`PYTHON_VERSION=3.11`, `TORCH_CPU_ONLY=true`) | 2G, 2 CPU | `127.0.0.1:8000:8000` | `GUNICORN_WORKERS=1`, `GUNICORN_MAX_REQUESTS=0`, `MALLOC_ARENA_MAX=2`, `ALLOW_MEMORY_FALLBACK=false` |
| `celery-worker` | `nous-home/backend:local` | 2G, 2 CPU | — | `--concurrency=2`, all 9 queues, worker DB pool `1/1/1/0` |
| `celery-beat` | `nous-home/backend:local` | 1536M, 0.5 CPU | — | Schedule stored in `/tmp/celerybeat-schedule`, worker DB pool `1/1/1/0` |

- **No `frontend` container** (stays on Vercel).
- **No `flower`, `adminer`, `redis-commander`, `prometheus`, or `grafana`.**
- **RAM & disk budget:** Long-lived container memory limits sum to **10.5 GiB** inside the **12 GiB** `nous-home` Colima VM (idle usage ~5–6 GiB). On a 24 GiB Mac mini, ~8–10 GiB remains for macOS + native MLX (small models only while heavy ingest runs). Maintain ≥ 60 GiB free on `/System/Volumes/Data` before image builds.

## 3. PostgreSQL 17 Image & Schema Compatibility

Inspecting `backend/alembic/versions/` and [`gotchas.md`](../engineering/gotchas.md) established two requirements for the local database container:

1. **`pgvector` (`vector` extension ≥ 0.8):** `jd01_document_embeddings.py` creates `embedding vector(1024)` with an HNSW index (`vector_cosine_ops`), and `semantic_search_service.py` uses `hnsw.iterative_scan` when pgvector ≥ 0.8 is present. Using `pgvector/pgvector:pg17` provides PostgreSQL 17 (compatible with PG 16 RDS dumps and local `pg_dump` 17.12) plus pgvector HNSW support.
2. **Legacy PostgREST/Supabase role references:** Several Alembic migrations and RDS tables carried over from Supabase reference `anon` and `authenticated` in `ENABLE ROW LEVEL SECURITY` / `REVOKE` / policies. [`nous-home-postgres-init.sql`](../../config/docker-compose/nous-home-postgres-init.sql) creates `anon`, `authenticated`, and `service_role` as `NOLOGIN NOINHERIT` stub roles so restores and migrations never fail on missing roles while keeping them non-login and unprivileged.
3. **`SUPABASE_DB_URL` override guard:** [`config.py`](../../backend/src/core/config.py) overrides `DATABASE_URL` whenever `SUPABASE_DB_URL` is non-empty. Compose forces `SUPABASE_DB_URL: ""` directly in container `environment:`.

## 4. Object Storage & Runtime Isolation From AWS

[`s3_client.py`](../../backend/src/core/s3_client.py) needs no code change. Compose enforces:

```yaml
STORAGE_BACKEND: s3
S3_ENDPOINT_URL: http://minio:9000
S3_BUCKET_NAME: nous-development-storage-3ilp9pj2
S3_REGION: us-east-1
S3_CDN_ENDPOINT: ""
BEDROCK_KB_ID: ""
BEDROCK_KB_DATA_SOURCE_ID: ""
DO_KB_ENABLED: "false"
DO_KB_PRIMARY_READ: "false"
AWS_EC2_METADATA_DISABLED: "true"
AWS_CONFIG_FILE: /dev/null
AWS_SHARED_CREDENTIALS_FILE: /dev/null
AWS_ACCESS_KEY_ID: ""
AWS_SECRET_ACCESS_KEY: ""
AWS_SESSION_TOKEN: ""
```

- **Hard rule:** The `nous-home` runtime must never hold AWS credentials, AWS profiles, RDS endpoints, ElastiCache endpoints, or AWS S3 URLs. All source reads during rehearsal and cutover run in a separate, explicitly approved operator process on the host.
- **Presigned URL note:** If any flow returns raw S3 presigned URLs directly to the browser, `http://minio:9000` is unreachable externally; document downloads should proxy through the backend API or use an approved public storage route.

## 5. Secrets & Environment Files

- Committed template (placeholders only): [`.env.nous-home.example`](../../.env.nous-home.example).
- Real runtime file (outside Git, `chmod 600`): `~/nous/.env.nous-home`. Never reuse or source `~/nous/.env.mini`.
- Generate fresh URL-safe hex credentials for local PostgreSQL, Redis, Neo4j, SeaweedFS (`S3_ACCESS_KEY` / `S3_SECRET_KEY`), `SECRET_KEY`, and `JWT_SECRET_KEY` (`openssl rand -hex 24` / `32`).
- Cloud Auth (`SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_JWT_SECRET`, `SUPABASE_JWT_ISSUER`), `ENCRYPTION_MASTER_KEY`, and Azure OpenAI / Cohere keys are populated only through an explicitly approved operator route.
- Keep `RECONCILER_APPLY=false` and `RETENTION_APPLY=false` during empty-stack and rehearsal phases; flip to `true` only at cutover.

## 6. Execution Phases & Approval Gates

### Phase 1 — Local Host Preparation (complete)
1. Verify disk capacity (≥ 60 GiB free on `/System/Volumes/Data`), `pmset -g custom`, FileVault On, PostgreSQL 17 client tools, `cloudflared`, `restic`, `rclone`, `gitleaks`.
2. Create isolated Colima profile `nous-home` (`6 CPUs`, `12 GiB`, `100 GiB`, `vz`, Rosetta). Keep `default` profile stopped.
3. Configure profile-specific user LaunchAgent `~/Library/LaunchAgents/com.nous-home.colima.plist` starting `--profile nous-home -f` (with `SSH_AUTH_SOCK=""` so a stale launchd ssh-agent cannot stall Lima SSH). Verify `launchctl` and `colima list`.

### Phase 2 — Plan, Compose & Template on PR #2436
1. Update this plan, [`docker-compose.nous-home.yml`](../../config/docker-compose/docker-compose.nous-home.yml), [`nous-home-postgres-init.sql`](../../config/docker-compose/nous-home-postgres-init.sql), and [`.env.nous-home.example`](../../.env.nous-home.example) in worktree `~/development/RAG_system/.worktrees/nous-home`.
2. Validate Compose from the worktree root:
   ```sh
   NOUS_ENV_FILE=~/nous/.env.nous-home docker --context colima-nous-home compose \
     -f config/docker-compose/docker-compose.nous-home.yml --project-directory . \
     --env-file ~/nous/.env.nous-home config --quiet
   ```
3. Run `gitleaks` before pushing; push only via `git push origin HEAD:chore/mac-mini-staging-mirror`.

### Phase 3 — Empty Local Stack Build & Verification
1. Build `nous-home/backend:local` on the Mac mini for `linux/arm64` (`PYTHON_VERSION=3.11`, `TORCH_CPU_ONLY=true`) and verify `docker --context colima-nous-home image inspect nous-home/backend:local --format '{{.Architecture}}'` returns `arm64`.
2. Scan the fully rendered Compose config for `amazonaws|rds\.|elasticache|digitalocean` and require **0 matches**. Verify effective database, Redis, Neo4j, object storage destinations, and Bedrock disabled (redacted output only).
3. Start data services (`postgres`, `redis`, `neo4j`, `minio`, `minio-init`), verify healthy, then start `backend`, `celery-worker`, `celery-beat`.
4. Verify `--context colima-nous-home`, container health, `127.0.0.1` port bindings only, and HTTP 200 on `http://127.0.0.1:8000/health` and `http://127.0.0.1:8000/health/readiness`.

### Phase 4 — Fresh Local Schema, Secrets, Verification & Backups
1. **Fresh PostgreSQL 17 schema (AWS retired):** Initialize the local database with `alembic upgrade heads` inside `nous-home-backend-1` (`185` public tables, `fk01_purge_path_fk_indexes (head)`, `document_embeddings` HNSW index on `pgvector 1.0.0`). Local Redis, Neo4j (`5.26-community` + APOC), and SeaweedFS bucket `nous-development-storage-3ilp9pj2` start clean.
2. **Non-AWS secrets (Infisical read-only):** Export only allowlisted non-AWS keys from Infisical `dev` folders `/app`, `/supabase` (Auth only—excluding `SUPABASE_DB_URL`), `/azure-openai`, and `/langsmith` into `~/nous/.env.nous-home` (`chmod 600`), keeping freshly generated local service credentials and `LANGSMITH_PROJECT=rag-agent-nous-home`.
3. **Functional verification (requires provider gate for cloud Auth / LLM calls):** Verify local S3 round-trip, PG FTS/pgvector/LangGraph, Neo4j APOC, and Celery ping; then test login with an existing Supabase cloud Auth account, PDF upload → indexed → download, chat SSE streaming, HITL interrupt/resume across a local backend restart, and knowledge graph view.
4. **Backups & monitoring:** Configure a nightly LaunchAgent performing PostgreSQL dumps (`/opt/homebrew/opt/postgresql@17/bin/pg_dump`), consistent Neo4j dump, SeaweedFS object backup, and encrypted `restic` backup to an approved off-box target (never `/Volumes/DevDrive`). Complete and record one tested restore. Configure an external readiness uptime check against `/health/readiness`.
5. **Recovery runbook:** Because AWS is retired, recovery relies on encrypted off-box `restic` snapshots + local PostgreSQL/Neo4j/object restore procedures and Cloudflare Tunnel DNS control rather than an AWS reverse-sync.

### Phase 5 — Public Cutover (one explicit approval per numbered step)
1. Authenticate `cloudflared` and create a named Cloudflare Tunnel routing `dev-api.goodwiinz.tech` (or approved API hostname) strictly to `http://127.0.0.1:8000` (installed as a user LaunchAgent alongside `com.nous-home.colima`). Never open router ports.
2. Point DNS for `dev-api.goodwiinz.tech` to the Cloudflare Tunnel CNAME and verify HTTPS reachability of `/health` and `/health/readiness`.
3. Update Vercel `NEXT_PUBLIC_API_URL` and `NEXT_PUBLIC_WS_URL` (if needed) and redeploy the frontend.
4. Update Supabase cloud Auth site URL and redirect URLs as required for the approved public URLs.
5. Smoke-test the public URLs and critical flows end-to-end. Flip `RECONCILER_APPLY=true` and `RETENTION_APPLY=true` once stable.

## 7. Operational Risks & Mitigations

- **Dual-writer / accidental AWS write:** Mitigated by forcing local endpoints and empty AWS/Bedrock/Supabase-DB vars directly in Compose `environment:`, scanning rendered Compose before every boot, and scaling EKS writers to 0 before cutover.
- **24 GiB RAM shared with native MLX:** Colima VM is capped at 12 GiB (containers capped at 10.5 GiB). Large MLX models running concurrently with heavy document ingestion can cause memory pressure or swap; monitor `memory_pressure` and `docker stats`.
- **FileVault unlock after power loss / reboot:** FileVault is On, so an unattended power cycle stops at the pre-boot unlock screen until manually unlocked. Pair with a UPS if high uptime is required.
- **Single home uplink & Cloudflare Tunnel limits:** Home ISP outages take the API offline; Cloudflare Tunnel enforces a ~100 s non-streaming idle timeout (SSE stays alive while streaming chunks) and upload body limits (keep `MAX_FILE_SIZE_MB` within tunnel limits).
- **Backup durability:** `/Volumes/DevDrive` is an unencrypted local USB drive used for Hugging Face caches—never treat it as the off-box backup target. Off-box backups must be encrypted (`restic`) and restore-tested.

## Key Files

- [`config/docker-compose/docker-compose.nous-home.yml`](../../config/docker-compose/docker-compose.nous-home.yml)
- [`config/docker-compose/nous-home-postgres-init.sql`](../../config/docker-compose/nous-home-postgres-init.sql)
- [`.env.nous-home.example`](../../.env.nous-home.example)
- [`infrastructure/helm/knowledge-graph-analytics/values-aws.yaml`](../../infrastructure/helm/knowledge-graph-analytics/values-aws.yaml)
- [`backend/docker/Dockerfile.prod`](../../backend/docker/Dockerfile.prod)
- [`backend/src/core/config.py`](../../backend/src/core/config.py)
- [`backend/src/core/s3_client.py`](../../backend/src/core/s3_client.py)
- [`docs/engineering/README.md`](../engineering/README.md)
- [`docs/engineering/gotchas.md`](../engineering/gotchas.md)
