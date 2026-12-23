# Runbook: nous-home backups (GOO-1153)

Status: written 2026-12-21. On 2026-12-22 backups went live with restic 0.20.0
and Cloudflare R2, not B2. `restore-check.sh` passed for a local and an off-box
snapshot, and the first nightly run exited 0. The scripts and the backup agent
were copied in by hand, so the `install.sh` commands have not been run there.
Steps marked **(not verified)** replace live data and were written from the code
only.

`backup.sh` takes one snapshot of PostgreSQL, the object store and Neo4j, and
pushes it off this Mac when a target is set up. Scripts, exit codes and state
files: [`deployment/nous-home/README.md`](../../deployment/nous-home/README.md).
Design: [2026-12-21 design](../plans/2026-12-21-nous-home-backups-design.md).

Until step 1 is done, every copy is on the same disk as the data.

## 1. Set up the off-box copy (once)

1. Install restic: `brew install restic`.
2. Create a private bucket for backups only, and a key that can read, write
   and delete in that bucket only.
3. Create the repository password:

   ```bash
   (umask 077; openssl rand -base64 32 > ~/nous/.restic-password)
   ```

   Store this password in a password manager, away from this Mac, now. Without
   it nobody can read the backups. A copy only on this Mac is lost with it.
   Store the bucket's name and key there too.
4. Create the settings file, then edit it:

   ```bash
   (umask 077; touch ~/nous/.env.backup)
   chmod 600 ~/nous/.env.backup
   ```

   It is shell syntax: `NAME=value` lines, with quotes around a value that
   holds special characters. `backup.sh` refuses it unless its mode is 600.

   Backblaze B2, through its S3-compatible API (which restic recommends over
   its native B2 backend):

   ```bash
   RESTIC_REPOSITORY="s3:https://s3.<region>.backblazeb2.com/<bucket>/nous-home"
   RESTIC_PASSWORD_FILE="$HOME/nous/.restic-password"
   AWS_ACCESS_KEY_ID="<application key id>"
   AWS_SECRET_ACCESS_KEY="<application key>"
   AWS_DEFAULT_REGION="<region>"
   ```

   With B2, also set the bucket's lifecycle rule to keep only the last version
   of each file, or pruned data still takes up space.

   Cloudflare R2: the same five settings, with these two changed. Any other
   S3-compatible store takes its own endpoint and region.

   ```bash
   RESTIC_REPOSITORY="s3:https://<account id>.r2.cloudflarestorage.com/<bucket>/nous-home"
   AWS_DEFAULT_REGION="auto"
   ```

   `.env.nous-home` holds `ENCRYPTION_MASTER_KEY`. Without that key, encrypted
   columns in a restored database cannot be read. Either store the file in the
   password manager as well, or add `NOUS_BACKUP_INCLUDE_ENV=true` here to
   include it in the encrypted off-box copy (never in the local snapshot).
5. Create the repository. `backup.sh` never does this.

   ```bash
   (set -a; . ~/nous/.env.backup; set +a; restic init)
   ```

## 2. Take and check a first backup

Neo4j is down while it is dumped. From an up-to-date `develop` checkout, copy
the scripts (this loads nothing):

```bash
deployment/nous-home/install.sh --no-load
```

Then take the backup, and expect `exit 0`:

```bash
~/nous/deployer/backup.sh; echo "exit $?"
tail -n 30 ~/nous/logs/deployer.log
cat ~/nous/state/last_backup ~/nous/state/last_offbox_backup
(set -a; . ~/nous/.env.backup; set +a; restic snapshots --host nous-home)
```

Both state files must name the snapshot you just took. Exit 3 means that the
local snapshot is there but the push failed. Exit 4 means that the
snapshot is there, but it is incomplete (it lacks the objects or Neo4j), or
Neo4j needs attention: it did not come back as it should. The log says which.

If restic keeps saying that the repository is locked, make sure that no
`backup.sh` or `restic` runs on any machine, then remove every lock:
`(set -a; . ~/nous/.env.backup; set +a; restic unlock --remove-all)`.
`backup.sh` removes only stale locks, before each push.

Then prove that it restores. This uses throwaway containers and about 1 GB of
memory, and never touches the live stack. The first command checks the newest
local snapshot, the second the newest full off-box one:

```bash
~/nous/deployer/restore-check.sh
~/nous/deployer/restore-check.sh --offbox
```

It also exits 0 for a store that the snapshot lacks, so look for `SKIPPED`.

## 3. Turn on the nightly run

Use the backup-only mode from this checkout. It installs the nightly job
and a recovery job that checks for interrupted Neo4j dumps every two minutes.
It leaves any existing auto-deploy job and plist alone. On a host previously
set up by the older installer, check both the loaded job and
`~/Library/LaunchAgents/com.nous-home.deployer.plist` before relying on
deployment being off. The last command starts one backup immediately.

```bash
deployment/nous-home/install.sh --with-backup
launchctl print "gui/$(id -u)/com.nous-home.backup-recovery" | head
launchctl print "gui/$(id -u)/com.nous-home.backup" | head
launchctl kickstart "gui/$(id -u)/com.nous-home.backup"
```

It runs daily at 04:30 local time. A run missed while the Mac sleeps starts at
wake-up; one missed while it is off is skipped. If a deploy is running, the
backup waits for it, up to 60 minutes. After that it exits 75, and there is no
backup until the next night. An explicit `install.sh --with-deploy`
leaves both backup jobs alone. To stop the nightly run for this login, use
`launchctl bootout "gui/$(id -u)/com.nous-home.backup"`.

Nothing sends an alert when a backup fails, so look regularly:

- Weekly: `cat ~/nous/state/last_backup ~/nous/state/last_offbox_backup`. Both
  must be from the last day (UTC). They name full snapshots only. If they are
  old and `~/nous/state/last_incomplete_backup` is recent, the nightly run ends
  with exit 4: PostgreSQL is saved, but the objects or Neo4j are not. Find the
  reason with `grep '\[backup\]' ~/nous/logs/deployer.log`. A `CRITICAL` line
  there means that Neo4j needs attention, even if the snapshot is full. If the
  log has no end for the last run, Docker may hang: `backup.sh` then waits for
  it, and no later backup or deploy starts. Restarting Colima should end the wait.
- Monthly: `~/nous/deployer/restore-check.sh --offbox`, and
  `(set -a; . ~/nous/.env.backup; set +a; restic check --read-data-subset=10%)`.

## 4. Restore live by hand

**This replaces live data, and everything written after the snapshot is lost.**
Restore only the stores you need. The three stores of one snapshot belong
together: a document's row, its file and its graph nodes.

The container names below are the usual ones. Confirm them first with
`docker --context colima-nous-home ps -a`. Run every step in the same terminal.

### Prepare

1. Use `deployment/nous-home/install.sh --no-load` if the manual deploy
   script is missing. Record which jobs are enabled and whether deployment is
   already paused. Pause deployment and continue only after exit 0.

   ```bash
   ~/nous/deployer/deploy.sh --pause "restoring a backup"
   ```

2. Record each job separately before stopping it for this login. Check
   that the saved plist exists for each loaded job. Keep this shell open
   through the restore so you can restart just those jobs afterwards.

   ```bash
   domain="gui/$(id -u)"
   nightly=com.nous-home.backup
   recovery=com.nous-home.backup-recovery
   agents="$HOME/Library/LaunchAgents"
   nightly_loaded=0
   recovery_loaded=0
   if launchctl print "$domain/$nightly" >/dev/null 2>&1; then nightly_loaded=1; fi
   if launchctl print "$domain/$recovery" >/dev/null 2>&1; then recovery_loaded=1; fi
   if [ "$nightly_loaded" = 1 ]; then launchctl bootout "$domain/$nightly"; fi
   if [ "$recovery_loaded" = 1 ]; then launchctl bootout "$domain/$recovery"; fi
   ```

   If either bootout fails, stop here and confirm both jobs are unloaded
   before proceeding.

3. Take a fresh backup of the current state, however broken it is. If Neo4j is
   the broken part, add `--skip-neo4j`.

   ```bash
   ~/nous/deployer/backup.sh --no-prune; echo "exit $?"
   ```

   Never leave out `--no-prune` here. A normal run deletes old snapshots, here
   and off-box, and could delete the one you want to restore. The nightly runs
   after the restore prune again: off-box, they keep everything for 3 days, then
   only the last snapshot of each day, which can be this broken one.

   On exit 75 it took no snapshot, because another backup, its push or a deploy
   still runs. Wait for that to end, then run the command again. On exit 1 there
   is no snapshot either: copy the data some other way before you go on.

   After exit 0, 3 or 4 there is a local snapshot. Prove that it restores,
   because it is your only way back:

   ```bash
   BEFORE="$(ls -d ~/nous/backups/nightly/*Z | tail -n 1)"; echo "$BEFORE"
   ~/nous/deployer/restore-check.sh "$BEFORE"; echo "exit $?"
   ```

   The name must be the one you just took. Do not overwrite a store that says
   `SKIPPED` or `FAIL` here: first save a copy of it some other way, such as
   its Docker volume with its container stopped.
4. Choose the snapshot. Not `latest`: that is the one you just took.

   ```bash
   ls ~/nous/backups/nightly
   SNAP="$HOME/nous/backups/nightly/<name>"
   ```

   Or fetch one from off-box. `restic snapshots` shows its ID and its path. One
   tagged `nous-home-incomplete` lacks a store, which `lacks-objects` or
   `lacks-neo4j` names.

   ```bash
   (set -a; . ~/nous/.env.backup; set +a; restic snapshots --host nous-home)
   SNAP="$HOME/nous/restore/<name>"
   (umask 077; set -a; . ~/nous/.env.backup; set +a; restic restore "<id>:<path of the snapshot>" --target "$SNAP")
   ```

5. Prove that it restores: `~/nous/deployer/restore-check.sh "$SNAP"`. Go on
   only if it exits 0 and no store you want to restore says `SKIPPED`.
6. Stop the application:

   ```bash
   docker --context colima-nous-home stop nous-home-backend-1 nous-home-celery-worker-1 nous-home-celery-beat-1
   ```

### PostgreSQL (not verified)

`--single-transaction` makes it all or nothing: on an error, the database stays
as it was. `PGOPTIONS` turns off parallel index builds: the live container has
only 64 MB of shared memory, and a parallel vector index build can need more.
`restore-check.sh` gives its container more, so it does not show this.

```bash
docker --context colima-nous-home exec -i nous-home-postgres-1 sh -c 'PGOPTIONS="-c max_parallel_maintenance_workers=0" pg_restore --clean --if-exists --single-transaction -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$SNAP/postgres.dump"
```

A table that a later migration added is not in the dump, so it stays. If it
references a restored table, the restore stops with a dependency error. Drop
that table first, then run the command again.

### Neo4j (not verified)

The database must be stopped, and the load runs in a one-off container on the
same volume. This must print the volume that `run` uses below:

```bash
docker --context colima-nous-home inspect --format '{{range .Mounts}}{{.Destination}} {{.Name}}{{println}}{{end}}' nous-home-neo4j-1
```

If a backup left its state file behind, the recovery job or an installed
`poll.sh` can start Neo4j even while deployment is paused. Remove the file, then wait for a start that is already under way:

```bash
rm -f ~/nous/state/backup-stopped-neo4j; while pgrep -f 'backup.sh --start-neo4j' >/dev/null; do sleep 1; done
```

Stop, load and start. Each step runs only if the one before it worked:

```bash
docker --context colima-nous-home stop -t 120 nous-home-neo4j-1 &&
  docker --context colima-nous-home run --rm -i --init --pull never --network none --hostname localhost --user neo4j:neo4j -v nous-home_neo4j_data:/data --entrypoint neo4j-admin neo4j:5.26-community database load neo4j --from-stdin --overwrite-destination=true < "$SNAP/neo4j.dump" &&
  docker --context colima-nous-home start nous-home-neo4j-1
echo "exit $?"
```

If it does not print `exit 0`, go no further and leave the application stopped:
the graph may be half loaded. Fix the cause and run it again, or load
`$BEFORE/neo4j.dump` the same way.

Users and passwords are in Neo4j's `system` database. The dump does not contain
it, and the load leaves it alone.

### Objects (not verified)

This writes every object of the snapshot back and overwrites newer versions.
Objects that are not in the snapshot stay. `$SNAP` must be under your home
folder, which the Docker VM can see.

```bash
NOUS_ENV_FILE="$HOME/nous/.env.nous-home" docker --context colima-nous-home compose \
  -f "$HOME/nous/release/config/docker-compose/docker-compose.nous-home.yml" \
  --project-directory "$HOME/nous/release" --env-file "$HOME/nous/.env.nous-home" \
  run --rm --no-deps -T -v "$SNAP/objects:/backup:ro" --entrypoint /bin/sh minio-init \
  -c 'aws --endpoint-url http://minio:9000 s3 cp --recursive --only-show-errors /backup "s3://$S3_BUCKET"'
```

### Start again (not verified)

1. Redeploy the live commit by hand. This works while auto-deploy is paused.
   It migrates a database from an older schema, re-syncs the grants of the
   [application role](app-database-role.md) if that is on, and starts the
   application:

   ```bash
   ~/nous/deployer/deploy.sh "$(cat ~/nous/state/deployed_sha)"; echo "exit $?"
   ```

2. Check `curl -fsS http://127.0.0.1:8000/health`, sign in, and open a restored
   document and thread.
3. On the original Mac, reload each previously loaded job from its saved
   plist. If recovery was the only active job, the nightly job stays off.
   Confirm any requested recovery job loaded successfully before continuing.

   ```bash
   if [ "$recovery_loaded" = 1 ]; then launchctl bootstrap "$domain" "$agents/$recovery.plist"; fi &&
     if [ "$nightly_loaded" = 1 ]; then launchctl bootstrap "$domain" "$agents/$nightly.plist"; fi
   ```

   Skip this block on a new Mac. If you added the pause during preparation,
   run `~/nous/deployer/deploy.sh --resume`. This removes the pause without
   installing a deployment agent. Leave an earlier pause in place. Enabling
   jobs on a new host is a separate decision after the restore is verified.

To undo the restore, repeat it for the same stores with `SNAP="$BEFORE"`, the
snapshot from "Prepare", step 3. For the objects, that puts back every old
version but deletes nothing: an object that only the restore brought in stays in
the bucket. After PostgreSQL is back too, no document refers to it. To list
those objects, run this before you change `SNAP`. Both snapshots must have an
`objects` folder, or the list is wrong:

```bash
LC_ALL=C comm -13 <(cd "$BEFORE/objects" && find . -type f | LC_ALL=C sort) <(cd "$SNAP/objects" && find . -type f | LC_ALL=C sort)
```

### On a new Mac

**Take no backup, and load no backup agent, until the restore is finished and
checked.** A backup of the empty stack would go off-box next to the good
snapshots, and its pruning could delete some of them. So use `install.sh --no-load`
to copy the scripts, and skip steps 2 and 3 of "Prepare".

Bring up the stack, then restore all three stores from an off-box snapshot. You
need the restic password, the target's credentials and `.env.nous-home`. If
that file was included in the off-box copy, `<path>` is its original absolute
path:

```bash
(umask 077; set -a; . ~/nous/.env.backup; set +a; restic dump --host nous-home --tag nous-home latest "<path>" > ~/nous/.env.nous-home)
```

## Not covered

- **Redis**: queues and cache. Jobs that were queued are lost.
- **One point in time**: the three stores are dumped one after another. A
  document added during the backup can be in one store and not in another.
- **`.env.nous-home`**, unless `NOUS_BACKUP_INCLUDE_ENV=true`.
- **Object metadata**: only names and contents are kept. A restored object gets
  a content type guessed from its name.
- **Accounts and sign-in**: Supabase cloud holds those.
- **Secrets on this Mac**: the Cloudflare tunnel's and `gh`'s credentials,
  `.env.backup` and the restic password.
- **PostgreSQL roles**: `pg_dump` saves grants, not the roles. On a new server,
  create the [application role](app-database-role.md) before you restore.
