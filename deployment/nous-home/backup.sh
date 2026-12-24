#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Take one snapshot of the nous-home data: PostgreSQL, the object store and
# Neo4j. Push it off-box with restic when NOUS_BACKUP_ENV_FILE exists.
#
#   backup.sh                  full snapshot; Neo4j is down while it is dumped
#   backup.sh --skip-neo4j     no Neo4j downtime and no Neo4j dump
#   backup.sh --no-prune       delete no older snapshot, here or off-box
#   backup.sh --start-neo4j    poll.sh only: start Neo4j again if a backup was
#                              killed while it was down; takes no snapshot
#
# A snapshot always holds PostgreSQL. If the objects or Neo4j fail, the rest is
# still published and pushed, with null for that store in the manifest.
#
# Exit codes: 0 ok, 1 failed, 2 usage, 3 the local snapshot is there but the
# off-box push failed, 4 the snapshot is there but it is incomplete, or Neo4j
# needs attention, 75 another backup is running, or a deploy did not finish in
# time.
# Design: docs/plans/2026-12-21-nous-home-backups-design.md
set -Eeuo pipefail
umask 077
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
NOUS_LOG_TAG=backup

# Neo4j needs more than Docker's default 10 s to shut down cleanly, and
# neo4j-admin refuses to dump a store that was killed.
NEO4J_STOP_TIMEOUT=120
STEP_LIMIT="${NOUS_BACKUP_STEP_LIMIT:-1800}"  # seconds for one long command
PUSH_LIMIT="${NOUS_BACKUP_PUSH_LIMIT:-7200}"  # the same for restic
BUSY_WAIT="${NOUS_BACKUP_BUSY_WAIT:-15}"      # seconds for a --start-neo4j run to finish
DEPLOY_WAIT="${NOUS_BACKUP_DEPLOY_WAIT:-3600}"  # seconds for a running deploy to finish
# On the dump container, with the Compose project name as its value.
DUMP_LABEL=com.nous-home.backup-dump
# One line "nodes, relationships" after a header line. The password stays in
# the environment, never in an argument list.
NEO4J_COUNT_QUERY='MATCH (n) WITH count(n) AS nodes OPTIONAL MATCH ()-[r]->() RETURN nodes, count(r)'

SKIP_NEO4J=0
NO_PRUNE=0
START_ONLY=0      # 1 for --start-neo4j
MARKER_HELD=0
PUSHING=0         # 1 once the snapshot is published and the push has begun
EXPECTED_EXIT=0   # 1 once the script itself has chosen its exit code
SIGNALLED=0
ERR_LINE=""
CHILD=""          # pid and process group of the running long command
HELPER=""         # name of the one-off container that may be running
PROJECT=""        # Compose project name, used to name one-off containers
PARTIAL=""        # snapshot directory while it is incomplete
FAILED_STORES=""  # stores that should be in the snapshot and are not
NEO4J_ALERT=0     # 1 if Neo4j did not come back as it should
NEO4J_CID=""
DUMP_STDERR=""    # pending Neo4j diagnostics until the dump finishes or is interrupted
NEO4J_DOWN=0      # 1 from just before the stop until Neo4j runs again
NEO4J_STOPPING=0  # 1 while the stop command has not returned

usage() {
  printf 'usage: backup.sh [--skip-neo4j] [--no-prune]\n' >&2
  exit 2
}

finish_with() {  # exit-code: leave with a code this script chose
  EXPECTED_EXIT=1
  exit "$1"
}

fail() {
  log "FAILED: $*"
  finish_with 1
}

# --- signals and cleanup ---------------------------------------------------

run_child() {  # seconds command...: run it with a time limit, open to signals
  # bash runs a trap only after a foreground command ends, and macOS has no
  # timeout(1). So run it in the background, as a process group that can be
  # stopped as a whole, and look at it between short sleeps.
  local limit="$1" deadline=$((SECONDS + $1)) rc=0
  shift
  set -m
  "$@" </dev/null &
  CHILD=$!
  set +m
  while kill -0 "$CHILD" 2>/dev/null; do
    if ((SECONDS >= deadline)); then
      log "ERROR: a command ran longer than ${limit}s; stopping it"
      stop_child
      return 124
    fi
    sleep 0.2
  done
  wait "$CHILD" || rc=$?
  CHILD=""
  return "$rc"
}

stop_child() {
  local i grace=2
  [[ -n "$CHILD" ]] || return 0
  # A killed restic leaves its lock in the repository: give it time to clean
  # up, unless Neo4j is still waiting to be started.
  if [[ "$PUSHING" == 1 && "$NEO4J_DOWN" == 0 ]]; then grace=30; fi
  kill -TERM -- "-$CHILD" 2>/dev/null || true
  for ((i = 0; i < grace * 10; i++)); do
    kill -0 -- "-$CHILD" 2>/dev/null || break
    sleep 0.1
  done
  kill -KILL -- "-$CHILD" 2>/dev/null || true
  wait "$CHILD" 2>/dev/null || true
  CHILD=""
}

remove_helper() {
  # Killing the docker client can leave its container running, and a dump
  # container that still holds the store would keep Neo4j from starting.
  [[ -n "$HELPER" ]] || return 0
  dk rm -f "$HELPER" >/dev/null 2>&1 || true
  HELPER=""
}

log_dump_stderr() {
  # A signal can end run_child before the normal log step. Only read dump
  # stderr here: .out also holds database results and object names.
  local pending="$DUMP_STDERR"
  DUMP_STDERR=""
  [[ -n "$pending" && -s "$pending" ]] || return 0
  grep -v '^Files: ' "$pending" >>"$NOUS_LOG_FILE" || true
}

on_signal() {  # name
  SIGNALLED=1
  if [[ "$PUSHING" == 1 ]]; then
    log "ERROR: stopped by SIG$1 during the off-box push; the local snapshot is there"
    finish_with 3
  fi
  log "FAILED: stopped by SIG$1"
  finish_with 1
}

on_exit() {
  local rc=$?
  trap - EXIT ERR
  trap '' INT TERM HUP  # nothing may interrupt the restart of Neo4j
  set +e
  if [[ "$rc" != 0 && "$EXPECTED_EXIT" == 0 ]]; then
    log "FAILED: unexpected error (exit $rc at ${ERR_LINE:-an unknown line})"
    rc=1
  fi
  stop_child
  log_dump_stderr
  remove_helper
  # One more try. rc is not 0 here: main exits with 4 or 3 when Neo4j is still
  # down at its end, and any other way to this line is a failure or a signal.
  if [[ "$NEO4J_DOWN" == 1 ]]; then start_neo4j; fi
  if [[ -n "$PARTIAL" ]]; then remove_snapshot_dir "$PARTIAL"; fi
  if [[ "$MARKER_HELD" == 1 ]]; then
    drop_marker "$NOUS_BACKUP_PUSH_MARKER"
    drop_marker "$NOUS_BACKUP_MARKER"
  fi
  exit "$rc"
}

# --- the markers -----------------------------------------------------------

drop_marker() {  # marker: remove it if it is this run's
  if [[ "$(cat "$1" 2>/dev/null || true)" == "$$" ]]; then rm -f "$1"; fi
}

busy() {  # message
  rm -f "$NOUS_BACKUP_MARKER.$$"
  log "$1"
  finish_with 75
}

claim_marker() {  # new-file [stale-pid]: publish only if the marker is unchanged
  # Serialize both first claims and stale replacements on the state directory.
  # One rename publishes a complete pid even where hard links are unavailable.
  local rc=0
  python3 -I - "$NOUS_BACKUP_MARKER" "$@" <<'PY' || rc=$?
import fcntl, os, sys

marker, mine = sys.argv[1:3]
expected = sys.argv[3] if len(sys.argv) == 4 else None
folder = os.open(os.path.dirname(marker), os.O_RDONLY)
fcntl.flock(folder, fcntl.LOCK_EX)
try:
    with open(marker, encoding="utf-8", errors="surrogateescape") as fh:
        current = fh.read().rstrip("\n")
except FileNotFoundError:
    current = None
if current != expected:
    sys.exit(75)
os.replace(mine, marker)
PY
  if ((rc != 0 && rc != 75)); then
    rm -f "$1"
    fail "could not claim the backup marker"
  fi
  return "$rc"
}

take_marker() {
  local pid stale i=0 mine="$NOUS_BACKUP_MARKER.$$"
  mkdir -p "$NOUS_STATE_DIR"
  # poll.sh's --start-neo4j holds the marker for a few seconds. That must not
  # cost the nightly backup.
  while [[ "$START_ONLY" == 0 ]] && ((i < BUSY_WAIT)) && backup_pid >/dev/null; do
    i=$((i + 1))
    sleep 1
  done
  printf '%s\n' "$$" >"$mine"
  if ! claim_marker "$mine"; then
    stale="$(cat "$NOUS_BACKUP_MARKER" 2>/dev/null || true)"
    if is_script_pid "$stale" backup.sh; then busy "another backup (pid $stale) is running"; fi
    claim_marker "$mine" "$stale" || busy "lost a race for the backup marker"
    log "cleared a stale backup marker (pid ${stale:-none})"
  fi
  rm -f "$mine"
  MARKER_HELD=1
  # A push writes its marker before it gives this one up, so look for it only
  # now. It no longer touches the stack, so --start-neo4j may go ahead.
  if [[ "$START_ONLY" == 0 ]] && pid="$(backup_push_pid)"; then
    busy "another backup (pid $pid) is still pushing off-box"
  fi
  wait_for_deploy
}

wait_for_deploy() {
  # deploy.sh takes its lock and then looks for our marker, once. So a deploy
  # that is past that look does not notice this wait, and any other deploy
  # backs off. launchd would not try again before the next night.
  local pid deadline=$((SECONDS + DEPLOY_WAIT)) waiting=0
  while pid="$(deploy_lock_pid)"; do
    if [[ "$START_ONLY" == 1 ]]; then busy "a deploy (pid $pid) is running"; fi
    if ((SECONDS >= deadline)); then
      busy "a deploy (pid $pid) still runs after ${DEPLOY_WAIT}s; not backing up"
    fi
    if ((waiting == 0)); then log "waiting for the running deploy (pid $pid) to finish"; fi
    waiting=1
    sleep 1
  done
}

hand_over() {  # only the push is left: let deploys run, keep out other backups
  # Without the second marker, keep the first and do not push.
  write_state "${NOUS_BACKUP_PUSH_MARKER##*/}" "$$" || {
    log "ERROR: could not write ${NOUS_BACKUP_PUSH_MARKER##*/}; not pushing"
    return 1
  }
  drop_marker "$NOUS_BACKUP_MARKER"
}

# --- snapshot directories --------------------------------------------------

is_snapshot_name() { [[ "$1" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; }

is_snapshot() {  # path -> true for a real directory with a snapshot's name
  is_snapshot_name "${1##*/}" && [[ -d "$1" && ! -L "$1" ]]
}

is_full() { [[ -f "$1/neo4j.dump" && -d "$1/objects" ]]; }  # snapshot-dir

snapshot_kind() {  # snapshot-dir -> full, or the stores that it lacks
  local kind=""
  if [[ ! -f "$1/neo4j.dump" ]]; then kind=lacks-neo4j; fi
  if [[ ! -d "$1/objects" ]]; then kind="${kind:+$kind,}lacks-objects"; fi
  printf '%s\n' "${kind:-full}"
}

remove_snapshot_dir() {  # path: only a real snapshot directory of ours
  local name="${1##*/}"
  is_snapshot_name "${name%.partial}" || return 0
  [[ "$1" == "$NOUS_NIGHTLY_DIR/$name" && -d "$1" && ! -L "$1" ]] || return 0
  rm -rf -- "$1" || log "WARNING: could not remove $1"
}

remove_stale_partials() {
  # This run holds the marker, so no other backup is writing one of these.
  local dir name
  for dir in "$NOUS_NIGHTLY_DIR"/*.partial; do
    name="${dir##*/}"
    if is_snapshot_name "${name%.partial}" && [[ -d "$dir" && ! -L "$dir" ]]; then
      log "removing the incomplete snapshot $name"
      remove_snapshot_dir "$dir"
    fi
  done
}

prune_snapshots() {  # current-snapshot-dir
  # Snapshots that lack different stores count separately, so that a store that
  # keeps failing never pushes out the last snapshots that hold it. The glob
  # sorts by name, which is by age. The current snapshot counts as one of the
  # kept, and stays even if the clock went backwards.
  local kind dir i excess old
  for kind in full lacks-neo4j lacks-objects lacks-neo4j,lacks-objects; do
    old=()
    excess=$((-NOUS_BACKUP_KEEP))
    for dir in "$NOUS_NIGHTLY_DIR"/*; do
      is_snapshot "$dir" || continue
      [[ "$(snapshot_kind "$dir")" == "$kind" ]] || continue
      excess=$((excess + 1))
      if [[ "$dir" != "$1" ]]; then old+=("$dir"); fi
    done
    for ((i = 0; i < excess; i++)); do
      log "removing the old snapshot ${old[i]##*/} ($kind)"
      remove_snapshot_dir "${old[i]}"
    done
  done
}

check_disk_space() {
  # Room for a snapshot as large as the newest full one (without any, the
  # newest), on top of the reserve.
  local dir free last="" full="" need="$NOUS_BACKUP_MIN_FREE_MB"
  for dir in "$NOUS_NIGHTLY_DIR"/*; do
    is_snapshot "$dir" || continue
    last="$dir"
    if is_full "$dir"; then full="$dir"; fi
  done
  if [[ -n "$last" ]]; then
    need=$((need + $(du -sk "${full:-$last}" | awk '{print int($1 / 1024)}')))
  fi
  free="$(df -Pk "$NOUS_NIGHTLY_DIR" | awk 'NR == 2 {print int($4 / 1024)}')"
  [[ "$free" =~ ^[0-9]+$ ]] || fail "could not read the free disk space"
  if ((free < need)); then
    fail "only $free MB free; a backup needs $need MB (NOUS_BACKUP_MIN_FREE_MB plus the size of the last snapshot)"
  fi
  log "$free MB free"
}

file_bytes() { wc -c <"$1" | tr -d '[:space:]'; }

# --- PostgreSQL ------------------------------------------------------------

POSTGRES_FACTS_SQL="
SELECT json_build_object(
  'alembic', (SELECT coalesce(json_agg(version_num ORDER BY version_num), '[]'::json)
              FROM public.alembic_version),
  'public_tables', (SELECT count(*) FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_type = 'BASE TABLE'),
  'rows', json_build_object(
    'documents', (SELECT count(*) FROM public.documents),
    'chat_messages', (SELECT count(*) FROM public.chat_messages),
    'organizations', (SELECT count(*) FROM public.organizations)))::jsonb"

postgres_facts() {  # sets PG_FACTS: JSON with alembic, public_tables and rows
  # shellcheck disable=SC2016  # expanded inside the postgres container
  run_child "$STEP_LIMIT" compose exec -T postgres sh -c \
    'exec psql -X -q -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"' \
    sh "$POSTGRES_FACTS_SQL" >"$PARTIAL/.out" 2>>"$NOUS_LOG_FILE" ||
    fail "could not count the PostgreSQL rows"
  PG_FACTS="$(cat "$PARTIAL/.out")"
}

dump_postgres() {
  postgres_facts
  PG_BEFORE="$PG_FACTS"
  # shellcheck disable=SC2016  # expanded inside the postgres container
  run_child "$STEP_LIMIT" compose exec -T postgres sh -c \
    'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
    >"$PARTIAL/postgres.dump" 2>>"$NOUS_LOG_FILE" || fail "pg_dump failed"
  [[ -s "$PARTIAL/postgres.dump" ]] || fail "pg_dump wrote an empty file"
  postgres_facts
  PG_AFTER="$PG_FACTS"
  log "postgres.dump: $(file_bytes "$PARTIAL/postgres.dump") bytes; $PG_AFTER"
}

# --- objects ---------------------------------------------------------------

check_objects() {  # listing-file objects-dir -> "count bytes" of the copy
  # Every object listed both before and after the copy must be on disk under
  # its exact name and size. That catches a folder the Docker VM cannot see,
  # and two keys that differ only by case on a case-insensitive disk.
  python3 -I - "$1" "$2" <<'PY'
import json, os, sys

listing, root = sys.argv[1:]
with open(listing, encoding="utf-8") as fh:
    text = fh.read().strip()
decoder = json.JSONDecoder()
before, end = decoder.raw_decode(text)
after, end = decoder.raw_decode(text[end:].lstrip())
# A zero-byte key ending in "/" is a folder marker; the AWS CLI skips it.
before, after = (
    {key: size for key, size in part or [] if not (key.endswith("/") and size == 0)}
    for part in (before, after)
)
have = {}
for folder, _, names in os.walk(root):
    for name in names:
        path = os.path.join(folder, name)
        have[os.path.relpath(path, root)] = os.path.getsize(path)
missing = [k for k, size in before.items() if after.get(k) == size and have.get(k) != size]
if missing:
    sys.exit("%d of %d objects are missing or have the wrong size" % (len(missing), len(before)))
print(len(have), sum(have.values()))
PY
}

copy_objects() {  # fails if the copy is not whole; the caller then drops it
  local listing="$PARTIAL/.out" result
  mkdir "$PARTIAL/objects"
  HELPER="$PROJECT-backup-objects-$$"
  # sync, retried: an object deleted between its listing and its download
  # fails the first pass.
  # shellcheck disable=SC2016  # expanded inside the one-off container
  run_child "$STEP_LIMIT" compose run --rm --no-deps -T --name "$HELPER" \
    -v "$PARTIAL/objects:/backup" --entrypoint /bin/sh minio-init -c '
      set -eu
      s3="aws --endpoint-url http://minio:9000"
      list() {
        $s3 s3api list-objects-v2 --bucket "$S3_BUCKET" \
          --query "Contents[].[Key, Size]" --output json
      }
      list
      n=1
      until $s3 s3 sync --only-show-errors "s3://$S3_BUCKET" /backup >&2; do
        [ "$n" -lt 3 ] || exit 1
        n=$((n + 1))
        sleep 2
      done
      list' >"$listing" 2>>"$NOUS_LOG_FILE" || {
    remove_helper
    log "ERROR: could not copy the objects"
    return 1
  }
  HELPER=""
  result="$(check_objects "$listing" "$PARTIAL/objects" 2>>"$NOUS_LOG_FILE")" || {
    log "ERROR: the object copy is not complete (is $NOUS_BACKUP_DIR shared with the Docker VM?)"
    return 1
  }
  OBJECT_COUNT="${result% *}"
  OBJECT_BYTES="${result#* }"
  log "objects: $OBJECT_COUNT files, $OBJECT_BYTES bytes"
}

# --- Neo4j -----------------------------------------------------------------

neo4j_state() { dk inspect --format '{{.State.Status}}{{if .State.Health}} {{.State.Health.Status}}{{end}}' "$NEO4J_CID" 2>/dev/null; }

neo4j_running() { [[ "$(neo4j_state)" == running* ]]; }

wait_neo4j_healthy() {
  local deadline=$((SECONDS + NOUS_HEALTH_TIMEOUT))
  while ((SECONDS <= deadline)); do
    if [[ "$(neo4j_state)" == "running healthy" ]]; then return 0; fi
    sleep "$NOUS_HEALTH_INTERVAL"
  done
  return 1
}

start_neo4j() {
  # compose start, never up: up could recreate the container from a newer
  # compose file. docker start is the fallback when compose itself fails,
  # for example on a release checkout that is changing.
  local i
  if [[ "$NEO4J_STOPPING" == 1 ]]; then
    # The daemon finishes a stop it has begun. Starting before that would do
    # nothing, and Neo4j would then go down for good.
    compose stop -t "$NEO4J_STOP_TIMEOUT" neo4j >>"$NOUS_LOG_FILE" 2>&1 || true
    NEO4J_STOPPING=0
  fi
  for ((i = 1; i <= 3; i++)); do
    compose start neo4j >>"$NOUS_LOG_FILE" 2>&1 ||
      dk start "$NEO4J_CID" >>"$NOUS_LOG_FILE" 2>&1 || true
    if neo4j_running; then break; fi
    sleep 1
  done
  if ! neo4j_running; then
    log "CRITICAL: Neo4j is still down; start it with: docker --context $NOUS_DOCKER_CONTEXT start ${NEO4J_CID:0:12}"
    return 1
  fi
  rm -f "$NOUS_NEO4J_STOPPED_FILE"
  NEO4J_DOWN=0
  # After a signal, launchd kills this script soon, and --start-neo4j holds up
  # poll.sh: neither can wait.
  if [[ "$SIGNALLED" == 1 || "$START_ONLY" == 1 ]]; then
    log "started Neo4j again; its health was not checked"
    return 0
  fi
  if ! wait_neo4j_healthy; then
    log "CRITICAL: Neo4j was started but is not healthy after ${NOUS_HEALTH_TIMEOUT}s"
    return 1
  fi
  log "Neo4j is up and healthy again"
}

remove_leftover_dumps() {
  # A dump container that outlived its backup.sh still holds the store. Take
  # only one that has both our label and our exact name.
  local project names name
  project="$(dk inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' \
    "$NEO4J_CID" 2>/dev/null)" || return 0
  [[ -n "$project" ]] || return 0
  names="$(dk ps -a --filter "label=$DUMP_LABEL=$project" --format '{{.Names}}' 2>/dev/null)" || return 0
  for name in $names; do
    if [[ "${name%-*}" == "$project-backup-neo4j" && "${name##*-}" =~ ^[0-9]+$ ]]; then
      log "removing the leftover dump container $name"
      dk rm -f "$name" >/dev/null 2>&1 || true
    fi
  done
}

recover_neo4j() {  # an earlier run was killed between the stop and the start
  local state age
  [[ -f "$NOUS_NEO4J_STOPPED_FILE" ]] || return 0
  NEO4J_CID="$(cat "$NOUS_NEO4J_STOPPED_FILE")"
  state="$(dk ps -a --no-trunc --filter "id=$NEO4J_CID" --format '{{.State}}' 2>/dev/null)" || {
    log "ERROR: an earlier backup may have left Neo4j stopped, but docker is unreachable"
    return 1
  }
  if [[ "$state" == running ]]; then
    # The daemon may still be finishing the killed run's stop. Keep the file
    # until that stop must be over, so that a later run looks again.
    age="$(age_seconds "$NOUS_NEO4J_STOPPED_FILE")" || age=0
    if ((age <= NEO4J_STOP_TIMEOUT + 60)); then return 0; fi
  fi
  if [[ -z "$state" || "$state" == running ]]; then  # replaced, or up already
    rm -f "$NOUS_NEO4J_STOPPED_FILE"
    return 0
  fi
  log "an earlier backup left Neo4j stopped; starting it"
  remove_leftover_dumps
  NEO4J_DOWN=1
  start_neo4j
}

neo4j_counts() {  # sets NEO4J_COUNTS to "nodes relationships"
  local out
  # shellcheck disable=SC2016  # expanded inside the neo4j container
  run_child "$STEP_LIMIT" compose exec -T neo4j sh -c \
    'NEO4J_PASSWORD="${NEO4J_AUTH#neo4j/}" exec cypher-shell -u neo4j --format plain "$1"' \
    sh "$NEO4J_COUNT_QUERY" >"$PARTIAL/.out" 2>>"$NOUS_LOG_FILE" || return 1
  out="$(tail -n 1 "$PARTIAL/.out" | tr -d ' \r')"
  [[ "$out" =~ ^[0-9]+,[0-9]+$ ]] || return 1
  NEO4J_COUNTS="${out/,/ }"
}

dump_neo4j() {  # fails without a good dump; the caller then drops the file
  local volume image before rc=0
  NEO4J_CID="$(compose ps -a -q neo4j 2>>"$NOUS_LOG_FILE")" || NEO4J_CID=""
  if [[ -z "$NEO4J_CID" ]] || ! neo4j_running; then
    log "ERROR: the neo4j service is not running"
    return 1
  fi
  if ! neo4j_counts; then
    log "ERROR: could not count the Neo4j nodes; Neo4j was not stopped"
    return 1
  fi
  before="$NEO4J_COUNTS"
  volume="$(dk inspect --format \
    '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$NEO4J_CID")" || volume=""
  image="$(dk inspect --format '{{.Image}}' "$NEO4J_CID")" || image=""
  if [[ -z "$volume" || -z "$image" ]]; then
    log "ERROR: could not find the Neo4j volume and image; Neo4j was not stopped"
    return 1
  fi

  log "stopping Neo4j for its dump"
  write_state "${NOUS_NEO4J_STOPPED_FILE##*/}" "$NEO4J_CID" || return 1
  NEO4J_STOPPING=1
  NEO4J_DOWN=1
  if run_child "$STEP_LIMIT" compose stop -t "$NEO4J_STOP_TIMEOUT" neo4j >>"$NOUS_LOG_FILE" 2>&1; then
    NEO4J_STOPPING=0
    # Plain docker run on the same volume and image: it needs no secret and no
    # network. The image's entrypoint runs the server as neo4j and gives /data
    # to that user, so the dump runs as neo4j too and leaves no root files.
    # The builder cannot reopen process substitutions through /dev/fd.
    HELPER="$PROJECT-backup-neo4j-$$"
    DUMP_STDERR="$PARTIAL/.neo4j-stderr"
    run_child "$STEP_LIMIT" dk run --rm --init --name "$HELPER" --label "$DUMP_LABEL=$PROJECT" \
      --pull never --network none --hostname localhost --memory 1g --user neo4j:neo4j \
      -v "$volume:/data" --entrypoint neo4j-admin "$image" \
      database dump neo4j --to-stdout \
      >"$PARTIAL/neo4j.dump" 2>"$DUMP_STDERR" || rc=$?
    log_dump_stderr
    remove_helper
    if ((rc != 0)); then
      log "ERROR: the Neo4j dump failed (exit $rc)"
    elif [[ ! -s "$PARTIAL/neo4j.dump" ]]; then
      log "ERROR: the Neo4j dump is empty"
      rc=1
    fi
  else
    log "ERROR: could not stop Neo4j"
    rc=1
  fi
  # From here on, trouble with Neo4j does not make a good dump worse. Without
  # a second count, writes between the first one and the stop are not bounded,
  # and the manifest holds null for it.
  NEO4J_COUNTS=""
  if ! start_neo4j; then  # it logs why
    NEO4J_ALERT=1
  elif ((rc == 0)) && ! neo4j_counts; then
    log "CRITICAL: Neo4j is up again but does not answer a query"
    NEO4J_ALERT=1
  fi
  ((rc == 0)) || return 1
  NEO4J_BEFORE="$before"
  NEO4J_AFTER="$NEO4J_COUNTS"
  log "neo4j.dump: $(file_bytes "$PARTIAL/neo4j.dump") bytes; nodes and relationships: ${NEO4J_AFTER:-$before before the dump, not counted after it}"
}

# --- manifest and checksums ------------------------------------------------

write_manifest() {  # created-at
  local git_sha
  git_sha="$(read_state deployed_sha)"
  is_sha "$git_sha" || git_sha=""
  python3 -I - "$1" "$git_sha" "$PG_BEFORE" "$PG_AFTER" "$NEO4J_BEFORE" "$NEO4J_AFTER" \
    "$OBJECT_COUNT" "$OBJECT_BYTES" >"$PARTIAL/manifest.json" <<'PY'
import json, sys

created, sha, pg_before, pg_after, neo_before, neo_after, count, size = sys.argv[1:]
before, after = json.loads(pg_before), json.loads(pg_after)
if (before["alembic"], before["public_tables"]) != (after["alembic"], after["public_tables"]):
    sys.exit("the database schema changed during the dump")
neo4j = objects = None
if neo_before:
    after_counts = map(int, neo_after.split()) if neo_after else (None, None)
    pairs = zip(map(int, neo_before.split()), after_counts)
    neo4j = dict(zip(("nodes", "relationships"), map(list, pairs)))
if count:
    objects = {"count": int(count), "bytes": int(size)}
json.dump(
    {
        "version": 1,
        "created_at": created,
        "git_sha": sha,
        "postgres": {
            "alembic": after["alembic"],
            "public_tables": after["public_tables"],
            "rows": {name: [n, after["rows"][name]] for name, n in before["rows"].items()},
        },
        "neo4j": neo4j,
        "objects": objects,
    },
    sys.stdout,
    indent=2,
)
print()
PY
}

write_checksums() {
  (
    cd "$PARTIAL"
    # -print0: an object's key may hold spaces or quotes.
    find . -type f ! -path ./SHA256SUMS -print0 | LC_ALL=C sort -z |
      xargs -0 shasum -a 256 >SHA256SUMS
  )
}

# --- the off-box copy ------------------------------------------------------

file_mode() {  # path -> its permission bits, for example 600
  # python3, not stat: stat's flags differ between macOS and Linux.
  python3 -I -c 'import os, stat, sys; print("%o" % stat.S_IMODE(os.stat(sys.argv[1]).st_mode))' "$1"
}

with_offbox_env() {  # command...: run it with the settings in the env file
  # Always runs in run_child's subshell, so nothing leaks into this script.
  # The file is shell syntax. Its errors could quote a secret: drop them.
  set +u
  set -a
  # Under set -e, bash 3.2 exits on a failing line in a sourced file, even in
  # front of "||", so an exit trap reports it.
  trap 'log "ERROR: ${NOUS_BACKUP_ENV_FILE##*/} is not valid shell syntax (NAME=value lines)"' EXIT
  # shellcheck source=/dev/null
  . "$NOUS_BACKUP_ENV_FILE" >/dev/null 2>&1 || exit 1
  trap - EXIT
  set +a
  set -u
  "$@"
}

check_offbox_settings() {
  if [[ -z "${RESTIC_REPOSITORY:-}" ]]; then
    log "ERROR: RESTIC_REPOSITORY is not set in ${NOUS_BACKUP_ENV_FILE##*/}"
    return 1
  fi
  if [[ -z "${RESTIC_PASSWORD_FILE:-}" ]]; then
    log "ERROR: RESTIC_PASSWORD_FILE is not set in ${NOUS_BACKUP_ENV_FILE##*/}"
    return 1
  fi
  if [[ ! -f "$RESTIC_PASSWORD_FILE" || ! -r "$RESTIC_PASSWORD_FILE" || ! -s "$RESTIC_PASSWORD_FILE" ]]; then
    log "ERROR: RESTIC_PASSWORD_FILE does not name a readable, non-empty file"
    return 1
  fi
}

run_restic() {  # arguments...: log its errors, without a login in a URL
  # sed outlives a SIGTERM to the group: restic must be able to write its last
  # message, or it dies of SIGPIPE before it has removed its lock.
  { restic "$@" 2>&1 >/dev/null | (
    trap '' INT TERM HUP
    exec sed 's#://[^/@[:space:]]*@#://***@#g' >>"$NOUS_LOG_FILE"
  ); } 2>/dev/null
}

restic_backup() {  # snapshot-dir tag...
  local paths=("$1") tags=() tag
  shift
  for tag in "$@"; do tags+=(--tag "$tag"); done
  check_offbox_settings || return 1
  if [[ "${NOUS_BACKUP_INCLUDE_ENV:-}" == true ]]; then
    if [[ ! -r "$NOUS_ENV_FILE" ]]; then
      log "ERROR: NOUS_BACKUP_INCLUDE_ENV is true but ${NOUS_ENV_FILE##*/} is not readable"
      return 1
    fi
    paths+=("$NOUS_ENV_FILE")
    log "including ${NOUS_ENV_FILE##*/} in the off-box copy"
  fi
  # Plain unlock removes only the locks of dead processes. One that a killed
  # run left would block this push or its pruning.
  run_restic unlock --quiet || log "WARNING: restic could not look for stale locks"
  run_restic backup --quiet "${tags[@]}" --host nous-home "${paths[@]}"
}

restic_forget() {
  # --group-by: every snapshot has its own path, and restic groups by path
  # unless told otherwise. Each would be alone in its group and kept forever.
  # --keep-within: --keep-daily alone drops an earlier snapshot of the same
  # day. Each set of tags is a group of its own and gets the whole policy. So
  # an incomplete snapshot displaces neither a full one nor one that lacks
  # another store.
  local tag
  for tag in nous-home nous-home-incomplete; do
    run_restic forget --quiet --tag "$tag" --host nous-home --group-by host,tags \
      --keep-within 3d --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune || return 1
  done
}

push_offbox() {  # snapshot-dir: fails if the off-box copy is not in order
  local mode kind tags
  if [[ ! -e "$NOUS_BACKUP_ENV_FILE" && ! -L "$NOUS_BACKUP_ENV_FILE" ]]; then
    log "WARNING: no off-box copy (${NOUS_BACKUP_ENV_FILE##*/} does not exist)"
    return 0
  fi
  mode="$(file_mode "$NOUS_BACKUP_ENV_FILE" 2>/dev/null)" || mode="unreadable"
  if [[ ! -f "$NOUS_BACKUP_ENV_FILE" || "$mode" != 600 ]]; then
    log "ERROR: ${NOUS_BACKUP_ENV_FILE##*/} must be a file with mode 600 (it is $mode); not using it"
    return 1
  fi
  if ! command -v restic >/dev/null 2>&1; then
    log "ERROR: restic is not installed or not on PATH"
    return 1
  fi
  kind="$(snapshot_kind "$1")"
  tags=(nous-home)
  if [[ "$kind" != full ]]; then
    # Unquoted on purpose: one more tag for each store that it lacks.
    # shellcheck disable=SC2206
    tags=(nous-home-incomplete ${kind//,/ })
  fi
  PUSHING=1
  hand_over || return 1
  log "pushing the snapshot off-box"
  if ! run_child "$PUSH_LIMIT" with_offbox_env restic_backup "$1" "${tags[@]}"; then
    log "ERROR: the off-box push failed"
    return 1
  fi
  if [[ "$kind" == full ]] && ! write_state last_offbox_backup "${1##*/}"; then
    log "ERROR: the snapshot is off-box, but last_offbox_backup could not be written"
    return 1
  fi
  if [[ "$NO_PRUNE" == 0 ]] && ! run_child "$PUSH_LIMIT" with_offbox_env restic_forget; then
    log "ERROR: the snapshot is off-box, but restic could not prune old ones"
    return 1
  fi
  log "pushed ${1##*/} off-box"
}

# --- main ------------------------------------------------------------------

main() {
  local stamp snapshot created pg_cid recovered=1 state last rc=0
  PG_BEFORE="" PG_AFTER="" NEO4J_BEFORE="" NEO4J_AFTER="" OBJECT_COUNT="" OBJECT_BYTES=""

  take_marker
  if [[ "$START_ONLY" == 1 ]]; then
    recover_neo4j || finish_with 1
    return 0
  fi
  [[ "$NOUS_BACKUP_KEEP" =~ ^[1-9][0-9]*$ ]] || fail "NOUS_BACKUP_KEEP must be a number of 1 or more"
  [[ "$NOUS_BACKUP_MIN_FREE_MB" =~ ^(0|[1-9][0-9]*)$ ]] || fail "NOUS_BACKUP_MIN_FREE_MB must be a number"
  mkdir -p "$NOUS_NIGHTLY_DIR"
  chmod 700 "$NOUS_BACKUP_DIR" "$NOUS_NIGHTLY_DIR"
  recover_neo4j || recovered=0  # it logs why; PostgreSQL still gets its backup
  # Before the space check: a crash must not leave the disk too full to ever
  # back up again.
  remove_stale_partials
  check_disk_space

  pg_cid="$(compose ps -q postgres 2>>"$NOUS_LOG_FILE")" || fail "docker compose is not usable"
  [[ -n "$pg_cid" ]] || fail "the postgres service is not running"
  PROJECT="$(dk inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$pg_cid")"
  [[ -n "$PROJECT" ]] || fail "could not read the Compose project name"

  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  created="${stamp:0:4}-${stamp:4:2}-${stamp:6:5}:${stamp:11:2}:${stamp:13:3}"
  snapshot="$NOUS_NIGHTLY_DIR/$stamp"
  [[ ! -e "$snapshot" ]] || fail "$stamp already exists"
  mkdir "$snapshot.partial"
  PARTIAL="$snapshot.partial"
  log "starting snapshot $stamp"

  dump_postgres
  if ! copy_objects; then
    rm -rf -- "$PARTIAL/objects"
    FAILED_STORES="objects"
  fi
  if [[ "$SKIP_NEO4J" == 1 ]]; then
    log "skipping Neo4j (--skip-neo4j)"
  elif ! dump_neo4j; then
    rm -f "$PARTIAL/neo4j.dump"
    FAILED_STORES="${FAILED_STORES:+$FAILED_STORES, }neo4j"
  fi

  if [[ "$recovered" == 0 ]]; then
    # Look once more: the first try may have failed on something passing.
    recover_neo4j || NEO4J_ALERT=1
    state="$(neo4j_state)" || state=""
    if [[ -n "$state" && "$state" != "running healthy" ]]; then NEO4J_ALERT=1; fi
  fi

  rm -f "$PARTIAL/.out" "$PARTIAL/.neo4j-stderr"
  write_manifest "$created" 2>>"$NOUS_LOG_FILE" || fail "could not write the manifest"
  # The container that copied the objects has its own umask.
  find "$PARTIAL" -type d -exec chmod 700 {} +
  find "$PARTIAL" -type f -exec chmod 600 {} +
  write_checksums || fail "could not write the checksums"
  sync  # the data must reach the disk before the final name does
  mv "$PARTIAL" "$snapshot"
  PARTIAL=""
  last=last_incomplete_backup
  if is_full "$snapshot"; then last=last_backup; fi
  # The snapshot is there. A failure here must not keep it from going off-box,
  # nor exit 1, which means that there is none.
  write_state "$last" "$stamp" || {
    log "ERROR: could not write $last"
    rc=4
  }
  log "snapshot $stamp published: $(du -sk "$snapshot" | awk '{print $1}') KB in $snapshot"
  if [[ -n "$FAILED_STORES" ]]; then
    log "ERROR: snapshot $stamp is INCOMPLETE; missing: $FAILED_STORES"
    rc=4
  fi
  if [[ "$NEO4J_ALERT" == 1 ]]; then
    log "CRITICAL: Neo4j needs attention; the lines above say why"
    rc=4
  fi
  if [[ "$NO_PRUNE" == 0 ]]; then prune_snapshots "$snapshot"; fi

  if ! push_offbox "$snapshot"; then
    log "ERROR: the local snapshot $stamp is there, but the off-box copy is not in order"
    rc=3
  fi
  if ((rc != 0)); then finish_with "$rc"; fi
}

for arg in "$@"; do
  case "$arg" in
    --skip-neo4j) SKIP_NEO4J=1 ;;
    --no-prune) NO_PRUNE=1 ;;
    --start-neo4j) START_ONLY=1 ;;
    *) usage ;;
  esac
done
if ((START_ONLY && $# > 1)); then usage; fi
trap 'ERR_LINE="line $LINENO"' ERR
trap on_exit EXIT
trap 'on_signal INT' INT
trap 'on_signal TERM' TERM
trap 'on_signal HUP' HUP
main
