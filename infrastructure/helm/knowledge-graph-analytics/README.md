# knowledge-graph-analytics Helm chart

Backend (FastAPI) + frontend (Next.js) + celery + Neo4j for the NOUS Multimodal Intelligence Platform.

AWS is the active GitOps deployment. The API, worker, scheduler and synthetic
traffic share one immutable backend image; the frontend deploys through Vercel.

| File | Status | Cluster / namespace |
| --- | --- | --- |
| `values-aws.yaml` | Active, `nous-dev-aws` Argo application | EKS `nous-dev-cluster` / `multimodal-rag-system` |
| `values-dev.yaml` | Retired DOKS rollback configuration | `do-nyc3-rag-system-cluster` / `rag-dev` |
| `values-staging.yaml` | Retired render fixture | `rag-staging` |
| `values-production.yaml` | Retired render fixture | `rag-production` |

Always render `values.yaml` plus the selected overlay. The AWS source and
namespace are declared in [the Argo application](../../argocd/applications/aws-dev.yaml).

## Externally managed secrets

AWS application SQL uses RDS through `aws-database-credentials`; Redis uses
ElastiCache. `app-secrets` and `supabase-credentials` supply application and
auth settings. Shared `envFrom` references and `secretKeyRef` entries are the
contract; values files contain no plaintext credentials. AWS sets
`SUPABASE_DB_URL` blank so an auxiliary Supabase connection cannot supersede
RDS. Inspect the AWS overlay and [Infisical templates](templates/infisical-secrets.yaml)
for the exact references. Update secrets through their declared provider;
do not decode secret values into logs or patch generated Secrets as a routine
verification step. Secret changes and workload restarts are operational
mutations requiring explicit authorization.

`PLATFORM_OPERATOR_USER_IDS` (comma-separated user UUIDs that may see
host-wide metrics) is read from the optional `PLATFORM_OPERATOR_USER_IDS` key
of `app-secrets` for the backend, worker and beat. It is unset, which means
nobody, until the owner adds that key in Infisical for the environment. Never
put the ids in a values file: the repo is public, and an `env` literal (even
`""`) would override the `envFrom` secret. `tests/deployment_consistency_render_test.py`
asserts this wiring.

Adding or changing the key does not reach running pods by itself. Env vars are
read once, at container start. Reloader only watches the
`aws-database-credentials` secret, not `app-secrets`. Once the Infisical sync has
updated `app-secrets`, an operator must restart the backend, celery-worker and
celery-beat Deployments by hand, with `kubectl -n multimodal-rag-system rollout restart deployment/<name>`
for each one. That is an authorized operational mutation, like any restart. The
next release rollout also picks the key up. Until the restart, every pod keeps the
old value.

Only the `values-aws.yaml` entry reaches the live dev pods: Helm replaces lists
instead of merging them, so `values-aws.yaml`'s `backend.env` replaces the one in
`values.yaml`. The `values.yaml` copy covers renders that use the base file alone.

## Database migrations

AWS enables `backend.migrations.enabled` and disables
`backend.initContainers.runMigrations`. The chart rejects enabling both.
One ordinary, digest-pinned Job runs `alembic upgrade heads` with the backend's
shared secret references (`envFrom`) and only the `backend.env` entries Alembic
reads (`DATABASE_URL`, `SUPABASE_DB_URL`, `ENVIRONMENT`). Argo applies shared resources in
wave 0, waits for the migration Job in wave 1 to complete, then updates the
API, worker, beat and synthetic CronJob in wave 2. A failure or the ten-minute
deadline blocks new consumers; old pods may continue serving during migration.
Migrations must remain compatible with those old pods during rollout.

The Job name hashes the image, those DB settings, the static pod settings and
the failure policy, not feature flags: the pod leaves out every other
`backend.env` entry, so flipping a flag neither reruns Alembic nor changes the
Job. A new image or DB setting creates a new Job rather than modifying an
immutable completed pod template. Completed Jobs have no TTL: deleting them
automatically would make Argo self-heal rerun migrations. The next successful
rollout prunes the previous Job.

The pod first runs the read-only `alembic current` as a connection probe and
exits 75 if it fails. `podFailurePolicy` counts only exit 75 against
`backoffLimit: 2`, so a transient connection or startup failure is retried
inside the ten-minute deadline. Any other failure fails the Job at once, as
does a pod disrupted without an exit code: a retry after an interrupted
`CREATE INDEX CONCURRENTLY` would skip the INVALID index it left (`IF NOT
EXISTS`) and stamp the revision. Diagnose a failed Job before an explicitly
authorized retry. Provider-side secret content changes alone do not change Job
identity; a new image/DB setting or an authorized retry is needed.

Use a full application Argo sync. Resource-selective sync and standalone Helm
upgrade do not enforce this wave barrier and must not be used to promote AWS
backend consumers. Render validation cannot prove live migration success.
The legacy dev/staging overlays retain their API init path; the retired
production overlay still opts out of automatic migration. Their rendering
remains covered without declaring them active.

### wait-for-postgres init container

Every backend pod starts with the `wait-for-postgres` init container, which
polls `pg_isready` until the database answers. Two values configure it:

- `backend.postgresWait.image`: a full image reference that must end in
  `@sha256:<64 lowercase hex>`. Rendering fails on a tag-only reference. To bump
  it, resolve the multi-arch index digest with
  `docker buildx imagetools inspect postgres:15-alpine` and replace the digest
  in `values.yaml`.
- `backend.postgresWait.timeoutSeconds` (default `300`, a positive integer, or
  rendering fails): once this deadline passes without a ready database, the
  container prints the host, port and timeout and exits non-zero. The pod then
  shows `Init:Error` or `Init:CrashLoopBackOff` instead of hanging in
  `Init:0/N`, and Kubernetes retries it with backoff.

The container receives only `POSTGRES_HOST` (required) and `POSTGRES_PORT`
(optional, default `5432`), each through a `secretKeyRef` to
`backend.postgresSecretName` (default `database-credentials`). No other database
secret value reaches it. `pg_isready` uses the fixed, non-secret role name
`wait-for-postgres`, because the pod's UID has no passwd entry.

Read-only rollout and environment checks (Helm 3.13.0, Python 3 + PyYAML):

```sh
python3 infrastructure/helm/knowledge-graph-analytics/tests/deployment_consistency_render_test.py
```

## Application database role (opt-in)

`backend.appDatabase` (GOO-454) moves the API, celery-worker, celery-beat and
synthetic-traffic containers to a non-owner PostgreSQL login. It is off by
default, and while it is off the chart renders exactly what it rendered
before. On, those containers read `DATABASE_URL` from
`backend.appDatabase.secretName` / `secretKey`, and `SUPABASE_DB_URL`,
`POSTGRES_USER` and `POSTGRES_PASSWORD` are set to `""`. The migration Job and
the legacy `run-migrations` init container keep the owner login from
`envFrom`, and get `APP_DB_ROLE=<roleName>` so that each applied migration
re-syncs the role's grants and RLS policies. Rendering fails without
`secretName`, or with an unsafe or reserved `roleName`. Create the role and the
Secret before you switch it on:
[the runbook](../../../docs/runbooks/app-database-role.md). The class
`AppDatabaseRole` in `tests/deployment_consistency_render_test.py` pins both
renders.

## Container hardening and Celery probes

Every backend-image container (API `backend`, `celery-worker`, `celery-beat`,
the migration Job's `run-migrations` and `synthetic-traffic`) renders its
container `securityContext` from the `knowledge-graph-analytics.containerSecurityContext`
helper: `allowPrivilegeEscalation: false` and `capabilities.drop: [ALL]`. The
pod-level `securityContext` (non-root UID/GID 1001) still comes from
`.Values.securityContext`. The helper adds no filesystem restriction; these
processes write only under `/app`, which the image's UID 1001 owns.

The worker's liveness and readiness probes both run
`celery ... inspect ping -d celery@$HOSTNAME`. The ping asks only the pod's own
node, and a stuck consumer stops answering. They differ in how they reach the
broker:

- Liveness (`celeryWorker.livenessProbe.*`) uses `-A src.tasks.celery_app` and
  restarts the container. That import is not light: it runs
  `src/tasks/__init__.py`, which loads the task modules, the SQLAlchemy models
  and the DB engine. Measured locally, one probe process took about 13 s and
  about 750 MB of resident memory.
- Readiness (`celeryWorker.readinessProbe.*`, default 30 s ping timeout, 45 s
  probe timeout, every 60 s, 3 failures) uses the lightweight
  `src.core.redis_tls` wrapper and imports no
  application code: about 0.7 s and 70 MB for the same ping. The command runs
  under `timeout 40`, so a hung ping ends after 40 s, before the 45 s probe
  timeout. It gates rollout availability. `REDIS_URL` is the variable the worker
  itself reads its broker from (`backend.env`, or an `envFrom` secret on AWS).
  For a `rediss://` URL the wrapper forces certificate and hostname
  verification, matching `celery_app`. The system CA store is used by default;
  a managed service's private CA can be supplied through the URL's
  `ssl_ca_certs` query option (URL-encoded path).

Both probes go through the broker. During a broker outage every worker pod
turns not ready at once (after 3 failed probes). Argo CD then shows the worker
Deployment as `Progressing`, not `Healthy`; it shows `Degraded` only once the
rollout's progress deadline passes. The worker PDB sets
`unhealthyPodEvictionPolicy: AlwaysAllow`, so not-ready workers can still be
evicted and node drains do not wait for the broker. The backend PDB keeps the
default policy.

Beat runs with `--schedule=/app/celerybeat-schedule`, the same path as Celery's
implicit default. Its liveness probe fails when no `celerybeat-schedule*` file in
`/app` was modified in the last 10 minutes. The PersistentScheduler rewrites the
file about every 180 s while it ticks, so a stalled scheduler loop gets
restarted. Beat is PID 1, so a process check (`pgrep`) could never fail.

## Availability: accepted dev risk

The AWS dev overlay (`values-aws.yaml`) runs without pod-level redundancy.
This is accepted dev risk. It is not a production setup.

- The backend and the Celery worker run one replica each, with autoscaling
  off. Their PDBs set `maxUnavailable: 1`, so a node drain may evict the only
  pod. The PDBs do not prevent an outage.
- Celery beat runs one replica with no PDB, on purpose: a second beat would
  schedule every periodic task twice.
- Neo4j is a single-replica Community StatefulSet with no PDB, on purpose.
  Community edition has no clustering, so a second replica is not an option.
  A `minAvailable: 1` PDB would block node drains and node-group updates. A
  `maxUnavailable: 1` PDB would protect nothing.
- Impact: a node drain or a SPOT reclaim takes the service down until the
  pods reschedule. Neo4j's data volume is EBS, which is bound to one AZ, so
  the Neo4j pod cannot start in another AZ. AWS Backup takes EBS snapshots
  of the Neo4j volume. After an AZ event, first look for a completed EBS
  recovery point for the Neo4j volume, and restore its snapshot to a new
  volume in a healthy AZ.
  [The EKS backup recovery runbook](../../../docs/runbooks/eks-backup-recovery.md)
  covers only locating the recovery point and restoring and verifying it as
  an isolated clone; its live baseline (step 1) cannot be taken while the
  source AZ is down, and its cleanup leaves the live StatefulSet unchanged.
  [The 2026-10-20 recovery audit](../../../docs/audits/2026-10-20-eks-backup-recovery.md)
  records completed Neo4j snapshots and a restore that passed the consistency
  check. Serving traffic from the restored volume needs a separate cutover:
  rebind the live Neo4j StatefulSet's PVC to the restored volume. The
  runbook has no cutover step. If no usable recovery
  point exists, the knowledge graph stays down until that AZ recovers or the
  graph is rebuilt from source.

The production render fixture (`values-production.yaml`) sets
`minAvailable: 1`. Before any production use on AWS, add an on-demand base
node and run at least two backend replicas and at least two Celery worker
replicas. `templates/pdb.yaml` applies the same
`podDisruptionBudget.minAvailable` to the backend and the worker PDBs. With
`minAvailable: 1` and one worker replica, a node drain hangs on the healthy
worker pod (`AlwaysAllow` only evicts unhealthy pods).

The NAT, node group and Redis gaps under this chart are recorded in
[the Terraform README](../../terraform/README.md#availability-accepted-dev-risk).
The finding is in the
[2026-11-13 project improvement audit](../../../docs/audits/2026-11-13-project-improvement-audit.md).
