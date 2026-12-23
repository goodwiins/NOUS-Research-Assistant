# deployment/nous-home — auto-deploy and backups on the Mac mini

These scripts keep the nous-home Mac mini, which runs the live NOUS backend, on
the newest `develop` commit whose Test Pipeline push run succeeded. The stack
is the Compose project `nous-home` in the Colima profile `nous-home` (Docker
context `colima-nous-home`). It is served at `dev-api.goodwiinz.tech` through
a Cloudflare tunnel. Its compose file,
`config/docker-compose/docker-compose.nous-home.yml`, arrives with PR #2436.
Design: [2026-12-10 design](../../docs/plans/2026-12-10-nous-home-auto-deploy-design.md)
(GOO-1051).

`backup.sh` copies the stack's data every night, and `restore-check.sh` proves
that a copy restores. Setup, checks and a live restore:
[backup runbook](../../docs/runbooks/nous-home-backup.md). Design:
[2026-12-21 design](../../docs/plans/2026-12-21-nous-home-backups-design.md)
(GOO-1153).

| File | What it does |
| --- | --- |
| `poll.sh` | The deployer agent runs it every 120 s. It asks GitHub for the newest green `develop` commit, and runs `deploy.sh` if that commit is new, is on `develop` and moves forward along it. It also starts Neo4j again if a killed backup left it stopped. It always exits 0. |
| `deploy.sh` | Deploys one commit. It refuses to run without `HEALTH_EXPOSE_BUILD_SHA=true`. It checks out the commit, scans the rendered compose config for AWS or DigitalOcean endpoints, and builds `nous-home/backend:<sha>`. If migrations are pending, it runs `pg_dump` and then `alembic upgrade heads`. With the optional application role (below), it then runs the LangGraph schema setup as the owner. It restarts `backend`, `celery-worker` and `celery-beat`, and waits until `/health` reports the new `git_sha`, `backend` and `celery-worker` report healthy, and `celery-beat` runs without restarting. If any step after the switch fails, it rolls back. It does not start on a nearly full disk, and it frees space after each deploy ([Disk space](#disk-space)). |
| `monitor.py` | Checks Compose services, requests repairs, writes Prometheus metrics and sends local macOS notifications. The deployer installer includes it. |
| `lib.sh` | Settings (most are overridable by env, such as `NOUS_ROOT`) and helpers that the other scripts source. |
| `backup.sh` | The backup agent runs it daily at 04:30. It writes one snapshot (PostgreSQL, the objects, Neo4j) to `~/nous/backups/nightly/`, keeps the newest 7 full ones (and 7 of each incomplete kind), and pushes it off-box with `restic` if `~/nous/.env.backup` exists. Neo4j is down while it is dumped; `--skip-neo4j` avoids that and leaves Neo4j out. |
| `restore-check.sh` | Restores a snapshot into throwaway containers and compares it with the snapshot's manifest. It never touches the live stack. |
| `recover-neo4j.sh` | The recovery agent checks every 120 seconds for a stopped Neo4j container after an interrupted backup. It works without a deployer. |
| `install.sh` | Copies the selected scripts and shared library to `~/nous/deployer/`. Writes and reloads only the requested agents. |
| `com.nous-home.*.plist` | Templates for the deployer, nightly backup and backup recovery agents. The installer fills in `NOUS_ROOT`. |

The agents run the installed copies in `~/nous/deployer/`. Choose a mode each
time you install. A bare `install.sh` or `--force` alone exits 2. Use
`--with-deploy` for the former deployer-only command. Use both flags if you
previously relied on `--with-backup` to enable deployment too. Each mode leaves
unselected agents and their saved plists alone. On a machine set up with the
old installer, check for existing plists even if the agents are unloaded.
A saved plist can start its job at the next login.

Tests: `tests/unit/scripts/test_nous_home_deployer.py`,
`test_nous_home_backup.py` and `test_nous_home_restore_check.py`.

## Prerequisites

| Requirement | Check |
| --- | --- |
| The env file `~/nous/.env.nous-home` exists (`chmod 600`) and turns on `HEALTH_EXPOSE_BUILD_SHA`. The last assignment wins; `true`, `1` or `yes` in any case, optionally quoted or after `export`. Without it, `deploy.sh` fails before switching. | `deploy.sh --dry-run <sha>`: its first check is this flag, and it never prints the file. |
| `gh` is logged in with the `repo` scope, which posting commit statuses needs. | `gh auth status` |
| Colima is running and has the `colima-nous-home` context. | `docker --context colima-nous-home info` |
| Optional: off-box backups. `restic` is installed and `~/nous/.env.backup` (`chmod 600`) names an initialized repository. Without the file, snapshots stay on this Mac only. | [Backup runbook](../../docs/runbooks/nous-home-backup.md) |
| The compose file from #2436 is on `develop`. | `git ls-tree origin/develop config/docker-compose/docker-compose.nous-home.yml` |
| Optional: the application role (GOO-454). With `APP_DATABASE_URL` and `APP_DB_ROLE` in the env file, `backend`, `celery-worker` and `celery-beat` log in as that role; migrations, the LangGraph setup (which re-syncs the role's grants on every deploy) and `pg_dump` keep the owner login. Unset, nothing changes. Set them only after the role exists: [runbook](../../docs/runbooks/app-database-role.md). | `deploy.sh --dry-run <sha>` fails if `APP_DATABASE_URL` is set without `APP_DB_ROLE`, or logs in as another user than `APP_DB_ROLE`. |

## Commands

To paste these into zsh, comments included, run `setopt interactivecomments`
first. Without it, zsh passes the comment to the script as arguments.

```bash
deployment/nous-home/install.sh --no-load                   # install only; never touches launchd
~/nous/deployer/deploy.sh --dry-run "$(git rev-parse origin/develop)"
~/nous/deployer/deploy.sh "$(git rev-parse origin/develop)"  # deploy by hand (full 40-char sha)
~/nous/deployer/deploy.sh --rollback                         # previous image; pauses auto-deploy
~/nous/deployer/deploy.sh --pause "restoring a backup"       # pause, then wait for a running deploy
~/nous/deployer/deploy.sh --resume                           # let poll.sh deploy again
deployment/nous-home/install.sh --with-deploy                # auto-deploy only
deployment/nous-home/install.sh --with-backup                # nightly backup and recovery only
deployment/nous-home/install.sh --with-backup --with-deploy  # enable both
~/nous/deployer/backup.sh                                    # back up now; Neo4j is down for its dump
~/nous/deployer/backup.sh --skip-neo4j                       # back up now without Neo4j
~/nous/deployer/backup.sh --no-prune                         # delete no older snapshot: use before a restore
~/nous/deployer/restore-check.sh                             # test the newest local snapshot
~/nous/deployer/restore-check.sh --offbox                    # test the newest full off-box snapshot
launchctl print "gui/$(id -u)/com.nous-home.deployer"        # is the deployer agent loaded?
launchctl print "gui/$(id -u)/com.nous-home.backup"          # is the backup agent loaded?
launchctl print "gui/$(id -u)/com.nous-home.backup-recovery" # is recovery loaded?
launchctl bootout "gui/$(id -u)/com.nous-home.deployer"      # stop the deployer agent
launchctl bootout "gui/$(id -u)/com.nous-home.backup"        # stop the nightly backups
tail -f ~/nous/logs/deployer.log
grep -E 'exited|giving up|FAILED|rolled back|deployed' ~/nous/logs/deployer.log
```

`--no-load` copies all scripts without writing plists or calling launchctl.
An already loaded job will use the updated scripts on its next run.
The backup agent stops Neo4j briefly during each nightly dump. Its recovery
agent can only restart a container recorded by an interrupted backup. Its
first check happens on the two-minute timer so the installer can finish
loading the nightly job before recovery takes the backup lock.

Each deploy posts a `nous-home/deploy` commit status on GitHub: `pending`,
then `success` or `failure`.

## Exit codes

| Script | 0 | 1 | 2 | 75 |
| --- | --- | --- | --- | --- |
| `deploy.sh` | recovery check completed or skipped, deployed (warnings after the switch included), dry run passed, rolled back by hand, paused with no deploy running, resumed, or skipped by `--from-poll` (too little free disk space included) | inspection failed, deploy failed (rolled back where possible), or a `--rollback` that failed halfway | usage, including a SHA that is not 40 hex characters | another deploy holds the lock, or is just taking it; a backup runs, or the disk has too little free space (`--dry-run` included, `--rollback` not); or `--pause` timed out while a deploy still runs (auto-deploy stays paused) |
| `install.sh` | selected jobs installed or scripts copied | `launchctl bootstrap` failed twice, so the agent that the message names is not loaded; or `NOUS_ROOT` contains `& < > \| \` | missing mode, unknown flag or `--no-load` combined with another mode or `--force` | a deploy holds the lock or a backup runs, so the installer refused the reload |
| `poll.sh` | always | | | |
| `backup.sh` | the snapshot is there, and pushed if off-box is set up | failed; no new snapshot | usage | another backup or its push is running, or a deploy still ran after 60 minutes |
| `restore-check.sh` | every check passed (a store that the snapshot lacks is reported as `SKIPPED`) | a check failed, or could not run | usage | |

`backup.sh` has two more. 4: the snapshot is there, but it is incomplete, or
Neo4j needs attention (it did not come back as it should; the log says
`CRITICAL`), or its `last_*` state file could not be written. 3: the snapshot is there, but the off-box push or its pruning
failed. 3 hides a 4, so check the log for both.

An unexpected command failure inside `deploy.sh` exits with that command's
code, not only 1; the log names the failing line. `poll.sh` counts every exit
code except 0 and 75 as a failure. `--from-poll` is for `poll.sh` only: under
the lock, it re-checks the pause, the failure count and `install.sh`'s marker,
which may have changed since `poll.sh` looked.

Once the new version is verified live, `deploy.sh` writes `deployed_sha`
after recording the verified release for recovery. A later bookkeeping step that fails (the `:previous` tag, pruning) only
logs a `WARNING` and adds a note such as "rollback target may be stale" to the
success status.

Reloading the deployer agent kills a running `poll.sh` and its `deploy.sh`,
even in the middle of the switch. Reloading the backup agent kills its running
`backup.sh`. Without `--force`, `install.sh` therefore refuses to reload while
a deploy, a backup or its push runs. Adding `--force` reloads the selected
agents even if doing so kills a running job. During a deployer reload, the installer
holds `~/nous/state/installing`, so no poll starts a deploy in between. It
removes the marker on every exit, and `poll.sh` removes one older than 10
minutes (`NOUS_INSTALL_STALE`), which a crashed install left behind.

A deploy and a backup never use the stack together. `backup.sh` writes its marker,
`~/nous/state/backing-up`, and then looks for a deploy; `deploy.sh` takes its
lock and then looks for the marker. A `backup.sh` that finds a deploy keeps its
marker and waits, up to 60 minutes (`NOUS_BACKUP_DEPLOY_WAIT`, in seconds). A
`deploy.sh` that finds the marker exits 75. A dry run is refused as well, because it changes the checkout whose compose
file `backup.sh` reads. The one exception is `--rollback`, the emergency path:
a running backup does not block it. Once only the off-box push is left,
`backup.sh` swaps its marker for `~/nous/state/backup-pushing`, and deploys can
run again.

## Service recovery and reporting

Every two minutes, before asking GitHub for a new release, the poller runs
`deploy.sh --recover` if a deployed commit is recorded. The check runs under
the deploy lock and skips pauses, deployer installs and active backups. The
existing interrupted-backup recovery for Neo4j still runs while paused.
Use `deploy.sh --pause` before maintenance and wait for it to finish before
removing containers. A check can change the clean, private release clone
back to the deployed commit after a dry run or a failed build.

The check covers the backend, both Celery services, Postgres, Redis, Neo4j
and object storage. It ignores one-off jobs and `minio-init`. It restarts
a running container only when Docker reports it unhealthy. A stopped or
starting container is left alone. If a service is missing, the deployer
requests only that service, without builds, pulls or dependency restarts.
A replacement application container requires both the deployed image SHA and
the same environment file as the last verified switch. The first successful
deployment after this upgrade enables app recreation. After editing the
environment, deploy the full release to apply the changes together.
Every repair marks named volumes external, even when repairing an app that
depends on a store. A missing volume needs investigation before restoring
data. If Compose left a container created but never started, only a container
marked by recovery for the current revision is eligible to resume.

Each service can receive one repair request every 15 minutes, including
failed attempts. A later poll confirms health. Repair failures do not
consume a release retry or prevent a new green commit from deploying.
Repair requests and their results appear in `~/nous/logs/deployer.log`.
A successful check means the inspection completed. Review each service's
health separately.

The deployer sends local notifications via `osascript` for deployments,
rollbacks, repair attempts, health recovery and changes in check availability.
Set `NOUS_NOTIFY=0` in the deployer's environment to silence them. macOS
notification settings and an active GUI session determine delivery.
Notification failures are logged and leave the deploy result unchanged.

`~/nous/state/nous_home.prom` is an atomic Prometheus textfile for a
textfile collector. It also holds the repair timestamps, so preserve it
across restarts. No network listener is required. Read it with
`cat ~/nous/state/nous_home.prom` and check the following metrics.

- `nous_home_deploys_total`, `nous_home_deploy_last_success`,
  `nous_home_deploy_last_duration_seconds` and `nous_home_deploy_last_timestamp_seconds`
  cover completed release attempts. Dry runs and skipped releases are excluded.
- `nous_home_auto_rollbacks_total` tracks automatic rollback outcomes.
  Manual rollbacks have separate `nous_home_rollback*` metrics.
- `nous_home_check_last_success` and `nous_home_check_last_timestamp_seconds`
  show the latest inspection result and the last completed inspection time.
- `nous_home_service_healthy`, `nous_home_repairs_total` and
  `nous_home_repair_last_timestamp_seconds` track each service. A repair
  marked `requested` still needs a healthy observation.

## Disk space

The VM's disk is a sparse file on the Mac, so a build can fill the Mac's own
disk. That breaks the VM's disk and Docker's image store, the running image
included.

- **Before a deploy or a dry run**, `deploy.sh` checks the volume that holds
  `~/.colima` (or `COLIMA_HOME`). Below `NOUS_DEPLOY_MIN_FREE_MB` it first
  removes old images, prunes the build cache and trims the VM's disk as below,
  because failed deploys and dry runs leave images and cache behind. If there is
  still too little space, it logs `NOT DEPLOYING` and stops. The running stack
  and the rollback images are then unchanged, and it posts no commit status and
  counts no failure. `--rollback`, `--pause` and `--resume` skip this check,
  because they build nothing.
- **After a verified deploy**, it removes old images, prunes the BuildKit cache
  to `NOUS_BUILD_CACHE_KEEP`, and runs `fstrim` in the VM so that macOS gets
  the freed blocks back. The trim runs only if the Docker context is a Colima
  one and `colima` is on `PATH`. A clean-up that fails logs a `WARNING` and
  changes nothing else. A failed deploy or a dry run does not clean up after
  itself.

Both clean-ups hold the deploy lock, and the one after a deploy starts once the
`success` status is posted. It normally takes seconds, but if Docker or
`colima ssh` hangs, it can take about 2 minutes (twice `NOUS_RECLAIM_TIMEOUT`).
In that time `--rollback` exits 75 without doing anything. Run
`deploy.sh --pause "<reason>"` first: it needs no lock, keeps later polls from
deploying, and waits for the running `deploy.sh` to end. Once it exits 0, run
`deploy.sh --rollback`.

| Setting | Default | Why |
| --- | --- | --- |
| `NOUS_DEPLOY_MIN_FREE_MB` | `15360` | A cold build writes 6-8 GB. The rest is room for a `pg_dump` and for macOS. `0` turns the check off. |
| `NOUS_BUILD_CACHE_KEEP` | `10gb` | Cache that no image uses. It fits two builds of the 2.6 GB dependency layer, the build tools and a download cache. BuildKit's own limit on this VM is about 74 GiB. |
| `NOUS_KEEP_IMAGES` | `2` | The two newest builds, which can include a failed or dry-run one. The rollback pair does not depend on this number: `:local`, `:previous` and `:rollback` keep their images. An older build that a container still uses is kept too. |
| `NOUS_RECLAIM_TIMEOUT` | `60` | Whole seconds before the cache prune, or the trim, is stopped. A trim took under 1 s and a 23 GB prune a few seconds. With a value such as `5m`, the clean-up is skipped with a `WARNING`. |

These are settings of the scripts, not of the containers: `lib.sh` has the
defaults, and the environment of `deploy.sh` or `poll.sh` overrides them. They
have no effect in `~/nous/.env.nous-home`.

## What happens on failure

| Situation | What the deployer does | What you do |
| --- | --- | --- |
| A step fails before the switch: the env flag, fetch, compose scan, build, `pg_dump`, migration or (with the application role) the LangGraph setup | The old containers keep running and the status is `failure`. If a migration failed, the status and the log name the pre-migration dump. | Read the log. |
| The new version fails after the switch | Auto-rollback: the running image is tagged back and the previous commit's compose file is started. The status reads `rolled back to <sha>` or `ROLLBACK NOT VERIFIED`. If the database was migrated, it stays migrated, and the status names the dump. Auto-deploy is not paused. | Check `/health`. Restore the dump only if the old version cannot run on the new schema, and pause first (see below). |
| `deploy.sh` exits with anything but 0 or 75 | `poll.sh` logs `deploy.sh <sha> exited <rc>; failure N/2` and writes `~/nous/state/failures/<sha>`. It tries the commit once more, then logs `giving up on <sha>`. A newer green commit is still deployed. | To retry a commit it gave up on: `rm ~/nous/state/failures/<sha>`. |
| `deploy.sh --rollback` | First writes `~/nous/state/paused` and marks the current commit failed twice. Then it starts the `:previous` image and checks `/health` for the commit that image was built from. If that fails halfway, it logs `ROLLBACK FAILED`, exits 1 and stays paused. | `deploy.sh --resume` once a fix is on `develop`. |
| `deploy.sh --pause [reason]` | Writes `~/nous/state/paused` without a lock, then waits until no deploy runs: 0 once idle, or 75 after `NOUS_PAUSE_WAIT` (1800 s), still paused. It changes nothing else. | `deploy.sh --resume`. |
| Paused | `poll.sh` checks for interrupted backups and skips deployment. | `deploy.sh --resume`. |
| The backend already runs the commit being deployed (a redeploy, or a deploy killed after the switch) | `deploy.sh` keeps `:previous` and `previous_sha` as they are, so a rollback never "returns" to the same commit. | Nothing. |
| A power loss or SIGKILL during a deploy | The deploy stops where it was. `:local` may point at an untested build; the next deploy clears a stale lock. | Before any manual `compose up`, run `deploy.sh <deployed_sha>` or `deploy.sh --rollback`. A manual `compose up` without `-f config/docker-compose/docker-compose.nous-home.app-role.yml` starts the app services on the owner login. |
| The running backend's image is gone: Docker deleted it after it lost its last name (Docker's containerd image store does that even while containers run it) | `deploy.sh` fails before building, and the status reads `the running image is gone`. Nothing changes. | Deploy once by hand without a rollback target: `NOUS_ALLOW_NO_ROLLBACK=1 ~/nous/deployer/deploy.sh <sha>`. Later deploys name the running image first and keep it. |
| The Mac has less free disk space than `NOUS_DEPLOY_MIN_FREE_MB` | `deploy.sh` removes old images, prunes the build cache and trims the VM's disk. If that is not enough, it logs `NOT DEPLOYING <sha>: only N MB free` and leaves the stack as it is. No failure is counted, and `poll.sh` tries again at every poll. | Free some space on the Mac. If the log has a `WARNING` that a clean-up failed, run it by hand, in this order: `docker --context colima-nous-home buildx prune -f --max-used-space 10gb`, then `colima ssh -p nous-home -- sudo fstrim -v /var/lib/docker`. The trim gives back only what Docker has already freed. |
| Docker or Colima is unreachable (for example, at login) | `poll.sh` logs `docker (colima-nous-home) unreachable; will retry next poll`. No failure is counted. | Start Colima if it does not come up. |
| GitHub is unreachable, or a deploy or a backup is already running | `poll.sh` logs it and tries again next poll. No failure is counted. | Nothing. |
| The green commit is not on `develop` (a force-push or abandoned history), older than the deployed one, or not a descendant of it | `poll.sh` skips it for good. When the deployed commit is not on `develop` (a PR branch, or a rollback target), any newer green `develop` commit replaces it. | Nothing. |
| A backup fails (exit 1), its push fails (3), or the snapshot is incomplete or Neo4j needs attention (4) | `backup.sh` logs `FAILED` or `ERROR`. After exit 1 it removes the unfinished snapshot; after 3 or 4 the snapshot stays. It starts Neo4j again on every exit path; if that does not work, it logs `CRITICAL`. Snapshots that lack a store are pruned separately, by what they lack, so they never push out the last ones that hold it. Nothing sends an alert. | `grep '\[backup\]' ~/nous/logs/deployer.log`, then the [backup runbook](../../docs/runbooks/nous-home-backup.md). |
| A power loss or SIGKILL during a backup | The marker's pid is dead, so it blocks nothing. If Neo4j was left stopped, the recovery agent starts it again. An installed deploy poller also checks for this while paused. The next `backup.sh` removes the unfinished snapshot. | If neither recovery nor the deployer is loaded, check the container before starting it manually with `docker --context colima-nous-home start nous-home-neo4j-1`. |

## State on the Mac mini

All paths sit under `NOUS_ROOT`, which defaults to `~/nous`.

| Path | What it holds |
| --- | --- |
| `~/nous/.env.nous-home` | Runtime secrets (`chmod 600`, never in Git). |
| `~/nous/.env.backup` | Optional: the off-box target and its credentials (`chmod 600`, never in Git). Never passed to a container. |
| `~/nous/deployer/` | The installed scripts that the agents run. |
| `~/nous/release/` | The deployer's own clone of the repository. |
| `~/nous/state/verified_release` | Commit and SHA-256 digest of the environment file at the last verified app switch. Recovery can restore a stale deployment record if both the local image and running API confirm this commit. |
| `~/nous/state/deployed_sha`, `previous_sha` | The live commit, and the commit `--rollback` returns to. |
| `~/nous/state/failures/<sha>` | Failed deploys of that commit; `2` means it is skipped. |
| `~/nous/state/paused` | Present after `--rollback` or `--pause`; `poll.sh` does nothing until `--resume`. |
| `~/nous/state/lock/pid` | The pid of the running `deploy.sh`. A lock whose pid is not a running `deploy.sh` is stale. A lock with no valid pid is stale only after 30 s (`NOUS_LOCK_STALE`), because a deploy may have just made it. A stale lock is renamed aside, then removed. |
| `~/nous/state/installing` | Present during a deployer reload. |
| `~/nous/state/backing-up`, `backup-pushing` | The pid of `backup.sh` while it uses the stack, and while it only pushes off-box. A marker whose pid is not a running `backup.sh` is stale and blocks nothing. |
| `~/nous/state/backup-stopped-neo4j` | The Neo4j container that `backup.sh` has stopped. The backup recovery agent and any installed poller check this marker. |
| `~/nous/state/last_backup`, `last_offbox_backup` | The name of the last full snapshot, and of the last full one pushed off-box. |
| `~/nous/state/last_incomplete_backup` | The name of the last snapshot that lacks the objects or Neo4j, `--skip-neo4j` included. |
| `~/nous/state/last_restore_check` | Time, source, snapshot and result of the last `restore-check.sh`. |
| Images `nous-home/backend:local`, `:<sha>`, `:previous`, `:rollback` | `:local` is what Compose runs; `:<sha>` one per build (the newest 2 kept, `NOUS_KEEP_IMAGES`); `:previous` is what `--rollback` returns to; `:rollback` names the image that ran when the last deploy began. Docker's containerd image store deletes an image once no name points at it, so `deploy.sh` names the running image `:rollback` (and the old `:local` `:pre-build`, until `:local` is settled) before each build. |
| `~/nous/backups/` | `pre-<sha12>-<time>.dump` files (`pg_dump -Fc`) taken before each migration. `backup.sh` never deletes these. |
| `~/nous/backups/nightly/<YYYYmmddTHHMMSSZ>/` | One snapshot each (UTC). A name ending in `.partial` is unfinished. |
| `~/nous/logs/deployer.log` | The log of all these scripts. `poll.sh` moves it to `deployer.log.1` past 20 MB (`NOUS_LOG_MAX_BYTES`), but never during a deploy or a backup. |
| `~/nous/logs/deployer.launchd.log`, `backup.launchd.log`, `backup-recovery.launchd.log` | Each agent's stdout and stderr. |

## Restoring a pre-migration backup

The restore replaces the database's contents. To restore a nightly snapshot,
Neo4j or the objects, use the [backup runbook](../../docs/runbooks/nous-home-backup.md).

1. Pause first, or the poller retries the commit and migrates again:
   `~/nous/deployer/deploy.sh --pause "restoring a backup"`. Go on only once
   it exits 0: it waits for a running deploy, such as a migration, to finish.
   Exit 75 means a deploy still runs.
2. Confirm the container names with `docker --context colima-nous-home ps`.
   The postgres one is usually `nous-home-postgres-1`.
3. Stop the backend and Celery containers with
   `docker --context colima-nous-home stop <names>`.
4. Restore the dump:

   ```bash
   docker --context colima-nous-home exec -i nous-home-postgres-1 sh -c 'PGOPTIONS="-c max_parallel_maintenance_workers=0" pg_restore --clean --if-exists -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < ~/nous/backups/pre-SHA12-TIME.dump
   ```

   `PGOPTIONS` turns off parallel index builds, which can need more than the
   container's 64 MB of shared memory.

5. With the application role on: a dump taken before the role existed has no
   grants for it. Run the role's sync SQL again before starting the app
   services ([runbook](../../docs/runbooks/app-database-role.md), step 1,
   without `--create-role`).
6. Start them again with `docker --context colima-nous-home start <names>`.
   Run `deploy.sh --resume` once a fix is on `develop`.
