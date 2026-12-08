# Plan: nous-home — self-host NOUS RAG_system on the Mac mini

Drafted 2026-12-01 by a read-only planning agent (Fable). Nothing has been executed.

## 0. Facts verified in the repo

Sources: `docs/engineering/gotchas.md`, `infrastructure/helm/knowledge-graph-analytics/values-dev.yaml`, `infrastructure/argocd/applications/dev.yaml`.

- Only `dev` is live: ArgoCD app `nous-dev`, namespace `rag-dev`, chart `infrastructure/helm/knowledge-graph-analytics`. `deployment/helm` is legacy.
- Qdrant is removed. Retrieval is PostgreSQL fulltext; `DO_KB_ENABLED` is off. Qdrant appears only in `docker-compose.ci.yml`.
- Postgres is hosted Supabase (`postgresql.enabled: false`; `SUPABASE_DB_URL` overrides `DATABASE_URL`). `supabase/config.toml` has `major_version = 17`, so `postgres:15-alpine` cannot restore the dump.
- Auth is Supabase Auth. Migrations enable RLS and depend on Supabase roles.
- Redis is DO Managed Valkey (TLS). The frontend runs on Vercel.
- Workloads in the cluster: backend, celery-worker, celery-beat, neo4j `5.26-community`, and a synthetic-traffic CronJob.
- The root compose files are symlinks to `config/docker-compose/`.
- `ssh mini` failed: `connect to host 10.10.1.1 port 22: Operation timed out`. `~/.ssh/config` has `HostName 10.10.1.1` with `HostKeyAlias 10.10.0.1`. The mini's RAM, disk and installed tools are **unverified**.

## 1. Goal

Recommended scope: a **staging mirror, not a replacement**. DOKS, Supabase, Spaces and Vercel stay as they are and remain the source of truth, so rollback costs nothing. Revisit a full cutover after 2–4 weeks of stable running (section 12).

## 2. Compose file

None of the existing compose files works as-is:

- `docker-compose.yml` points at a Dockerfile that doesn't exist and has no S3 env.
- `docker-compose.prod.yml` uses neo4j enterprise and placeholder Traefik domains.
- `docker-compose.development.yml` bind-mounts source, sets `DEBUG=true` and uses Python 3.14.
- `docker-compose.ci.yml` is test-only, but its build stanzas are correct.

Add a new file, `config/docker-compose/docker-compose.nous-home.yml`. Leave the others unchanged. Copy the build stanzas from `docker-compose.ci.yml` and the runtime settings from `values-dev.yaml`. Postgres and Auth come from the Supabase CLI stack (`host.docker.internal:54322` / `:54321`).

| Service | Image / build | Limit | Notes |
|---|---|---|---|
| backend | `backend/docker/Dockerfile.prod`, args `PYTHON_VERSION=3.11`, `TORCH_CPU_ONLY=true` | 2G, 2 CPU | `GUNICORN_WORKERS=1`, `MALLOC_ARENA_MAX=2`, `extra_hosts: host.docker.internal:host-gateway` |
| celery-worker | same image | 2G, 2 CPU | override `entrypoint` with `celery -A src.tasks.celery_app worker -Q celery,document_processing,high_priority,low_priority,entity_processing,graph_processing,agent_runs,text_processing,vector_processing` |
| celery-beat | same image | 1536M | values-dev documents OOM below this |
| redis | `redis:7-alpine` | 512M | `--requirepass`, `--appendonly yes` |
| neo4j | `neo4j:5.26-community` | 2G | heap 1g, pagecache 512m |
| minio | pinned `minio/minio:RELEASE.<date>` | 512M | `MINIO_REGION=nyc3` |
| minio-init | `minio/mc` | – | `mc mb --ignore-existing local/rag-system-storage` |
| frontend | `frontend/Dockerfile.prod` | 512M | `NEXT_PUBLIC_*` are build args |
| cloudflared | optional profile | 128M | only for public access |

Bind every port to `127.0.0.1`. Leave out flower, adminer, redis-commander, serena, prometheus and grafana.

## 3. ARM64

- No Dockerfile has arch-specific lines. `docker-bake.hcl` already declares `linux/arm64` for backend, frontend and worker.
- CI builds `linux/amd64` only, so build the images on the mini.
- Use `Dockerfile.prod` (Python 3.11), not the 3.14 Dockerfiles.
- Wheels to watch during the build: torch, opencv-python 4.13.0.92, PyMuPDF 1.28.2, spacy 3.8.16, camelot-py[cv], py-spy, psycopg2-binary. The Dockerfile's own smoke test fails the build if any of them broke.
- Fallback: run the prod amd64 image under Rosetta (`platform: linux/amd64`). This needs DOCR pull credentials.
- MLX stays native, because containers have no Metal. Containers reach it through `host.docker.internal`.

## 4. Runtime

Use **OrbStack**. Its memory is dynamic and returns RAM to MLX, it supports Rosetta, and it starts at login. Commercial use needs a paid license. The free alternative is Colima: `colima start --cpu 6 --memory 12 --disk 100 --vm-type vz --vz-rosetta`, which holds the 12G permanently.

## 5. RAM and disk budget

The stack's limits add up to about 10.5G; at idle it should use roughly 6–7G. macOS takes about 4G on top.

- **16G mini:** the stack and MLX can't run at the same time.
- **24G mini:** about 9G is left for MLX, so small models only.
- **32G or more:** comfortable. Cap the VM at 12G.
- Set `cpus:` limits on the containers and keep `WORKER_CONCURRENCY=2`.
- Disk: keep at least 60G free. Images and build cache take about 25G.

## 6. MinIO replacing Spaces

`s3_client.py` needs no code change. Set:

```
STORAGE_BACKEND=s3
S3_ENDPOINT_URL=http://minio:9000
S3_ACCESS_KEY=<minio app key>
S3_SECRET_KEY=<...>
S3_BUCKET_NAME=rag-system-storage   # keep: DB rows hold s3://rag-system-storage/<key>
S3_REGION=nyc3                      # must equal MINIO_REGION
S3_CDN_ENDPOINT=                    # must be empty
```

Risks:
- If presigned URLs reach the browser, `http://minio:9000` won't resolve there. In that case use a routable host.
- Pin a MinIO tag, because the community edition no longer ships regular image releases.

## 7. Secrets

- Keep them in `~/nous/.env.nous-home` on the mini, `chmod 600`, outside the repo.
- Pull them from Infisical: `infisical export --env=dev --path=/app --format=dotenv`.
- **Do not copy** `SUPABASE_DB_URL`, the Valkey URL, the Spaces keys or `DO_API_TOKEN`. Any one of them would point the mirror at live systems.
- Generate fresh values for `SECRET_KEY`, `JWT_SECRET_KEY`, `REDIS_PASSWORD`, `NEO4J_PASSWORD` and the MinIO keys with `openssl rand -base64 32`.
- Take the Supabase keys from `supabase status -o env`.

```
ENVIRONMENT=dev
DATABASE_URL=postgresql://postgres:<pw>@host.docker.internal:54322/postgres
SUPABASE_URL=http://host.docker.internal:54321
REDIS_URL=redis://:<pw>@redis:6379/0
NEO4J_URI=bolt://neo4j:7687
DO_KB_ENABLED=false
ALLOW_MEMORY_FALLBACK=false
AGENT_DISPATCH_BACKEND=background
CORS_ORIGINS=https://nous-home.<domain>
FRONTEND_BASE_URL=https://nous-home.<domain>
TRUSTED_HOSTS=localhost,127.0.0.1,backend,frontend,api-nous-home.<domain>
SENTRY_ENVIRONMENT=nous-home
LANGSMITH_PROJECT=rag-agent-nous-home
NEXT_PUBLIC_SUPABASE_URL=https://auth-nous-home.<domain>
NEXT_PUBLIC_SUPABASE_ANON_KEY=<local anon key>
NEXT_PUBLIC_API_URL=https://api-nous-home.<domain>
NEXT_PUBLIC_WS_URL=wss://api-nous-home.<domain>
BACKEND_URL=http://backend:8000
SUPABASE_SERVER_URL=http://host.docker.internal:54321
```

Keep the Azure OpenAI, Cohere and E2B keys. Turn off synthetic traffic.

## 8. Steps

**A. Host prep**

1. Fix `HostName` in `~/.ssh/config` (it says 10.10.1.1; the mini is 10.10.0.1). Using the Tailscale name instead is better.
2. Take an inventory and check it against the section 5 budget:
   `ssh mini 'sysctl -n hw.memsize; df -h /System/Volumes/Data; pmset -g'`
3. Install the tools:
   `brew install --cask orbstack && brew install supabase/tap/supabase rclone restic cloudflared infisical`
   Also install Tailscale.
4. Set power options:
   `sudo pmset -a sleep 0 disksleep 0 displaysleep 10 womp 1 autorestart 1 powernap 0`
5. Turn on auto-login. It conflicts with FileVault; see section 9.

**B. Start an empty stack**

6. Clone the repo to `~/nous/RAG_system` and check out `develop`.
7. Start Supabase from a copy of `supabase/config.toml` that has **no `migrations/` folder**:
   `supabase start -x realtime,storage-api,imgproxy,edge-runtime,logflare,vector,supavisor,mailpit --workdir ~/nous/supabase-nous-home`
   Then change the default `postgres` password.
8. Write `~/nous/.env.nous-home`.
9. Add `docker-compose.nous-home.yml` on a branch.
10. Validate, build and start the data services:
   - `docker compose -f config/docker-compose/docker-compose.nous-home.yml --project-directory . --env-file ~/nous/.env.nous-home config --quiet`
   - `docker compose ... build`
   - `docker compose ... up -d redis neo4j minio minio-init`

**C. Copy the data (read-only on the source side)**

11. Postgres. Use the session pooler URL as `$SRC`:
    ```
    supabase db dump --db-url "$SRC" -f roles.sql --role-only
    supabase db dump --db-url "$SRC" -f schema.sql
    supabase db dump --db-url "$SRC" -f data.sql --data-only --use-copy
    psql --single-transaction -v ON_ERROR_STOP=1 -f roles.sql -f schema.sql \
      -c 'SET session_replication_role = replica' -f data.sql \
      -d postgresql://postgres:<pw>@127.0.0.1:54322/postgres
    ```
    Then run `alembic upgrade heads`. It should change nothing.
12. Neo4j. Export with APOC; run `RETURN apoc.version()` first to confirm it exists. The output comes back quoted and needs unquoting before the import.
    ```
    kubectl -n rag-dev exec <neo4j-pod> -- cypher-shell -u neo4j -p "$NEO4J_PASSWORD" --format plain \
      "CALL apoc.export.cypher.all(null,{stream:true,format:'cypher-shell'}) YIELD cypherStatements RETURN cypherStatements" > kg.cypher
    docker compose ... exec -T neo4j cypher-shell -u neo4j -p "$NEO4J_PASSWORD" < kg.cypher
    ```
    If APOC is missing, rebuild the graph from Postgres with `repair_kg`.
13. Qdrant: nothing to copy. Redis: don't migrate it.
14. Spaces: `rclone sync spaces:rag-system-storage nous-home:rag-system-storage --checksum --transfers 8`, then `rclone check`.

**D. Start the app and expose it**

15. `docker compose ... up -d backend celery-worker celery-beat frontend`
16. Choose how to reach it:
    - **Tailscale (recommended):** `tailscale serve --bg --https=443 http://127.0.0.1:3000`, plus the ports for the API (8000) and auth (54321).
    - **Cloudflare Tunnel:** map `nous-home`, `api-nous-home` and `auth-nous-home` hostnames to the services, and put Cloudflare Access in front. Uploads are capped at 100 MB, and non-streaming requests time out after about 100 s idle.

    Never port-forward on the router. Never expose 54322, 7687, 6379, 9000 or 54323.
17. Add the mirror's hostnames to GoTrue `site_url` and `additional_redirect_urls`.

**E. Operations**

18. Autostart: turn on OrbStack's start-at-login and set `restart: unless-stopped`. Create a LaunchAgent at `~/Library/LaunchAgents/com.nous.stack.plist` that runs `~/nous/bin/up.sh`. Don't touch `/Users/Shared/mlx-cluster/run.sh`.
19. Nightly backups to an off-box location (B2 or a separate Spaces bucket), from a LaunchAgent at 03:30:
    - `pg_dumpall`
    - `neo4j-admin database dump`, with neo4j stopped for about a minute
    - `rclone sync` of the objects
    - `restic backup`, then `restic forget --keep-daily 7 --keep-weekly 4 --prune`

    Test a restore before relying on the backups. Also check whether `scripts/backup/backup_database.sh` can be reused.
20. Monitoring:
    - An external uptime check on `/health/readiness`.
    - A dead-man ping at the end of the backup.
    - Sentry and LangSmith using the `nous-home` environment and project.
    - A local check every 15 minutes for disk, container health and memory pressure.

## 9. Risks

- **The mirror writing to live systems.** This happens if any live URL or key is left in `.env.nous-home`. Dev runs with `RECONCILER_APPLY=true` and `RETENTION_APPLY=true`. Before first start, grep `docker compose config` for `ondigitalocean`, `supabase.co` and `digitaloceanspaces`.
- **Personal data on a home machine.** You have to choose: FileVault on, which means a manual unlock after every reboot, or FileVault off and rely on physical security. Encrypt the backups either way.
- **Postgres version and roles.** The restore needs the Supabase stack on PG 17. Check the source with `select version()`.
- **JWT secret change.** Users have to log in again. Clear `SUPABASE_JWT_ISSUER` if it is set.
- **Neo4j APOC.** Not confirmed to be installed on DOKS.
- **MLX contention.** It shows up as swapping and slow SSE, not clean errors.
- **ARM64 wheels.** Unverified; the first build may take 20–40 minutes.
- **Presigned URL host** (section 6).
- **Unknown mini hardware**, because SSH failed.
- **Drift.** The mirror doesn't auto-deploy; updates need a manual `git pull && build && up -d`.
- **Login options.** Email/password only, unless SMTP and OAuth providers are configured.

## 10. Verification checklist

- [ ] `ssh mini` works, and RAM and disk pass the section 5 budget
- [ ] `docker compose ... config --quiet` passes, and the rendered config has no live hosts
- [ ] The backend image's architecture is `arm64`
- [ ] All containers are healthy, and `/health` and `/health/readiness` return 200
- [ ] Row counts match the source for `users`, `documents`, `chat_messages` and `auth.users`
- [ ] `alembic current` matches the source head
- [ ] Neo4j node and relationship counts match the source
- [ ] `rclone check` reports 0 differences
- [ ] An existing account can log in
- [ ] A PDF upload lands in MinIO, gets indexed and downloads again
- [ ] A chat reply streams over SSE, and a HITL interrupt resumes after a backend restart
- [ ] The knowledge graph view loads
- [ ] `nmap` from another LAN host shows none of the internal ports open
- [ ] After a reboot, the stack and MLX both come back without anyone logging in
- [ ] MLX latency is acceptable while an ingest job runs
- [ ] A backup snapshot exists off-box and one restore test has been done
- [ ] Stopping the backend triggers the uptime and dead-man alerts

## 11. Rollback

Nothing outside the mini changes, so rollback is local:

- `docker compose ... down`
- `supabase stop`
- `launchctl bootout gui/$(id -u)/com.nous.stack`
- `tailscale serve reset`, or delete the Cloudflare tunnel

Adding `-v` to `docker compose down`, or running `supabase stop --no-backup`, destroys the copied data and **cannot be undone**.

## 12. Later: full replacement (not recommended yet)

Prerequisites:
- 4 weeks of stable running
- A tested restore
- A UPS
- A FileVault decision
- 32G or more RAM

Cutover:
1. Lower the DNS TTL to 60 s.
2. Freeze writes.
3. Run a final sync of Postgres, objects and the graph.
4. Point `dev-api.gen-text.app` and the Vercel env vars at the mini.
5. Keep the DO and Supabase resources for 14 days.

Rollback is a DNS flip plus a reverse sync. Define that procedure before cutting over.

## Key files

- `config/docker-compose/docker-compose.ci.yml`
- `infrastructure/helm/knowledge-graph-analytics/values-dev.yaml`
- `backend/docker/Dockerfile.prod`
- `backend/src/core/config.py` (line 323 `SUPABASE_DB_URL` override; `S3_*` at lines 415–426)
- `supabase/config.toml`
- `backend/src/core/s3_client.py`
- `frontend/Dockerfile.prod`
- New: `config/docker-compose/docker-compose.nous-home.yml`
