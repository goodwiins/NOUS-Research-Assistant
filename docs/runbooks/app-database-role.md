# Runbook: non-owner application database role (GOO-454)

Status: written 2026-12-16 against `develop` at `ca4d230cc`. Nothing in this
runbook has been run against a real database yet.

The API, the Celery worker, Celery beat and the synthetic-traffic job log in to
PostgreSQL with the login that owns every table, the same one the migrations
use. One SQL injection, or one query without its tenant filter, then reaches
every tenant, with DDL rights. This runbook moves the application to its own
login, `nous_app`. That role owns nothing, cannot create objects, and is
subject to row-level security. The owner login is left for migrations only.
GOO-455 (tenant RLS policies) builds on this role.

## Which deployment this covers

- **nous-home Compose** (`config/docker-compose/docker-compose.nous-home.yml`,
  deployed by `deployment/nous-home/deploy.sh`): the live backend, and the
  primary path of this runbook (part A). Opt-in through the env file: while
  `APP_DATABASE_URL` is unset, every service and every deploy command is what
  it was before.
- **Helm chart** (`infrastructure/helm/knowledge-graph-analytics`): applies
  only to the retired AWS EKS cluster (`values-aws.yaml`, Argo CD
  `nous-dev-aws`; see [`docs/engineering/gotchas.md`](../engineering/gotchas.md)).
  The option `backend.appDatabase` is off by default, and while it is off the
  chart renders byte-for-byte what it rendered before. Part B keeps the steps
  for a future cluster.

Steps 1 to 3 (the role, the LangGraph tables and the role sync, the checks)
are the same for both.

## What the change does

| Piece | Where | Effect while unused |
| --- | --- | --- |
| Role SQL | `backend/src/core/app_db_role.py` | Prints SQL; connects to nothing |
| Re-sync after each migration | `backend/alembic/env.py` (`APP_DB_ROLE`) | `APP_DB_ROLE` unset: no change, offline `--sql` output identical |
| LangGraph setup without DDL rights, owner setup plus re-sync | `backend/src/services/agent/langgraph_schema.py` | The owner login still runs `setup()` as before; `APP_DB_ROLE` unset: no sync |
| nous-home overlay | `config/docker-compose/docker-compose.nous-home.app-role.yml` | Not loaded: the base compose file is unchanged |
| nous-home deploy | `deployment/nous-home/deploy.sh` | No `APP_DATABASE_URL` in the env file: same commands as before |
| Chart option (retired cluster) | `backend.appDatabase` in `values.yaml` | Off: identical render |

`app_db_role.py` creates the role `NOLOGIN` with `NOSUPERUSER NOCREATEDB
NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS`. Its sync SQL then grants:

- `CONNECT` on the database and `USAGE` on schema `public`, and revokes
  `CREATE` on `public`;
- `SELECT, INSERT, UPDATE, DELETE` on every table and view, and
  `USAGE, SELECT` on every sequence;
- the same through `ALTER DEFAULT PRIVILEGES` for objects the owner creates
  later;
- read-only access to `alembic_version` and LangGraph's `*_migrations` tables
  that exist when it runs. A table created later inherits the default
  privileges above, so it is writable by the role until the next sync. That is
  why the owner LangGraph setup (step 2) syncs again after `setup()`;
- a policy `nous_app_full_access` (`FOR ALL TO nous_app USING (true) WITH
  CHECK (true)`) on every table that has row-level security enabled.

The last point matters. Many tables have RLS enabled with no policy (32
Alembic revisions enable it). The migrations did that to keep Supabase's `anon` and `authenticated` roles out,
and `agent_runs`, `agent_outbox` and `agent_run_events` are among them. The
owner bypasses RLS and a new role does not, so without the policy the new role
reads no rows from those tables and cannot insert into them. The policy is
scoped to `nous_app` only, so it gives that role exactly what the owner has
today and gives nothing to anyone else. The sync recreates it whenever it is
missing. GOO-455's tenant policies are restrictive and need this permissive
base, so it stays; see [tenant-row-level-security.md](tenant-row-level-security.md).

The sync stops with an error and grants nothing when the role is unsafe:
superuser, `BYPASSRLS`, `CREATEROLE`, `CREATEDB`, `REPLICATION`, a member
(directly or through another role) of the owner, of any role with one of those
attributes (Supabase's `service_role`, for example), of `rds_superuser` or of a
`pg_*_all_data` / server-file role, the owner of
anything in `public`, or still able to `CREATE` in `public` through `PUBLIC`
(the default on PostgreSQL 14 and older). When the role does not exist, it does
nothing and prints a `NOTICE`.

## Who logs in as what on nous-home

On nous-home the owner login is the postgres container's `POSTGRES_USER`, a
superuser that owns every table.

| What | Login with the option on | Why |
| --- | --- | --- |
| `backend`, `celery-worker`, `celery-beat` | `nous_app` (`APP_DATABASE_URL`, through the overlay) | The application. The overlay also blanks `POSTGRES_USER` and `POSTGRES_PASSWORD`, which the env file hands to every container; the application never reads them. |
| `alembic heads`, `alembic current`, `alembic upgrade heads` in `deploy.sh` | owner | `compose run ... backend` with the base file only. Changes the schema; `APP_DB_ROLE` reaches it through the env file, so each upgrade re-grants the role. |
| LangGraph schema setup and role sync in `deploy.sh` | owner | Runs after the migrations and before the switch, on every deploy with the option on, also when no migration is pending (step 2). |
| `pg_dump` before a migration, `pg_restore` in a restore | owner | `compose exec postgres`; a dump must read every object. |
| `pg_isready` healthcheck of `postgres` | owner name only | It does not log in. |
| `nous-home-postgres-init.sql` | owner (superuser) | Runs once, when the data volume is created. It does not create `nous_app`: that needs a password, so step 1 does it. |
| `redis`, `neo4j`, `minio`, `minio-init` | none | No PostgreSQL. |

## Before you start

- You have authorization for the target environment. Every step below changes
  a database or a deployment.
- PostgreSQL 15 or newer (RDS runs 16, nous-home 17). On 14 or older, first run
  `REVOKE CREATE ON SCHEMA public FROM PUBLIC;` as the owner.
- A `psql` session as the **owner** login. On nous-home, `psql` inside the
  postgres container (below). On a cluster, the master credential from its
  secret store, through a prompt or a `~/.pgpass` entry, never a password on
  the command line.
- A checkout of this repository at a commit that contains this change (only to
  print the SQL; it needs nothing but `python3`).

On nous-home, run the commands from the deployer's release checkout (see
`deployment/nous-home/README.md`) with this helper. Set `NOUS_ENV_FILE` to the
env file's path, as the base compose file's header shows:

```sh
export NOUS_ENV_FILE=<env file>
nh() { docker --context colima-nous-home compose -f config/docker-compose/docker-compose.nous-home.yml --project-directory . --env-file "$NOUS_ENV_FILE" "$@"; }
nh_psql() { nh exec "$@" postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'; }
```

## 1. Create the role

```sh
python3 backend/src/core/app_db_role.py nous_app --create-role > app_role.sql
```

Read `app_role.sql`, then apply it as the owner. On nous-home:

```sh
nh_psql -T < app_role.sql
```

On a cluster:

```sh
psql "host=<db host> dbname=<db> user=<owner> sslmode=require" -v ON_ERROR_STOP=1 -f app_role.sql
```

Then, in an interactive owner session (`nh_psql` on nous-home), set the
password and allow login. `\password`
prompts for it, so the password stays out of shell history and logs. Generate
it with `openssl rand -hex 24`.

```sql
\password nous_app
ALTER ROLE nous_app LOGIN;
```

Running the file again is safe. The role is left as it is, and the grants and
policies are applied again.

## 2. Run the LangGraph setup and role sync as the owner

`AsyncPostgresSaver.setup()` and `AsyncPostgresStore.setup()` run
`CREATE TABLE IF NOT EXISTS`. PostgreSQL checks `CREATE` on the schema before
it looks for the table, so the new role fails there even though the tables
exist. When that happens, the application now checks
`checkpoint_migrations`, `store_migrations` and (with the Cohere-indexed
store) `vector_migrations` instead. If they record the newest migration of the
installed `langgraph-checkpoint-postgres`, it continues. If not, the API
startup fails with `LangGraphSchemaNotReady`, and the error names this command.

`setup()` can also create those `*_migrations` tables (a fresh database, or a
package upgrade that adds a vector or store migration table). A new table gets
the role's default privileges, `INSERT`, `UPDATE` and `DELETE` included, so
with `APP_DB_ROLE` set the same command then runs step 1's sync again as the
owner, which makes them read-only for the role again (`SELECT` only) and
grants the role every other table `setup()` created.

The owner login has run `setup()` at every startup so far, so the tables are
current today. Run the setup as the owner **before the switch**, and again
**before rolling out any upgrade of `langgraph-checkpoint-postgres`**. Use the
same backend image and environment as the API, with the owner URL and the
role name:

```sh
APP_DB_ROLE=nous_app DATABASE_URL=<owner url> python -m src.services.agent.langgraph_schema
```

Run it in the backend image, for example as a one-off pod or container with
the API's environment. It fails on any error, including an unsafe role.

On nous-home, `deploy.sh` does this for you: with the option on, every deploy
runs it as the owner after the migrations and before the switch, also when no
migration is pending, and a failure stops the deploy with the old containers
still running. `APP_DB_ROLE` reaches it through the env file. Run it by hand
before the env file has `APP_DB_ROLE` (this step, the first time) and before a
manual `compose up`:

```sh
nh run --rm --no-deps -T -e APP_DB_ROLE=nous_app --entrypoint python backend -m src.services.agent.langgraph_schema
```

## 3. Check the grants

As the owner, after step 2:

```sql
-- every flag false except rolcanlogin
SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication, rolinherit, rolcanlogin
FROM pg_roles WHERE rolname = 'nous_app';

-- f
SELECT has_schema_privilege('nous_app', 'public', 'CREATE');

-- no rows: every RLS table has the policy
SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND c.relrowsecurity
  AND NOT EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid AND p.polname = 'nous_app_full_access');

-- only alembic_version and the LangGraph *_migrations tables
SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm')
  AND NOT (has_table_privilege('nous_app', c.oid, 'SELECT') AND has_table_privilege('nous_app', c.oid, 'DELETE'));

-- no rows; a table owned by another role gets no policy and stops the sync
SELECT tablename, tableowner FROM pg_tables WHERE schemaname = 'public' AND tableowner <> current_user;
```

## Part A: nous-home

### A4. Add the credential to the env file

Only after steps 1 to 3. Add both lines to the nous-home env file (it stays
`chmod 600`), with the password URL-encoded and the same database name as
`POSTGRES_DB`:

```sh
APP_DATABASE_URL=postgresql://nous_app:<url-encoded password>@postgres:5432/<POSTGRES_DB>
APP_DB_ROLE=nous_app
```

Set both or neither: `deploy.sh` fails before building when
`APP_DATABASE_URL` is set without `APP_DB_ROLE`, because migrations would then
never grant the role a new table. It also fails when the user in
`APP_DATABASE_URL` is not `APP_DB_ROLE`: step 1 gives the role itself `LOGIN`,
so the application logs in as the role every sync grants, never as the owner or
another login. Nothing changes until the next deploy.

`deploy.sh` reads both lines as Compose does: leading whitespace, an `export `
prefix, spaces around `=`, quotes and a trailing ` # comment` are all fine.

### A5. Switch

Deploy the commit that already runs. The deployed commit must contain this
change; an older one logs a warning and keeps the owner login.

```sh
deploy.sh --dry-run "$(cat <deployer state>/deployed_sha)"
deploy.sh "$(cat <deployer state>/deployed_sha)"
```

The dry run checks the env file and scans the merged config (base file plus
overlay). The deploy runs the migrations if any are pending, then the
LangGraph setup and the role sync as the owner (step 2, on every deploy),
then recreates `backend`, `celery-worker` and
`celery-beat` with the overlay, and waits for them to be healthy. If they do
not come up, it rolls back as for any failed deploy (the previous commit's
compose file, plus the overlay when that commit has it). From then on, every
auto-deploy keeps the role.

### A6. Verify

1. Which role each service uses:

   ```sh
   nh_psql -T <<'SQL'
   SELECT usename, client_addr, count(*) FROM pg_stat_activity
   WHERE datname = current_database() GROUP BY 1, 2 ORDER BY 1;
   SQL
   for s in backend celery-worker celery-beat; do
     nh exec -T "$s" python -c "from sqlalchemy import text; from src.core.database import engine; print(engine.connect().execute(text('select current_user')).scalar())"
   done
   ```

   Each prints `nous_app`. Only your own session and a running deploy show
   the owner.
2. The owner login is gone from the app containers:
   `nh exec -T backend sh -c 'test -z "$POSTGRES_PASSWORD" && echo blank'`
   prints `blank` (repeat for the two Celery services).
3. Steps 2 to 4 of [B6](#b6-verify): startup log, a chat run and a document
   upload, and the statements that must fail.

### A. Roll back

Comment out `APP_DATABASE_URL` and `APP_DB_ROLE` together, then deploy the
running commit again (A5's command). The app services restart on the owner
login. The role can stay; to remove it, see [Remove the role](#remove-the-role).

## Part B: Helm chart (retired AWS cluster)

### B4. Store the application credential

The URL is `postgresql://nous_app:<url-encoded password>@<host>:5432/<db>`,
plus `?sslmode=require` on RDS. Store it through the secret provider the
overlay already uses, never in a values file. For the chart: create an
Infisical folder (for example `/app-database`) with the key `DATABASE_URL`, and
add `app-database-credentials: "/app-database"` to `infisical.secrets` in the
overlay. Merge that on its own first, and confirm the Kubernetes Secret
`app-database-credentials` exists. A pod that references a missing Secret
does not start.

### B5. Switch

In the overlay (for example `values-aws.yaml`):

```yaml
backend:
  appDatabase:
    enabled: true
    secretName: app-database-credentials
    secretKey: DATABASE_URL   # default
    roleName: nous_app        # default
```

What changes in the render, and nothing else
(`tests/deployment_consistency_render_test.py`, class `AppDatabaseRole`):

- backend, celery-worker, celery-beat and synthetic-traffic containers get
  `DATABASE_URL` from `app-database-credentials`. `SUPABASE_DB_URL`,
  `POSTGRES_USER` and `POSTGRES_PASSWORD` are set to `""`, so the owner values
  from `envFrom` can neither win nor be read.
- The migration Job (and the legacy `run-migrations` init container) keep the
  owner login from `envFrom`, and get `APP_DB_ROLE=nous_app`. Because the
  Job's pod changed, its name hash changes and Argo runs a new Job. From then
  on, each `alembic upgrade` that applies at least one revision runs the sync
  SQL in the same transaction. A new table, or a new RLS table, is ready for
  `nous_app` before wave 2 starts the new code.

Argo then restarts the wave-2 workloads with the new URL.

### B6. Verify

1. Which role each workload uses, as the owner:

   ```sql
   SELECT usename, client_addr, count(*) FROM pg_stat_activity
   WHERE datname = current_database() GROUP BY 1, 2 ORDER BY 1;
   ```

   API, worker and beat connections show `nous_app`. Only your own session
   and a running migration show the owner. To ask one pod directly:

   ```sh
   kubectl -n <namespace> exec deploy/<backend deployment> -- python -c "from sqlalchemy import text; from src.core.database import engine; print(engine.connect().execute(text('select current_user')).scalar())"
   ```

   Repeat for the celery-worker and celery-beat Deployments.
2. Startup: the API log has no `LangGraphSchemaNotReady`. It may log that
   `setup()` needs DDL rights and the schema is current. That line is
   expected.
3. A write through the application: send a chat message and let the agent
   run finish. That writes `agent_runs`, `agent_outbox` and
   `agent_run_events`, which all have RLS. Upload a document and wait until it
   is processed (Celery).
4. The limits hold. Connect as `nous_app` and run each statement separately.
   Each one must fail:

   ```sql
   CREATE TABLE goo454_probe (id int);         -- permission denied for schema public
   ALTER TABLE users ADD COLUMN goo454 int;    -- must be owner of table users
   TRUNCATE agent_runs;                        -- permission denied
   DELETE FROM alembic_version;                -- permission denied
   SET ROLE <owner>;                           -- permission denied
   ```

   And this must return the same count as when you run it as the owner:
   `SELECT count(*) FROM agent_runs;`.

### B. Roll back

Set `backend.appDatabase.enabled: false` again (revert the switch). Argo's next
sync restarts the application workloads on the owner URL.

## Remove the role

The role, its grants and its policies give `nous_app` nothing beyond what the
owner has, so they can stay after a roll back. To remove them completely, run
as the owner in every database the role was granted on:

```sql
DROP OWNED BY nous_app;   -- revokes grants and default privileges, removes nous_app from policies
DROP ROLE nous_app;
```

## Production

At the time of writing, no production environment exists: the staging and
production overlays are retired render fixtures. For any future environment,
use the same order: steps 1 to 3 as that environment's owner, a new password
per environment (never copy the one from dev), the credential in its own secret
path, then the switch and the checks. Switch production only after dev has run
on the new role
through at least one release that included a migration, so that the re-sync
after migrations has been exercised.

## Known limits

- On nous-home, a manual `compose up` without the overlay starts the app
  services on the owner login. Use `deploy.sh`, or add
  `-f config/docker-compose/docker-compose.nous-home.app-role.yml`.
- Restoring a `pg_dump` taken before the role existed drops its grants and
  policies with the tables. Run step 1's SQL again (without `--create-role`)
  before starting the app services.
- `nous_app_full_access` gives the role every row, exactly as the owner has
  today. Tenant isolation in the database is opt-in, per table; see
  [tenant-row-level-security.md](tenant-row-level-security.md) (GOO-455).
- On a cluster, a `langgraph-checkpoint-postgres` upgrade that adds a
  migration needs step 2 before rollout (nous-home's `deploy.sh` runs it on
  every deploy). Without it, the new API fails at startup and stays on the
  old pods; it does not degrade silently.
- On a cluster, the re-sync runs only when a migration applied at least one
  revision. On nous-home, every deploy also runs it after the LangGraph setup
  (step 2). After a manual schema change, run step 1's SQL again (without
  `--create-role`).
