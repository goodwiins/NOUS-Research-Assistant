# nous-home backups: design

Date: 2026-12-21. Issue: GOO-1153. Implements Phase 4 step 4 of the
[self-host plan](2026-12-01-nous-home-selfhost.md).

## Problem

The live backend keeps PostgreSQL, Neo4j and the object store in local Docker
volumes on one Mac. Nothing copies them anywhere. The only dump in the code is
the one `deploy.sh` takes before a migration, on the same disk.

## Files

| File | Role |
| --- | --- |
| `deployment/nous-home/backup.sh` | Takes one snapshot, then pushes it off-box if configured. |
| `deployment/nous-home/restore-check.sh` | Restores a snapshot into throwaway containers and compares it with the manifest. |
| `deployment/nous-home/com.nous-home.backup.plist` | LaunchAgent template: runs `backup.sh` daily at 04:30 local time. |
| `deployment/nous-home/lib.sh`, `poll.sh`, `deploy.sh`, `install.sh` | Shared settings, the deploy guard, and installation. |
| `docs/runbooks/nous-home-backup.md` | Setup, checks, and a live restore by hand. |

All scripts source `lib.sh`, use its `log`, `dk` and `compose`, and run on
macOS `/bin/bash` 3.2.

## Settings (`lib.sh`)

- `NOUS_BACKUP_MARKER="$NOUS_STATE_DIR/backing-up"`: a file holding the pid of
  `backup.sh` while it uses the live stack.
- `NOUS_BACKUP_PUSH_MARKER="$NOUS_STATE_DIR/backup-pushing"`: the same while it
  only pushes a finished snapshot off-box.
- `backup_pid` and `backup_push_pid`: print the pid in the marker and succeed
  only if it is a live bash running `backup.sh` (the same test as
  `is_deploy_pid`); fail otherwise. A marker with a dead pid is stale.
- `NOUS_NEO4J_STOPPED_FILE="$NOUS_STATE_DIR/backup-stopped-neo4j"`: the ID of
  the Neo4j container while `backup.sh` has it stopped. It outlives a SIGKILL.
- `NOUS_NIGHTLY_DIR="$NOUS_BACKUP_DIR/nightly"`, `NOUS_BACKUP_KEEP` (7),
  `NOUS_BACKUP_MIN_FREE_MB` (3072).
- `NOUS_BACKUP_ENV_FILE="$NOUS_ROOT/.env.backup"`: optional, must be mode 600.
  It holds `RESTIC_REPOSITORY`, `RESTIC_PASSWORD_FILE`, and the target's
  credentials. It is separate from `.env.nous-home` so that no storage
  credential reaches a container.

## Snapshot layout

`$NOUS_NIGHTLY_DIR/<YYYYmmddTHHMMSSZ>/`, directory mode 700, files 600. It is
written as `<name>.partial` and renamed once finished, so a directory without
that suffix is always finished. A **full** snapshot holds all three stores. An
**incomplete** one holds PostgreSQL but lacks the objects, Neo4j or both.

| Path | Content |
| --- | --- |
| `postgres.dump` | `pg_dump -Fc` from the running `postgres` service |
| `neo4j.dump` | `neo4j-admin database dump`; absent with `--skip-neo4j` or after a failure |
| `objects/` | every object in the bucket, copied through the S3 API; absent after a failure |
| `manifest.json` | see below |
| `SHA256SUMS` | `shasum -a 256` of every other file, relative paths |

`manifest.json`:

```json
{
  "version": 1,
  "created_at": "2026-12-21T09:30:00Z",
  "git_sha": "<deployed sha or empty>",
  "postgres": {
    "alembic": ["<revision>"],
    "public_tables": 185,
    "rows": {"documents": [10, 10], "chat_messages": [172, 173]}
  },
  "neo4j": {"nodes": [7, 7], "relationships": [3, 3]},
  "objects": {"count": 4, "bytes": 12345}
}
```

Each pair holds the count just before and just after that store's dump. The
app keeps writing during a backup, so a restored count is right when it lies
between the smaller and the larger number. (Not always: if a row is added before
the dump and another deleted after it, both counts can miss the restored one.
Neo4j cannot be counted while it is stopped, so this small gap stays. Then check
another snapshot.) If Neo4j cannot be counted after its dump, the second number
is `null`, and `restore-check.sh` only requires that the graph is not empty
unless the first count was 0. `neo4j` or `objects` is `null` when
the snapshot lacks that store. `rows` covers `documents`, `chat_messages` and `organizations`.

## `backup.sh [--skip-neo4j] [--no-prune]`

1. Refuse with exit 75 if a backup or a push runs. Write the marker, then check
   for a deploy, so neither can slip past the other. If a deploy runs, keep the
   marker and wait, up to 60 minutes (`NOUS_BACKUP_DEPLOY_WAIT`), then exit 75:
   launchd would not try again before the next night. The wait cannot block that
   deploy, because `deploy.sh` looks for the marker only once, right after it
   takes its lock. Remove the markers on every exit.
2. Delete any `.partial` directory from an earlier crash. Fail if free disk
   space is under `NOUS_BACKUP_MIN_FREE_MB` plus the size of the newest full
   snapshot.
3. Dump PostgreSQL, copy the objects, then dump Neo4j last. Without PostgreSQL
   the run fails. If the objects or Neo4j fail, go on without that store.
4. Write the manifest and checksums, then rename the snapshot into place. Write
   `state/last_backup`, or `state/last_incomplete_backup` for an incomplete one.
5. Delete the oldest snapshots past `NOUS_BACKUP_KEEP`. Full ones, ones without
   Neo4j, ones without the objects and ones without both count separately, so a
   store that keeps failing never pushes out the last snapshots that hold it. Match names strictly; never touch
   `pre-*.dump`, which belongs to `deploy.sh`.
6. If `NOUS_BACKUP_ENV_FILE` exists, swap the marker for the push marker, so
   that deploys can run again. Then `restic unlock` (stale locks only) and
   `restic backup` with host `nous-home` and tag `nous-home`, or
   `nous-home-incomplete` plus `lacks-neo4j`, `lacks-objects` or both. After a
   full snapshot, write
   `state/last_offbox_backup`. Without the file, log a clear
   `WARNING: no off-box copy`.
7. For each tag, `restic forget --keep-within 3d --keep-daily 7 --keep-weekly 4
   --keep-monthly 6 --prune`. `--keep-daily` alone keeps only a day's last
   snapshot, which may be the bad one. `--group-by host,tags` gives each set of
   tags the whole policy, as in step 5. Never run `restic init`; that is a setup
   step.

`--no-prune` skips the deletions in steps 5 and 7; it is for the backup before
a restore. `--start-neo4j` is for `poll.sh` only (see the deploy guard).

Exit codes: 0 ok, 1 failed with no new snapshot, 2 usage, 3 snapshot there but
the off-box push or its pruning failed (also if a store failed), 4 snapshot
there but it is incomplete, or Neo4j needs attention, 75 busy. `--skip-neo4j`
exits 0, although its snapshot counts as incomplete, unless an earlier backup
left Neo4j down and it does not come back.

Each long command has a time limit: 30 minutes, or 2 hours for each of the two
restic steps.

**Neo4j needs downtime.** Community edition cannot dump a running database.
`backup.sh` stops only the `neo4j` service, dumps with a one-off container on
the same volume, and starts it again with `compose start`. Never `up`, which
could recreate it from a newer compose file. A trap starts it again on every
exit path, including signals. If it does not start, turn healthy or answer a
query, the run logs `CRITICAL` and exits 4. A dump that was good stays, and the
snapshot counts as full.

**Objects** go through the S3 API, because a copy of a live SeaweedFS volume can
be torn. The `minio-init` service already has the AWS CLI and the credentials;
run it one-off with another entrypoint, so no secret reaches the host.

**Not covered.** Redis (queues and cache). The three stores are dumped one
after another, so a document added in between can exist in one and not another.

`.env.nous-home` holds `ENCRYPTION_MASTER_KEY`, without which encrypted
columns cannot be read. It is not copied by default. `NOUS_BACKUP_INCLUDE_ENV=true`
in `.env.backup` adds the file to the restic push only, never to the local
snapshot.

## `restore-check.sh [<snapshot-dir> | --offbox]`

Defaults to the newest finished local snapshot, full or not. `--offbox` restores
the latest full restic snapshot to a temporary directory first, and only the
snapshot's own directory, never a pushed env file. A store that is
`null` in the manifest is reported as `SKIPPED`, not as a failure.

1. Verify `SHA256SUMS`.
2. Start throwaway `pgvector/pgvector:pg17` and `neo4j:5.26-community`
   containers: names `nous-restore-check-<pid>-*`, label
   `com.nous-home.restore-check=<pid>`, an `--internal` network, no published
   ports, no named volumes, memory limits. Use plain `dk run`, never `compose`,
   so the live project cannot be touched.
3. Run `nous-home-postgres-init.sql` for the stub roles, create any other role
   that a policy in the dump names (the application role), `pg_restore
   --exit-on-error`, then compare the alembic revision, table count and rows.
4. `neo4j-admin database load`, start, then compare nodes and relationships.
5. Compare the object count and bytes.
6. Remove only what it created, on every exit path. Then write
   `state/last_restore_check`: a failed cleanup is a failed run.

Exit codes: 0 every check passed, 1 failed, 2 usage.

## Deploy guard

`poll.sh` skips a poll while `backup_pid` succeeds. `deploy.sh` checks it under
its lock, for `--from-poll`, `--dry-run` and by hand, and exits 75. A push does
not block deploys, because it no longer uses the stack. `--rollback` is never
blocked: it is an emergency path and does not touch `neo4j`.

If `NOUS_NEO4J_STOPPED_FILE` is there and neither a backup nor a deploy runs,
`poll.sh` calls `backup.sh --start-neo4j`, also while auto-deploy is paused. So
a killed backup does not leave Neo4j down until the next night. This mode never
waits: if a backup or a deploy has started meanwhile, it exits 75 at once.

## Install

`install.sh` copies the new scripts and writes the new plist. It loads the
backup agent only with `--with-backup`, so a normal reinstall never starts
nightly Neo4j downtime unasked. A reload while a backup or its push runs is
refused like one during a deploy.
