#!/bin/bash
# shellcheck disable=SC2034  # settings are used by the scripts that source this
# Shared settings and helpers for the nous-home deployer and backups. deploy.sh,
# poll.sh, install.sh, backup.sh and restore-check.sh source this file; never
# run it directly.
# Keep it compatible with macOS /bin/bash 3.2: no associative arrays, no
# mapfile, no ${var,,}.

NOUS_ROOT="${NOUS_ROOT:-$HOME/nous}"
NOUS_RELEASE_DIR="${NOUS_RELEASE_DIR:-$NOUS_ROOT/release}"
NOUS_STATE_DIR="${NOUS_STATE_DIR:-$NOUS_ROOT/state}"
# deploy.sh holds this directory, with its pid in "pid", while it runs.
NOUS_LOCK_DIR="$NOUS_STATE_DIR/lock"
NOUS_LOCK_STALE="${NOUS_LOCK_STALE:-30}"  # seconds before a lock without a pid is stale
# install.sh writes this while it reloads the agent; poll.sh and
# deploy.sh --from-poll stand back until it is gone or older than
# NOUS_INSTALL_STALE seconds (a crashed install).
NOUS_INSTALL_MARKER="$NOUS_STATE_DIR/installing"
NOUS_INSTALL_STALE="${NOUS_INSTALL_STALE:-600}"
NOUS_BACKUP_DIR="${NOUS_BACKUP_DIR:-$NOUS_ROOT/backups}"
# backup.sh holds its pid in this file while it uses the live stack. It writes
# the marker first and then checks for a deploy; deploy.sh takes its lock first
# and then checks the marker. In that order, at least one of the two always
# backs off.
NOUS_BACKUP_MARKER="$NOUS_STATE_DIR/backing-up"
# Its pid while it only pushes a finished snapshot off-box. That keeps out a
# second backup and an install.sh reload, but not a deploy.
NOUS_BACKUP_PUSH_MARKER="$NOUS_STATE_DIR/backup-pushing"
# The ID of the Neo4j container while backup.sh has it stopped. It outlives a
# SIGKILL or a power cut; poll.sh then has backup.sh start Neo4j again.
NOUS_NEO4J_STOPPED_FILE="$NOUS_STATE_DIR/backup-stopped-neo4j"
NOUS_NIGHTLY_DIR="$NOUS_BACKUP_DIR/nightly"
NOUS_BACKUP_KEEP="${NOUS_BACKUP_KEEP:-7}"  # local snapshots kept of each kind (see prune_snapshots)
# Refuse a backup that would leave less than this, judged by the last one's size.
NOUS_BACKUP_MIN_FREE_MB="${NOUS_BACKUP_MIN_FREE_MB:-3072}"
# Optional, mode 600: the off-box target and its credentials. Kept apart from
# NOUS_ENV_FILE so that no storage credential reaches a container.
NOUS_BACKUP_ENV_FILE="${NOUS_BACKUP_ENV_FILE:-$NOUS_ROOT/.env.backup}"
NOUS_LOG_FILE="${NOUS_LOG_FILE:-$NOUS_ROOT/logs/deployer.log}"
NOUS_ENV_FILE="${NOUS_ENV_FILE:-$NOUS_ROOT/.env.nous-home}"
NOUS_REPO="${NOUS_REPO:-goodwiins/NOUS-Research-Assistant}"
NOUS_REMOTE_URL="${NOUS_REMOTE_URL:-https://github.com/${NOUS_REPO}.git}"
NOUS_BRANCH="${NOUS_BRANCH:-develop}"
NOUS_DOCKER_CONTEXT="${NOUS_DOCKER_CONTEXT:-colima-nous-home}"
NOUS_IMAGE="${NOUS_IMAGE:-nous-home/backend}"
NOUS_LOCAL_HEALTH_URL="${NOUS_LOCAL_HEALTH_URL:-http://127.0.0.1:8000/health}"
NOUS_PUBLIC_HEALTH_URL="${NOUS_PUBLIC_HEALTH_URL:-https://dev-api.goodwiinz.tech/health}"
NOUS_HEALTH_TIMEOUT="${NOUS_HEALTH_TIMEOUT:-180}"
NOUS_HEALTH_INTERVAL="${NOUS_HEALTH_INTERVAL:-5}"
NOUS_MAX_FAILURES="${NOUS_MAX_FAILURES:-2}"
# <sha>-tagged images kept: the newest builds, failed and dry-run ones
# included. The live image and the one --rollback returns to stay whatever
# this is, because :local, :previous and :rollback name them.
NOUS_KEEP_IMAGES="${NOUS_KEEP_IMAGES:-2}"
# Do not start a build with less free space than this on the volume that holds
# the VM's disk: a cold build writes 6-8 GB, and a full disk corrupts Docker's
# image store. The rest is room for a pg_dump and for macOS itself.
NOUS_DEPLOY_MIN_FREE_MB="${NOUS_DEPLOY_MIN_FREE_MB:-15360}"
# BuildKit cache kept after a deploy, not counting layers that an image still
# uses. Room for two builds of the 2.6 GB dependency layer, the build tools and
# a download cache mount. BuildKit's own limit on this VM is about 74 GiB.
NOUS_BUILD_CACHE_KEEP="${NOUS_BUILD_CACHE_KEEP:-10gb}"
# Whole seconds for the cache prune, and again for the trim. Both hold the
# deploy lock, which --rollback needs, so keep it short.
NOUS_RECLAIM_TIMEOUT="${NOUS_RECLAIM_TIMEOUT:-60}"
NOUS_LOG_MAX_BYTES="${NOUS_LOG_MAX_BYTES:-20971520}"  # poll.sh rotates the log past this
NOUS_STATUS_CONTEXT="nous-home/deploy"
NOUS_COMPOSE_FILE="config/docker-compose/docker-compose.nous-home.yml"
# Opt-in overlay (GOO-454): the app services log in as the application role.
# deploy.sh adds it only when the env file sets APP_DATABASE_URL.
NOUS_APP_ROLE_COMPOSE_FILE="config/docker-compose/docker-compose.nous-home.app-role.yml"
# The compose file reads NOUS_ENV_FILE for its env_file entries.
export NOUS_ENV_FILE
# Scripts redirect command output into the log before their first log() call.
mkdir -p "$(dirname "$NOUS_LOG_FILE")"

log() {
  local line
  line="$(date -u +%Y-%m-%dT%H:%M:%SZ) [${NOUS_LOG_TAG:-deployer}] $*"
  printf '%s\n' "$line" >>"$NOUS_LOG_FILE"
  if [[ -t 2 ]]; then printf '%s\n' "$line" >&2; fi
}

is_sha() { [[ "$1" =~ ^[0-9a-f]{40}$ ]]; }

dk() { docker --context "$NOUS_DOCKER_CONTEXT" "$@"; }

compose() {
  dk compose -f "$NOUS_RELEASE_DIR/$NOUS_COMPOSE_FILE" \
    --project-directory "$NOUS_RELEASE_DIR" --env-file "$NOUS_ENV_FILE" "$@"
}

read_state() { cat "$NOUS_STATE_DIR/$1" 2>/dev/null || true; }

write_state() {  # name value: on failure the old value stays
  # Joined with &&: in front of "||", set -e does not stop at a failed write,
  # and the mv would then put an empty file in place.
  mkdir -p "$(dirname "$NOUS_STATE_DIR/$1")" &&
    printf '%s\n' "$2" >"$NOUS_STATE_DIR/$1.tmp" &&
    mv "$NOUS_STATE_DIR/$1.tmp" "$NOUS_STATE_DIR/$1"
}

mark_failures() { write_state "failures/$1" "$2"; }

age_seconds() {  # path -> whole seconds since its last change; fails if missing
  # python3, not stat: stat's flags differ between macOS and Linux.
  python3 -I -c 'import os, sys, time; print(int(time.time() - os.stat(sys.argv[1]).st_mtime))' \
    "$1" 2>/dev/null
}

ceil_div() {  # a b -> ceil(a / b), at least 1; a and b may be fractions
  awk -v a="$1" -v b="$2" 'BEGIN { n = a / b; c = int(n); if (c < n) c++; if (c < 1) c = 1; print c }'
}

vm_disk_dir() {  # -> a directory on the Mac volume that holds the VM's disk
  local dir="${COLIMA_HOME:-$HOME/.colima}"
  if [[ -d "$dir" ]]; then printf '%s\n' "$dir"; else printf '%s\n' "$HOME"; fi
}

free_mb() {  # path -> whole MB free on its volume, or nothing
  df -Pk "$1" 2>/dev/null | awk 'NR == 2 {print int($4 / 1024)}' || true
}

colima_profile() {  # -> the Colima profile behind the Docker context; fails if none
  case "$NOUS_DOCKER_CONTEXT" in
    colima) printf 'default\n' ;;
    colima-?*) printf '%s\n' "${NOUS_DOCKER_CONTEXT#colima-}" ;;
    *) return 1 ;;
  esac
}

run_limited() {  # seconds command...: its exit code, 124 once stopped, 2 for bad seconds
  # macOS may have no timeout(1). Run the command as a process group, so that
  # it can be stopped as a whole, and look at it between short sleeps.
  local deadline pid rc=0
  # bash 3.2 ends the whole script on bad arithmetic, whatever "||" follows.
  if [[ ! "$1" =~ ^(0|[1-9][0-9]*)$ ]]; then
    log "ERROR: the time limit '$1' is not a whole number of seconds; not running: ${*:2}"
    return 2
  fi
  deadline=$((SECONDS + $1))
  shift
  set -m
  "$@" </dev/null &
  pid=$!
  set +m
  while kill -0 "$pid" 2>/dev/null; do
    if ((SECONDS >= deadline)); then
      kill -TERM -- "-$pid" 2>/dev/null || true
      sleep 1
      kill -KILL -- "-$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
      return 124
    fi
    sleep 0.2
  done
  wait "$pid" || rc=$?
  return "$rc"
}

install_in_progress() {  # true while a live install.sh marker exists
  local age
  [[ -f "$NOUS_INSTALL_MARKER" ]] || return 1
  age="$(age_seconds "$NOUS_INSTALL_MARKER")" || return 1
  ((age < NOUS_INSTALL_STALE))
}

is_script_pid() {  # pid script-name -> true if it is a live bash running that script
  # kill -0 alone is not enough: after a reboot or a SIGKILL, the pid in a
  # stale lock can belong to any other process of this user.
  local cmd
  [[ "$1" =~ ^[0-9]+$ ]] || return 1
  # -ww: never cut the command line, however long the path is.
  cmd="$(ps -ww -p "$1" -o command= 2>/dev/null)" || return 1
  case "$cmd" in
    *bash*/"$2" | *bash*/"$2"\ * | *bash\ "$2" | *bash\ "$2"\ *) return 0 ;;
  esac
  return 1
}

is_deploy_pid() { is_script_pid "$1" deploy.sh; }

backup_marker_pid() {  # marker -> the pid of the backup.sh in it; fails if none
  # A marker whose pid is not a running backup.sh is stale and counts as none.
  local pid
  pid="$(cat "$1" 2>/dev/null || true)"
  is_script_pid "$pid" backup.sh || return 1
  printf '%s\n' "$pid"
}

backup_pid() { backup_marker_pid "$NOUS_BACKUP_MARKER"; }

backup_push_pid() { backup_marker_pid "$NOUS_BACKUP_PUSH_MARKER"; }

deploy_lock_pid() {  # -> the pid of the deploy.sh holding the lock; fails if none
  local pid
  pid="$(cat "$NOUS_LOCK_DIR/pid" 2>/dev/null || true)"
  if is_deploy_pid "$pid"; then
    printf '%s\n' "$pid"
    return 0
  fi
  return 1
}

ensure_release_clone() {
  if [[ ! -d "$NOUS_RELEASE_DIR/.git" ]]; then
    log "cloning $NOUS_REMOTE_URL into $NOUS_RELEASE_DIR"
    git clone --quiet --no-checkout "$NOUS_REMOTE_URL" "$NOUS_RELEASE_DIR"
  fi
  git -C "$NOUS_RELEASE_DIR" fetch --quiet origin "$NOUS_BRANCH"
}

sha_from_health_body() {  # /health JSON on stdin -> its git_sha, or nothing
  python3 -I -c 'import json,sys; print(json.load(sys.stdin).get("git_sha",""))' 2>/dev/null ||
    true
}

health_sha() {  # url -> the git_sha /health reports, or nothing
  # || true: under pipefail a failed curl must not end the caller (set -e).
  curl -fsS -m 10 "$1" 2>/dev/null | sha_from_health_body || true
}

post_status() {  # sha state description
  gh api --silent -X POST "repos/$NOUS_REPO/statuses/$1" \
    -f state="$2" -f context="$NOUS_STATUS_CONTEXT" -f description="${3:0:140}" \
    >/dev/null 2>&1 || log "could not post the $2 status for ${1:0:12}"
}
