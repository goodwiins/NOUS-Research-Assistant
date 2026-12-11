#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Deploy one commit of NOUS to the nous-home Compose stack on the Mac mini.
#
#   deploy.sh <sha>            deploy a full 40-character commit SHA
#   deploy.sh --dry-run <sha>  check out, scan, build and check migrations; change nothing
#   deploy.sh --rollback       go back to the previous image and pause auto-deploy
#   deploy.sh --pause [reason] pause auto-deploy without touching the stack
#   deploy.sh --resume         let poll.sh deploy again after a rollback or pause
#   deploy.sh --from-poll <sha>  poll.sh only: like <sha>, but re-checks the pause
#                              and the failure count once it holds the lock
#
# Exit codes: 0 ok (or skipped by --from-poll), 1 failed (rolled back where
# possible), 2 usage, 75 another deploy is running. An unexpected command
# failure exits with that command's code.
set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
NOUS_LOG_TAG=deploy

APP_SERVICES=(backend celery-worker celery-beat)
LOCK_DIR="$NOUS_LOCK_DIR"
DRY_RUN=0
FROM_POLL=0
KEEP_PREVIOUS=0  # 1 when the backend already runs $SHA: keep :previous as it is
SHA=""
PREVIOUS_SHA=""
BACKUP_FILE=""
MIGRATED=""
TAG_MOVED=0      # 1 while :local may point at the new build
LOCAL_BEFORE=""  # image ID :local held before this run
RUNNING_IMAGE="" # image ID to roll back to (the running one, else LOCAL_BEFORE)
LOCK_HELD=0
DEPLOYING=0      # 1 once a deploy or dry run holds the lock
FAILING=0        # 1 once fail() has taken over the exit
ERR_LINE=""

usage() {
  printf 'usage: deploy.sh [--dry-run] <40-char sha> | --rollback | --pause [reason] | --resume\n' >&2
  exit 2
}

acquire_lock() {
  mkdir -p "$NOUS_STATE_DIR"
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    local pid
    pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if is_deploy_pid "$pid"; then
      log "another deploy (pid $pid) is running"
      exit 75
    fi
    log "clearing a stale lock (pid ${pid:-unknown})"
    rm -f "$LOCK_DIR/pid"
    rmdir "$LOCK_DIR"
    mkdir "$LOCK_DIR"
  fi
  printf '%s\n' "$$" >"$LOCK_DIR/pid"
  LOCK_HELD=1
}

release_lock() {
  if [[ "$LOCK_HELD" == 1 ]]; then
    rm -f "$LOCK_DIR/pid"
    rmdir "$LOCK_DIR" 2>/dev/null || true
    LOCK_HELD=0
  fi
}

on_exit() {
  # Runs on every exit. A non-zero exit that fail() did not handle is an
  # unexpected command failure under set -e: undo the tag and report it.
  local rc=$?
  trap - EXIT
  set +e
  if [[ "$rc" != 0 && "$DEPLOYING" == 1 && "$FAILING" == 0 ]]; then
    FAILING=1
    log "FAILED: unexpected error (exit $rc at ${ERR_LINE:-an unknown line})"
    if [[ "$TAG_MOVED" == 1 ]]; then restore_local || true; fi
    if [[ "$DRY_RUN" == 0 ]]; then post_status "$SHA" failure "unexpected error (see log)"; fi
  fi
  release_lock
  exit "$rc"
}

restore_local() {  # put :local back where it was before the build
  if [[ -n "$LOCAL_BEFORE" ]]; then dk tag "$LOCAL_BEFORE" "$NOUS_IMAGE:local" || return 1; fi
  TAG_MOVED=0
}

fail() {
  FAILING=1
  log "FAILED: $*"
  if [[ "$TAG_MOVED" == 1 ]]; then restore_local || log "could not restore $NOUS_IMAGE:local"; fi
  if [[ "$DRY_RUN" == 0 && -n "$SHA" ]]; then post_status "$SHA" failure "$*"; fi
  exit 1
}

checkout() {
  ensure_release_clone >>"$NOUS_LOG_FILE" 2>&1 || fail "git fetch failed"
  git -C "$NOUS_RELEASE_DIR" cat-file -e "$SHA^{commit}" 2>/dev/null ||
    fail "commit ${SHA:0:12} not found after fetching origin/$NOUS_BRANCH"
  git -C "$NOUS_RELEASE_DIR" checkout --quiet --force --detach "$SHA"
  [[ -f "$NOUS_RELEASE_DIR/$NOUS_COMPOSE_FILE" ]] ||
    fail "$NOUS_COMPOSE_FILE is missing at ${SHA:0:12}"
}

scan_compose() {
  # The rendered config holds secrets: keep it in memory and never log it.
  local rendered
  # Statuses are public: they name the env file, never its local path.
  rendered="$(GIT_SHA="$SHA" compose config 2>/dev/null)" || {
    log "compose config failed with the env file $NOUS_ENV_FILE"
    fail "compose config failed (check ${NOUS_ENV_FILE##*/})"
  }
  # amazonaws covers RDS too; a bare "rds." matched words like "records.".
  # Not <<<: bash 3.2 writes a here-string to a temp file.
  if grep -Eiq 'amazonaws|elasticache|digitalocean' < <(printf '%s\n' "$rendered"); then
    fail "the rendered compose config names an AWS or DigitalOcean endpoint"
  fi
}

check_env_flag() {
  # The new build is verified by the git_sha /health reports, which needs
  # this flag. The last assignment wins, as at runtime. The value is only
  # compared here; never print or log it or any other env-file line.
  local value
  value="$(grep -E '^(export[[:space:]]+)?HEALTH_EXPOSE_BUILD_SHA=' "$NOUS_ENV_FILE" 2>/dev/null |
    tail -n 1 || true)"
  value="${value%$'\r'}"
  value="${value#export}"
  value="${value#"${value%%[![:space:]]*}"}"   # leading space left by "export"
  value="${value#HEALTH_EXPOSE_BUILD_SHA=}"
  value="${value%%[[:space:]]#*}"              # a trailing " # comment"
  value="${value%"${value##*[![:space:]]}"}"   # trailing whitespace
  case "$value" in
    \"*\") value="${value:1:${#value}-2}" ;;
    \'*\') value="${value:1:${#value}-2}" ;;
  esac
  value="$(printf '%s' "$value" | tr '[:upper:]' '[:lower:]')"
  case "$value" in
    true | 1 | yes) ;;
    *) fail "set HEALTH_EXPOSE_BUILD_SHA=true in the env file; without it the new build cannot be verified" ;;
  esac
}

image_git_sha() {  # image -> the GIT_SHA baked into it, or nothing
  dk image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$1" 2>/dev/null |
    sed -n 's/^GIT_SHA=//p' | head -n 1 || true
}

inspect_current() {
  # Record what runs now: the image to roll back to and its commit. Tags are
  # not touched here; :previous moves only when the switch starts.
  local cid body sha=""
  LOCAL_BEFORE="$(dk image inspect --format '{{.Id}}' "$NOUS_IMAGE:local" 2>/dev/null || true)"
  cid="$(compose ps -q backend 2>/dev/null || true)"
  if [[ -n "$cid" ]]; then
    RUNNING_IMAGE="$(dk inspect --format '{{.Image}}' "$cid")"
    body="$(curl -fsS -m 10 "$NOUS_LOCAL_HEALTH_URL" 2>/dev/null || true)"
    if [[ -z "$body" ]]; then
      log "WARNING: the running backend did not answer $NOUS_LOCAL_HEALTH_URL"
    else
      sha="$(sha_from_health_body <<<"$body")"
      if [[ -z "$sha" ]]; then
        log "WARNING: the running backend's /health has no git_sha (HEALTH_EXPOSE_BUILD_SHA was off when it started, or its image was built without GIT_SHA)"
      fi
    fi
  else
    RUNNING_IMAGE="$LOCAL_BEFORE"
  fi
  if ! is_sha "$sha" && [[ -n "$RUNNING_IMAGE" ]]; then sha="$(image_git_sha "$RUNNING_IMAGE")"; fi
  # No fallback to deployed_sha: /health could never confirm a commit that
  # neither /health nor the image reports.
  local sha_image=""
  sha_image="$(dk image inspect --format '{{.Id}}' "$NOUS_IMAGE:$SHA" 2>/dev/null || true)"
  if [[ "$sha" == "$SHA" ]] || { [[ -n "$sha_image" ]] && [[ "$RUNNING_IMAGE" == "$sha_image" ]]; }; then
    # A redeploy, or a deploy that was killed after the switch: rolling back
    # to $SHA would change nothing, so keep the existing rollback pair.
    KEEP_PREVIOUS=1
    RUNNING_IMAGE="$(dk image inspect --format '{{.Id}}' "$NOUS_IMAGE:previous" 2>/dev/null || true)"
    PREVIOUS_SHA="$(read_state previous_sha)"
    is_sha "$PREVIOUS_SHA" || PREVIOUS_SHA=""
    if [[ -z "$RUNNING_IMAGE" ]]; then
      log "the backend already runs ${SHA:0:12} and there is no $NOUS_IMAGE:previous; a failure cannot roll back"
    else
      log "the backend already runs ${SHA:0:12}; keeping the rollback target $NOUS_IMAGE:previous (${PREVIOUS_SHA:-commit unknown, health only})"
    fi
    return 0
  fi
  if is_sha "$sha"; then
    PREVIOUS_SHA="$sha"
  else
    PREVIOUS_SHA=""
    log "WARNING: the running commit is unknown; a rollback will check container health only"
  fi
}

build_image() {
  TAG_MOVED=1  # from here on, :local may point at the new build
  log "building $NOUS_IMAGE:${SHA:0:12}"
  GIT_SHA="$SHA" compose build backend >>"$NOUS_LOG_FILE" 2>&1 || fail "image build failed"
  dk tag "$NOUS_IMAGE:local" "$NOUS_IMAGE:$SHA"
}

alembic_revisions() {  # heads|current -> sorted revision ids, one per line
  local out
  out="$(compose run --rm --no-deps -T --entrypoint alembic backend "$1" 2>/dev/null)" || return 1
  # A revision line is a bare id or an id plus a marker such as "(head)";
  # anything else on stdout (log lines, warnings) is noise.
  printf '%s\n' "$out" | awk '$1 ~ /^[0-9a-z_]+$/ && (NF == 1 || $2 ~ /^\(/) {print $1}' | sort -u
}

backup_database() {
  mkdir -p "$NOUS_BACKUP_DIR"
  chmod 700 "$NOUS_BACKUP_DIR"
  BACKUP_FILE="$NOUS_BACKUP_DIR/pre-${SHA:0:12}-$(date -u +%Y%m%dT%H%M%SZ).dump"
  log "backing up the database to $BACKUP_FILE"
  (
    umask 077
    # shellcheck disable=SC2016  # expanded inside the postgres container
    compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
      >"$BACKUP_FILE.partial"
  ) || fail "pg_dump failed; nothing was migrated"
  [[ -s "$BACKUP_FILE.partial" ]] || fail "pg_dump wrote an empty file; nothing was migrated"
  mv "$BACKUP_FILE.partial" "$BACKUP_FILE"
}

migrate() {
  local heads current
  heads="$(alembic_revisions heads)" || fail "could not read alembic heads from the new image"
  [[ -n "$heads" ]] || fail "the new image reports no alembic heads"
  current="$(alembic_revisions current)" || fail "could not read the database's alembic revision"
  if [[ "$heads" == "$current" ]]; then
    log "database already at head"
    return 0
  fi
  if [[ "$DRY_RUN" == 1 ]]; then
    log "dry run: migrations pending (heads: $(tr '\n' ' ' <<<"$heads"))"
    return 0
  fi
  backup_database
  log "running alembic upgrade heads"
  if ! compose run --rm --no-deps -T --entrypoint alembic backend upgrade heads \
    >>"$NOUS_LOG_FILE" 2>&1; then
    log "database backup: $BACKUP_FILE"
    # Statuses hold 140 characters: name the dump, the log has its path.
    fail "alembic upgrade failed; database backup ${BACKUP_FILE##*/}"
  fi
  MIGRATED="$BACKUP_FILE"
}

backend_healthy() {
  local cid
  cid="$(compose ps -q backend 2>/dev/null || true)"
  [[ -n "$cid" ]] &&
    [[ "$(dk inspect --format '{{.State.Health.Status}}' "$cid" 2>/dev/null)" == healthy ]]
}

wait_for_live_sha() {  # sha, or "" to check container health only
  local deadline=$((SECONDS + NOUS_HEALTH_TIMEOUT))
  while ((SECONDS <= deadline)); do
    if { [[ -z "$1" ]] || [[ "$(health_sha "$NOUS_LOCAL_HEALTH_URL")" == "$1" ]]; } &&
      backend_healthy; then
      return 0
    fi
    sleep "$NOUS_HEALTH_INTERVAL"
  done
  return 1
}

checkout_rollback_commit() {  # sha
  # Start the old image with its own compose file, not the failed commit's.
  local sha="$1"
  if is_sha "$sha" &&
    git -C "$NOUS_RELEASE_DIR" cat-file -e "$sha^{commit}" 2>/dev/null &&
    git -C "$NOUS_RELEASE_DIR" cat-file -e "$sha:$NOUS_COMPOSE_FILE" 2>/dev/null &&
    git -C "$NOUS_RELEASE_DIR" checkout --quiet --force --detach "$sha" >>"$NOUS_LOG_FILE" 2>&1; then
    log "checked out ${sha:0:12} for the rollback"
  else
    log "WARNING: cannot check out ${sha:-the previous commit} with its compose file; the rollback uses the current checkout"
  fi
}

start_app_services() {
  compose up -d --no-build --no-deps "${APP_SERVICES[@]}" >>"$NOUS_LOG_FILE" 2>&1
}

rollback_and_fail() {
  # Statuses hold 140 characters, so the outcome and the dump name come
  # first and the reason last; the log keeps everything.
  local note=""
  log "rolling back: $*"
  if [[ -n "$MIGRATED" ]]; then
    log "the database was migrated; backup $MIGRATED"
    note="; db migrated, backup ${MIGRATED##*/}"
  fi
  if [[ -z "$RUNNING_IMAGE" ]]; then
    TAG_MOVED=0
    fail "no previous image to roll back to$note; $*"
  fi
  dk tag "$RUNNING_IMAGE" "$NOUS_IMAGE:local"
  TAG_MOVED=0
  checkout_rollback_commit "$PREVIOUS_SHA"
  start_app_services || true
  if wait_for_live_sha "$PREVIOUS_SHA"; then
    if [[ -n "$PREVIOUS_SHA" ]]; then
      fail "rolled back to ${PREVIOUS_SHA:0:12}$note; $*"
    fi
    log "rollback checked by container health only (the previous commit is unknown)"
    fail "rolled back, previous commit unknown$note; $*"
  fi
  fail "ROLLBACK NOT VERIFIED$note; $*"
}

switch_and_verify() {
  log "starting ${SHA:0:12} for ${APP_SERVICES[*]}"
  start_app_services || rollback_and_fail "compose up failed"
  if [[ "${NOUS_DEPLOY_FAIL_HEALTH:-0}" == 1 ]]; then
    rollback_and_fail "forced health failure (NOUS_DEPLOY_FAIL_HEALTH=1)"
  fi
  wait_for_live_sha "$SHA" ||
    rollback_and_fail "backend did not report ${SHA:0:12} healthy within ${NOUS_HEALTH_TIMEOUT}s"
  TAG_MOVED=0
}

prune_images() {
  local tag kept=0
  while read -r tag; do
    is_sha "$tag" || continue
    kept=$((kept + 1))
    if ((kept > NOUS_KEEP_IMAGES)); then
      dk image rm "$NOUS_IMAGE:$tag" >/dev/null 2>&1 || true
    fi
  done < <(dk image ls "$NOUS_IMAGE" --format '{{.Tag}}' 2>/dev/null || true)
}

finish() {
  local public
  # :previous and previous_sha move together, and only after a verified
  # switch, so --rollback always gets a matching image and commit.
  if [[ "$KEEP_PREVIOUS" == 1 ]]; then
    log "left $NOUS_IMAGE:previous and previous_sha as they were"
  elif [[ -n "$RUNNING_IMAGE" ]]; then
    dk tag "$RUNNING_IMAGE" "$NOUS_IMAGE:previous"
    if [[ -n "$PREVIOUS_SHA" ]]; then
      write_state previous_sha "$PREVIOUS_SHA"
    else
      rm -f "$NOUS_STATE_DIR/previous_sha"  # unknown: --rollback checks health only
    fi
  fi
  write_state deployed_sha "$SHA"
  prune_images
  dk image prune -f >/dev/null 2>&1 || true  # dangling layers only
  if [[ "$(health_sha "$NOUS_PUBLIC_HEALTH_URL")" == "$SHA" ]]; then
    public="live at $NOUS_PUBLIC_HEALTH_URL"
  else
    public="live locally; $NOUS_PUBLIC_HEALTH_URL did not confirm"
    log "WARNING: $public"
  fi
  post_status "$SHA" success "$public"
  log "deployed ${SHA:0:12} ($public)"
}

manual_rollback() {
  local current
  acquire_lock
  PREVIOUS_SHA="$(read_state previous_sha)"
  current="$(read_state deployed_sha)"
  if ! dk image inspect "$NOUS_IMAGE:previous" >/dev/null 2>&1; then
    log "no previous image to roll back to"
    exit 1
  fi
  dk tag "$NOUS_IMAGE:previous" "$NOUS_IMAGE:local"
  checkout_rollback_commit "$PREVIOUS_SHA"
  start_app_services || { log "compose up failed during rollback"; exit 1; }
  write_state paused "rolled back from ${current:-unknown} at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  if [[ -n "$current" ]]; then mark_failures "$current" "$NOUS_MAX_FAILURES"; fi
  if wait_for_live_sha "$PREVIOUS_SHA"; then
    if [[ -n "$PREVIOUS_SHA" ]]; then
      write_state deployed_sha "$PREVIOUS_SHA"
      log "rolled back to ${PREVIOUS_SHA:0:12}; auto-deploy paused (deploy.sh --resume)"
    else
      rm -f "$NOUS_STATE_DIR/deployed_sha"
      log "rolled back to the previous image (commit unknown; checked by container health only); auto-deploy paused (deploy.sh --resume)"
    fi
    exit 0
  fi
  log "rollback started but the previous version did not report healthy"
  exit 1
}

main() {
  # Where a command failed: file:line, then the function stack and the lines
  # each function was called from (deploy.sh lines, for lib.sh helpers).
  trap 'ERR_LINE="${BASH_SOURCE[0]##*/}:$LINENO in ${FUNCNAME[*]:-main}, called from ${BASH_LINENO[*]:-}"' ERR
  trap on_exit EXIT
  case "${1:-}" in
    --rollback) manual_rollback ;;
    --pause)
      # No lock: a pause must work while a deploy runs. poll.sh checks it
      # before each deploy, and deploy.sh --from-poll again under the lock.
      write_state paused "paused by hand at $(date -u +%Y-%m-%dT%H:%M:%SZ): ${2:-no reason given}"
      log "auto-deploy paused (deploy.sh --resume)"
      exit 0
      ;;
    --resume)
      rm -f "$NOUS_STATE_DIR/paused"
      log "auto-deploy resumed"
      exit 0
      ;;
    --dry-run)
      DRY_RUN=1
      SHA="${2:-}"
      ;;
    --from-poll)
      FROM_POLL=1
      SHA="${2:-}"
      ;;
    *) SHA="${1:-}" ;;
  esac
  is_sha "$SHA" || usage
  acquire_lock
  if [[ "$FROM_POLL" == 1 ]]; then
    # A --rollback or --pause may have landed since poll.sh checked.
    local failures
    failures="$(read_state "failures/$SHA")"
    [[ "$failures" =~ ^[0-9]+$ ]] || failures=0
    if [[ -f "$NOUS_STATE_DIR/paused" ]]; then
      log "skipping ${SHA:0:12}: auto-deploy is paused"
      exit 0
    fi
    if ((failures >= NOUS_MAX_FAILURES)); then
      log "skipping ${SHA:0:12}: it failed $failures times"
      exit 0
    fi
  fi
  DEPLOYING=1
  if [[ ! -f "$NOUS_ENV_FILE" ]]; then
    log "missing env file $NOUS_ENV_FILE"
    fail "missing env file ${NOUS_ENV_FILE##*/}"
  fi
  if [[ "$DRY_RUN" == 1 ]]; then
    log "dry run for ${SHA:0:12}"
  else
    log "deploying ${SHA:0:12}"
    post_status "$SHA" pending "deploying to nous-home"
  fi
  check_env_flag
  checkout
  scan_compose
  inspect_current
  build_image
  migrate
  if [[ "$DRY_RUN" == 1 ]]; then
    restore_local
    log "dry run ok for ${SHA:0:12}"
    exit 0
  fi
  switch_and_verify
  finish
}

main "$@"
