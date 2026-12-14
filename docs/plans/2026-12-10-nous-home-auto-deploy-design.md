# Design: auto-deploy green `develop` to the nous-home Mac mini

Date: 2026-12-10. Status: approved by the owner. Linear: GOO-1051.

## Context

The AWS account is suspended, and the AWS release workflows were removed in
GOO-1044 (#2527). NOUS now runs on the owner's Mac mini:

* Docker Compose project `nous-home` in the Colima profile `nous-home`.
* Compose file `config/docker-compose/docker-compose.nous-home.yml` (added by
  #2436).
* Seven services: backend, Celery worker, Celery beat, PostgreSQL 17
  (pgvector), Redis 7, Neo4j 5.26 and SeaweedFS (service name `minio`).
* All published ports bind to `127.0.0.1`. The Cloudflare tunnel `nous-home`
  routes `dev-api.goodwiinz.tech` to `http://127.0.0.1:8000`.
* User LaunchAgents start Colima (`com.nous-home.colima`) and the tunnel
  (`com.nous-home.cloudflared`).
* The image entrypoint (`backend/docker/start-production.sh`) does not run
  migrations. `alembic upgrade heads` is a separate step.
* Runtime secrets are in `~/nous/.env.nous-home` (`chmod 600`, outside Git).

Releases were manual. On 2026-12-10 the live backend was commit `9a54bc4`, the
head of #2436's branch. It was 56 commits behind `develop`.

## Decisions

| Question | Decision | Why |
| --- | --- | --- |
| When to deploy | Automatically, for every `develop` commit whose Test Pipeline push run succeeded | Fixes reach the live API without anyone acting, as the AWS Release Dev did |
| How GitHub reaches the Mac | It doesn't. The Mac polls GitHub. | The repository is public. A self-hosted runner could be targeted by a fork PR's workflow. With polling, only code already merged to `develop` and green runs on the Mac. |
| Migrations | Run `pg_dump` first, then `alembic upgrade heads`, without pausing | Hands-off, and there is a restore point. Nightly backups are not set up yet. |

## Components

All of these are committed under `deployment/nous-home/`.
`deployment/AGENTS.md` and `deployment/README.md` are updated to say this is
the live deploy path. The rest of `deployment/` stays legacy.

| File | Role |
| --- | --- |
| `deploy.sh <sha>` | Deploys one exact commit. Also supports `--dry-run` and `--rollback`. |
| `poll.sh` | Finds the newest green `develop` commit and calls `deploy.sh` when it is newer than the deployed one. |
| `com.nous-home.deployer.plist` | User LaunchAgent that runs `poll.sh` every 120 s. |
| `install.sh` | Copies the scripts to `~/nous/deployer/` and loads the LaunchAgent. |

These paths are used at run time:

* `~/nous/deployer/` holds the installed copy, and that copy is what runs. A
  change to the scripts on `develop` takes effect only after `install.sh` is
  run again, so a merged commit cannot rewrite the deployer that deploys it.
* `~/nous/release/` is the deployer's own clone. It never shares a checkout
  with development worktrees.
* `~/nous/state/` holds the deployed SHA, a per-SHA failure count, and the
  lock.
* `~/nous/backups/` holds the pre-migration dumps.
* `~/nous/logs/deployer.log` is the deployer's log.

## Poll

1. Take the lock (`mkdir ~/nous/state/lock`), or exit if a deploy is running.
2. `gh run list --workflow "Test Pipeline" --branch develop --event push
   --status success --limit 1` gives the candidate SHA.
3. Exit if the candidate is the deployed SHA. Exit if the candidate is not a
   descendant of the deployed SHA, so the deployer never goes back to an older
   commit. Exit if the candidate already failed twice.
4. Run `deploy.sh <candidate>`.

## Deploy

1. In `~/nous/release`, fetch `develop` and check out the candidate SHA with
   `--detach`.
2. Render the compose file with `compose config`. Require zero matches for
   `amazonaws|rds\.|elasticache|digitalocean`, as the self-host plan requires.
3. Build `nous-home/backend:<sha>` with `GIT_SHA=<sha>`. Tag the image that is
   currently running as `nous-home/backend:previous`.
4. Run `alembic heads` in the new image and `alembic current` against the
   database. If they differ:
   * Run `pg_dump` from inside the `postgres` container to
     `~/nous/backups/pre-<sha>-<timestamp>.dump`.
   * Then run `alembic upgrade heads` in a one-off container from the new
     image.
5. Tag the new image as `nous-home/backend:local`. Run
   `compose up -d --no-build --no-deps backend celery-worker celery-beat`.
   PostgreSQL, Redis, Neo4j and SeaweedFS are not restarted.
6. Within 180 s, both `http://127.0.0.1:8000/health` and
   `https://dev-api.goodwiinz.tech/health` must return `git_sha == <sha>`, and
   the backend container must be healthy.
7. Record the deployed SHA and remove old images, keeping the last three.
   Post the commit status `nous-home/deploy` with state `success` through
   `gh api`.

## Failures

* **Steps 1–4 fail** (checkout, compose scan, build or migration): stop. The
  running containers are untouched. Post commit status `failure` and add one
  to the SHA's failure count.
* **Step 5 or 6 fails:**
  * Tag `previous` back as `local`, run `compose up` again, and confirm that
    the old `git_sha` responds.
  * Post `failure`.
  * If step 4 migrated the database, the status and the log say so and name
    the dump for a manual restore. The old image may not match the new schema.
* **A SHA fails twice:** the poller skips it until a newer green commit
  appears.
* **Manual commands:** `deploy.sh <sha>` deploys any commit, and
  `deploy.sh --rollback` goes back to `previous`.

## Testing

* `shellcheck` on `deployment/nous-home/*.sh` locally and in Lightweight
  Checks.
* `deploy.sh --dry-run <sha>` runs steps 1–4, but steps 4 and 5 make no
  changes.
* The first real deploy is current `develop`, run while the owner watches.
* A rollback drill: `NOUS_DEPLOY_FAIL_HEALTH=1 deploy.sh <sha>` forces step 6
  to fail. It must restore `previous`, and the old `git_sha` must respond.

## Prerequisites

* #2436 is merged, so the compose file is on `develop`.
* The `neo4j` and `celery-worker` containers are healthy again. Both were
  unhealthy on 2026-12-10, and the backend waits for a healthy Neo4j before it
  starts.
* `gh` on the Mac mini can post commit statuses (`repo:status` scope).

## Out of scope

* Nightly backups (self-host plan, Phase 4).
* Frontend deploys. Vercel deploys the frontend.
* Removing the AWS infrastructure (GOO-1048).
