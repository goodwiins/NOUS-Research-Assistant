#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Deploy one commit of NOUS to the nous-home Compose stack on the Mac mini.
#
#   deploy.sh <sha>            deploy a full 40-character commit SHA
#   deploy.sh --dry-run <sha>  check out, scan, build and check migrations; change nothing
#   deploy.sh --recover        check the deployed stack under the deploy lock
#   deploy.sh --rollback       go back to the previous image and pause auto-deploy
#   deploy.sh --pause [reason] pause auto-deploy without touching the stack, then
#                              wait for a running deploy (exit 75 if it outlasts
#                              NOUS_PAUSE_WAIT, 1800 s; still paused)
#   deploy.sh --resume         let poll.sh deploy again after a rollback or pause
#   deploy.sh --from-poll <sha>  poll.sh only: like <sha>, but re-checks the pause,
#                              the failure count and install.sh's marker once it
#                              holds the lock
#
# Exit codes: 0 ok (or skipped by --from-poll), 1 failed (rolled back where
# possible), 2 usage, 75 another deploy or a backup is running, or the disk is
# too full to build (--from-poll exits 0 for that: skipped). An unexpected
# command failure exits with that command's code. A running backup.sh blocks
# <sha>, --dry-run and --from-poll, but not --rollback, --pause or --resume.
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
VERIFIED=0       # 1 once the new version is verified live: no failure after that
FAILING=0        # 1 once fail() has taken over the exit
ERR_LINE=""
ROLLBACK=""
CHECK_SETUP=0
APP_ENV_DIGEST=""

usage() {
  printf 'usage: deploy.sh [--dry-run] <40-char sha> | --recover | --rollback | --pause [reason] | --resume\n' >&2
  exit 2
}

lock_is_stale() {  # lock-dir pid -> true if nobody holds that lock
  # A pid is a running deploy.sh or it is not. A lock without a valid pid may
  # belong to a deploy that has just made it, so it is stale only once old.
  local age
  if [[ "$2" =~ ^[0-9]+$ ]]; then
    if is_deploy_pid "$2"; then return 1; fi
    return 0
  fi
  age="$(age_seconds "$1")" || return 1
  ((age >= NOUS_LOCK_STALE))
}

acquire_lock() {
  local pid aside="$LOCK_DIR.stale.$$"
  mkdir -p "$NOUS_STATE_DIR"
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if is_deploy_pid "$pid"; then
      log "another deploy (pid $pid) is running"
      exit 75
    fi
    if ! lock_is_stale "$LOCK_DIR" "$pid"; then
      log "another deploy is taking the lock (no pid yet); try again later"
      exit 75
    fi
    # Rename it aside first: of two deploys clearing the same stale lock,
    # only one rename can succeed.
    if ! mv "$LOCK_DIR" "$aside" 2>/dev/null; then
      log "lost a race for the lock"
      exit 75
    fi
    # Between the check and the rename, another deploy may have cleared the
    # stale lock and made its own. If what moved is not the stale lock, put
    # it back.
    if [[ "$(cat "$aside/pid" 2>/dev/null || true)" != "$pid" ]] || ! lock_is_stale "$aside" "$pid"; then
      mv "$aside" "$LOCK_DIR" 2>/dev/null || log "WARNING: could not put back the lock moved to $aside"
      log "lost a race for the lock"
      exit 75
    fi
    log "clearing a stale lock (pid ${pid:-none})"
    # A lock holds only its pid file.
    rm -f "$aside/pid"
    rmdir "$aside" 2>/dev/null || log "WARNING: could not remove $aside"
    if ! mkdir "$LOCK_DIR" 2>/dev/null; then
      log "lost a race for the lock"
      exit 75
    fi
  fi
  printf '%s\n' "$$" >"$LOCK_DIR/pid"
  LOCK_HELD=1
}

refuse_during_backup() {  # call it with the lock held
  # Lock first, then this check. backup.sh writes its marker first and then
  # checks for the lock, so of two that start together at least one backs off.
  # A dry run is refused too: it checks out another commit in the release
  # clone, whose compose file backup.sh reads at every step.
  local pid
  if pid="$(backup_pid)"; then
    log "a backup (pid $pid) is running; try again later"
    exit 75
  fi
}

require_disk_space() {  # call it before DEPLOYING=1: no status, no failure
  # A build that fills the Mac's disk breaks the VM's disk and Docker's image
  # store, the running image included. That is not the commit's fault, so do
  # not count it: poll.sh tries again at its next poll.
  # Failed deploys and dry runs leave images and build cache behind, and only a
  # deploy cleans them up. So clean up here too before refusing, or a disk that
  # they filled would refuse every later deploy.
  local dir free why
  dir="$(vm_disk_dir)"
  free="$(free_mb "$dir")"
  if [[ "$NOUS_DEPLOY_MIN_FREE_MB" =~ ^(0|[1-9][0-9]*)$ && "$free" =~ ^[0-9]+$ ]] &&
    ((free < NOUS_DEPLOY_MIN_FREE_MB)); then
    log "only $free MB free on the volume of $dir, below $NOUS_DEPLOY_MIN_FREE_MB MB; cleaning up before deciding on ${SHA:0:12}"
    # Images first: the cache prune leaves alone what an image still uses.
    prune_images || log "WARNING: could not prune old images"
    dk image prune -f >/dev/null 2>&1 || true  # dangling layers only
    reclaim_space
    free="$(free_mb "$dir")"
    log "${free:-unknown} MB free after the clean-up"
  fi
  if [[ ! "$NOUS_DEPLOY_MIN_FREE_MB" =~ ^(0|[1-9][0-9]*)$ ]]; then
    why="NOUS_DEPLOY_MIN_FREE_MB must be a number"
  elif [[ ! "$free" =~ ^[0-9]+$ ]]; then
    why="could not read the free disk space of $dir"
  elif ((free < NOUS_DEPLOY_MIN_FREE_MB)); then
    why="only $free MB free on the volume of $dir; a build needs $NOUS_DEPLOY_MIN_FREE_MB MB (NOUS_DEPLOY_MIN_FREE_MB)"
  else
    return 0
  fi
  log "NOT DEPLOYING ${SHA:0:12}: $why; the running stack was not changed and no failure is counted"
  if [[ "$FROM_POLL" == 1 ]]; then exit 0; fi
  exit 75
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
  if [[ "$rc" != 0 && "$VERIFIED" == 1 ]]; then
    # The new version is live and verified, and deployed_sha says so. A
    # bookkeeping error after that is a warning, not a failed deploy.
    log "WARNING: error after ${SHA:0:12} was verified live (exit $rc at ${ERR_LINE:-an unknown line}); rollback target may be stale"
    post_status "$SHA" success "live; bookkeeping error after the switch (see log)"
    rc=0
  elif [[ "$rc" != 0 && "$DEPLOYING" == 1 && "$FAILING" == 0 ]]; then
    FAILING=1
    log "FAILED: unexpected error (exit $rc at ${ERR_LINE:-an unknown line})"
    if [[ "$TAG_MOVED" == 1 ]]; then restore_local || true; fi
    if [[ "$DRY_RUN" == 0 ]]; then post_status "$SHA" failure "unexpected error (see log)"; fi
  fi
  if [[ "$TAG_MOVED" == 0 ]]; then drop_pre_build; fi
  if [[ "$CHECK_SETUP" == 1 ]]; then
    monitor unavailable || true
  elif [[ "$DEPLOYING" == 1 && "$DRY_RUN" == 0 ]]; then
    monitor deploy "$SHA" "$rc" "$SECONDS" "$ROLLBACK" || log "WARNING: deploy reporting failed"
  elif [[ "$ROLLBACK" == manual ]]; then
    monitor rollback "$PREVIOUS_SHA" "$rc" "$SECONDS" || log "WARNING: rollback reporting failed"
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
  rendered="$(GIT_SHA="$SHA" app_compose config 2>/dev/null)" || {
    log "compose config failed with the env file $NOUS_ENV_FILE"
    fail "compose config failed (check ${NOUS_ENV_FILE##*/})"
  }
  # amazonaws covers RDS too; a bare "rds." matched words like "records.".
  # Keep the match in memory. Bash 3.2 writes here-strings to a temp file,
  # and process substitution needs /dev/fd, unavailable in the builder.
  if (shopt -s nocasematch && [[ "$rendered" =~ amazonaws|elasticache|digitalocean ]]); then
    fail "the rendered compose config names an AWS or DigitalOcean endpoint"
  fi
}

env_file_value() {  # name -> its value in the env file, or nothing
  # The last assignment wins, as at runtime. Callers only compare or test the
  # value; never print or log it or any other env-file line. Accepts what
  # Compose's env-file parser accepts around the name: leading whitespace, an
  # "export " prefix and whitespace on either side of "=".
  local line value
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=" "$NOUS_ENV_FILE" 2>/dev/null |
    tail -n 1 || true)"
  [[ -n "$line" ]] || return 0
  value="${line#*=}"                           # the name holds no "="
  value="${value%$'\r'}"
  value="${value#"${value%%[![:space:]]*}"}"   # whitespace after "="
  value="${value%%[[:space:]]#*}"              # a trailing " # comment"
  value="${value%"${value##*[![:space:]]}"}"   # trailing whitespace
  case "$value" in
    \"*\") value="${value:1:${#value}-2}" ;;
    \'*\') value="${value:1:${#value}-2}" ;;
  esac
  printf '%s' "$value"
}

check_env_flag() {
  # The new build is verified by the git_sha /health reports, which needs
  # this flag.
  local value
  value="$(env_file_value HEALTH_EXPOSE_BUILD_SHA | tr '[:upper:]' '[:lower:]')"
  case "$value" in
    true | 1 | yes) ;;
    *) fail "set HEALTH_EXPOSE_BUILD_SHA=true in the env file; without it the new build cannot be verified" ;;
  esac
}

# --- application database role (GOO-454), opt-in --------------------------
# With APP_DATABASE_URL in the env file, backend, celery-worker and
# celery-beat log in as the non-owner application role through the overlay
# $NOUS_APP_ROLE_COMPOSE_FILE. Everything that changes the schema keeps the
# owner login of the base compose file: alembic, which also reads APP_DB_ROLE
# from the env file and re-grants that role after each migration, and the
# LangGraph schema setup, which re-grants it again on every deploy. Without
# APP_DATABASE_URL nothing here changes a command.

app_role_enabled() { [[ -n "$(env_file_value APP_DATABASE_URL)" ]]; }

app_role_active() {  # enabled, and the checked-out commit has the overlay
  app_role_enabled && [[ -f "$NOUS_RELEASE_DIR/$NOUS_APP_ROLE_COMPOSE_FILE" ]]
}

app_database_url_user() {  # the user name in APP_DATABASE_URL, or nothing
  # Compared only; never print or log it. "scheme://user[:password]@host...":
  # the user ends at the first ":" or "@" (neither may appear unencoded in it).
  local url rest
  url="$(env_file_value APP_DATABASE_URL)"
  rest="${url#*://}"
  [[ "$rest" != "$url" && "$rest" == *@* ]] || return 0
  printf '%s' "${rest%%[:@]*}"
}

check_app_role_env() {
  app_role_enabled || return 0
  local role
  role="$(env_file_value APP_DB_ROLE)"
  # Without APP_DB_ROLE, migrations would never grant the role a new table,
  # and the app would fail on it after the next migration.
  if [[ -z "$role" ]]; then
    fail "APP_DATABASE_URL is set without APP_DB_ROLE in the env file; set both or neither"
  fi
  # The runbook gives the role itself LOGIN, so the app logs in as the role
  # that every migration re-grants. Another user (the owner, a typo, a role
  # the grants never reach) would either keep the owner's rights or lose
  # the role's grants, so refuse it before building.
  if [[ "$(app_database_url_user)" != "$role" ]]; then
    fail "the user in APP_DATABASE_URL must be APP_DB_ROLE in the env file; see docs/runbooks/app-database-role.md"
  fi
}

app_compose_args() {
  APP_COMPOSE=(compose -f "$NOUS_RELEASE_DIR/$NOUS_COMPOSE_FILE")
  if app_role_active; then
    APP_COMPOSE+=(-f "$NOUS_RELEASE_DIR/$NOUS_APP_ROLE_COMPOSE_FILE")
  elif app_role_enabled; then
    log "WARNING: APP_DATABASE_URL is set but this commit has no $NOUS_APP_ROLE_COMPOSE_FILE; the app services use the owner login"
  fi
  APP_COMPOSE+=(--project-directory "$NOUS_RELEASE_DIR" --env-file "$NOUS_ENV_FILE")
}

app_compose() {
  app_compose_args
  dk "${APP_COMPOSE[@]}" "$@"
}

monitor() {
  python3 -I "$SCRIPT_DIR/monitor.py" "$NOUS_STATE_DIR" "$@" >>"$NOUS_LOG_FILE" 2>&1
}

recover() {
  acquire_lock
  refuse_during_backup
  if [[ -f "$NOUS_STATE_DIR/paused" ]] || install_in_progress; then return 0; fi
  CHECK_SETUP=1
  local deployed verified
  deployed="$(read_state deployed_sha)"
  verified="$(read_state verified_release)"
  verified="${verified%% *}"
  # A successful switch can outlive a failed deployed_sha write. Require
  # both the running backend and the local image before repairing that record.
  if is_sha "$verified" && [[ "$verified" != "$deployed" ]]; then
    [[ "$(image_git_sha "$NOUS_IMAGE:local")" == "$verified" &&
       "$(health_sha "$NOUS_LOCAL_HEALTH_URL")" == "$verified" ]] || return 1
    write_state deployed_sha "$verified" || return 1
    deployed="$verified"
  fi
  is_sha "$deployed" || return 1
  # Failed builds and dry runs can leave the private clone on another commit.
  # Never discard edits or move a branch to recover containers.
  [[ -d "$NOUS_RELEASE_DIR/.git" && -f "$NOUS_ENV_FILE" ]] || return 1
  git -C "$NOUS_RELEASE_DIR" diff --quiet HEAD -- || return 1
  if [[ "$(git -C "$NOUS_RELEASE_DIR" rev-parse HEAD)" != "$deployed" ]]; then
    [[ "$(image_git_sha "$NOUS_IMAGE:local")" == "$deployed" ]] || return 1
    git -C "$NOUS_RELEASE_DIR" switch --quiet --detach "$deployed" || return 1
  fi
  check_app_role_env
  if app_role_enabled && ! app_role_active; then
    log "recovery skipped: application role overlay is missing"
    return 1
  fi
  app_compose_args
  CHECK_SETUP=0
  monitor recover "$deployed" "$NOUS_IMAGE" "$NOUS_DOCKER_CONTEXT" "${APP_COMPOSE[@]}"
}

langgraph_owner_setup() {
  # The application role cannot run LangGraph's setup() (it needs CREATE on
  # schema public), so the owner runs it before the app services switch, on
  # every deploy, also when the database is already at head. With
  # APP_DB_ROLE in the env file, the same command then re-syncs the role's
  # privileges: setup() may have created the *_migrations tables, which
  # inherit the role's default DML grants until the sync makes them
  # read-only, and a deploy without a migration gets no sync from alembic.
  app_role_active || return 0
  if [[ "$DRY_RUN" == 1 ]]; then
    log "dry run: the LangGraph schema setup and role sync would run as the owner"
    return 0
  fi
  log "running the LangGraph schema setup and role sync as the owner"
  if ! compose run --rm --no-deps -T --entrypoint python backend \
    -m src.services.agent.langgraph_schema >>"$NOUS_LOG_FILE" 2>&1; then
    if [[ -n "$MIGRATED" ]]; then
      log "database backup: $MIGRATED"
      fail "LangGraph schema setup failed; db migrated, backup ${MIGRATED##*/}"
    fi
    fail "LangGraph schema setup failed"
  fi
}

image_git_sha() {  # image -> the GIT_SHA baked into it, or nothing
  dk image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$1" 2>/dev/null |
    sed -n 's/^GIT_SHA=//p' | head -n 1 || true
}

previous_target_sha() {  # -> the commit :previous was built from, or nothing
  # The image's own GIT_SHA beats the previous_sha file: the tag and the
  # file are written one after the other and can disagree after a crash.
  local from_image from_file
  from_image="$(image_git_sha "$NOUS_IMAGE:previous")"
  from_file="$(read_state previous_sha)"
  is_sha "$from_file" || from_file=""
  if is_sha "$from_image"; then
    if [[ -n "$from_file" && "$from_file" != "$from_image" ]]; then
      log "previous_sha (${from_file:0:12}) and $NOUS_IMAGE:previous (${from_image:0:12}) disagree; using the image's"
    fi
    printf '%s\n' "$from_image"
  else
    printf '%s\n' "$from_file"
  fi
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
    PREVIOUS_SHA=""
    if [[ -n "$RUNNING_IMAGE" ]]; then PREVIOUS_SHA="$(previous_target_sha)"; fi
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

hold_images() {
  # Docker's containerd image store (the default since Docker 29) deletes an
  # image, layers included, as soon as its last name goes, even while
  # containers still run it. The build moves :local off the image it named,
  # so before building, give each image a restore or a rollback needs a name
  # of its own, and use that name from here on. :rollback stays until the
  # next deploy replaces it; :pre-build goes once :local is settled.
  if [[ -n "$LOCAL_BEFORE" ]]; then
    dk tag "$LOCAL_BEFORE" "$NOUS_IMAGE:pre-build" >>"$NOUS_LOG_FILE" 2>&1 ||
      fail "could not name the current $NOUS_IMAGE:local image before building"
    LOCAL_BEFORE="$NOUS_IMAGE:pre-build"
  fi
  if [[ -n "$RUNNING_IMAGE" ]]; then
    if ! dk tag "$RUNNING_IMAGE" "$NOUS_IMAGE:rollback" >>"$NOUS_LOG_FILE" 2>&1; then
      if [[ "${NOUS_ALLOW_NO_ROLLBACK:-0}" != 1 ]]; then
        log "the running image $RUNNING_IMAGE is gone (Docker deleted it when it lost its last name); set NOUS_ALLOW_NO_ROLLBACK=1 to deploy without a rollback target"
        fail "the running image is gone, so a failed deploy could not roll back"
      fi
      log "WARNING: NOUS_ALLOW_NO_ROLLBACK=1: the running image is gone; a failure cannot roll back"
      RUNNING_IMAGE=""
      return 0
    fi
    RUNNING_IMAGE="$NOUS_IMAGE:rollback"
  fi
}

drop_pre_build() {  # once :local is settled, :pre-build is not needed
  if [[ "$LOCAL_BEFORE" == "$NOUS_IMAGE:pre-build" ]]; then
    dk image rm "$NOUS_IMAGE:pre-build" >/dev/null 2>&1 || true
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

app_services_healthy() {
  # Every app service, not only the backend: a worker or beat that cannot
  # start on the new image must fail the deploy too. A service with a
  # healthcheck (backend, celery-worker) must report healthy; one without
  # (celery-beat) must be running and never restarted since it was created,
  # so a crash loop caught between restarts does not pass.
  local service cid state
  for service in "${APP_SERVICES[@]}"; do
    cid="$(compose ps -q "$service" 2>/dev/null || true)"
    [[ -n "$cid" ]] || return 1
    state="$(dk inspect --format \
      '{{.State.Status}} {{.RestartCount}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
      "$cid" 2>/dev/null)" || return 1
    case "$state" in
      "running "*" healthy" | "running 0 none") ;;
      *) return 1 ;;
    esac
  done
}

wait_for_live_sha() {  # sha, or "" to check container health only
  local deadline=$((SECONDS + NOUS_HEALTH_TIMEOUT))
  while ((SECONDS <= deadline)); do
    if { [[ -z "$1" ]] || [[ "$(health_sha "$NOUS_LOCAL_HEALTH_URL")" == "$1" ]]; } &&
      app_services_healthy; then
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

record_verified_release() {
  # No environment contents in state. A failed write must not authorize
  # recreating one service with settings that its siblings never received.
  write_state verified_release "$1 $APP_ENV_DIGEST" ||
    log "WARNING: could not record verified release for recovery"
}

start_app_services() {
  APP_ENV_DIGEST="$(python3 -I -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$NOUS_ENV_FILE")" || return 1
  app_compose up -d --no-build --no-deps "${APP_SERVICES[@]}" >>"$NOUS_LOG_FILE" 2>&1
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
  ROLLBACK=failed
  dk tag "$RUNNING_IMAGE" "$NOUS_IMAGE:local"
  TAG_MOVED=0
  checkout_rollback_commit "$PREVIOUS_SHA"
  start_app_services || true
  if wait_for_live_sha "$PREVIOUS_SHA"; then
    ROLLBACK=health_only
    if [[ -n "$PREVIOUS_SHA" ]]; then
      ROLLBACK=restored
      record_verified_release "$PREVIOUS_SHA"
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
  VERIFIED=1
}

prune_images() {
  # Never remove the tag of an image that a container uses: it can be the last
  # name of the live image, for example after a --rollback that moved :local but
  # could not start it, and Docker's containerd store deletes an image with its
  # last name. If the containers cannot be read, remove nothing.
  local tags tag ids id used="" kept=0
  [[ "$NOUS_KEEP_IMAGES" =~ ^(0|[1-9][0-9]*)$ ]] || return 1
  ids="$(dk ps -aq 2>/dev/null)" || return 1
  if [[ -n "$ids" ]]; then
    # shellcheck disable=SC2086  # one word per container ID
    used="$(dk inspect --format '{{.Image}}' $ids 2>/dev/null)" || return 1
  fi
  tags="$(dk image ls "$NOUS_IMAGE" --format '{{.Tag}}' 2>/dev/null)" || return 1
  while read -r tag; do
    is_sha "$tag" || continue
    kept=$((kept + 1))
    if ((kept > NOUS_KEEP_IMAGES)); then
      id="$(dk image inspect --format '{{.Id}}' "$NOUS_IMAGE:$tag" 2>/dev/null || true)"
      [[ -n "$id" ]] || continue
      case $'\n'"$used"$'\n' in
        *$'\n'"$id"$'\n'*) continue ;;
      esac
      dk image rm "$NOUS_IMAGE:$tag" >/dev/null 2>&1 || true
    fi
  done <<<"$tags"
}

prune_build_cache() {
  # Least recently used first. Without --all, layers that an image still uses
  # are neither counted nor removed. buildx by name: "docker builder" is only
  # an alias for it, and without the plugin that command has other flags.
  run_limited "$NOUS_RECLAIM_TIMEOUT" dk buildx prune -f \
    --max-used-space "$NOUS_BUILD_CACHE_KEEP" >/dev/null 2>&1
}

trim_vm_disk() {
  # The VM's disk is a sparse file on the Mac. Blocks that Docker freed go back
  # to macOS only after a trim, which the VM itself runs once a week.
  local profile
  if ! profile="$(colima_profile)"; then
    log "not trimming the VM disk: $NOUS_DOCKER_CONTEXT is not a Colima context"
    return 0
  fi
  if ! command -v colima >/dev/null 2>&1; then
    log "not trimming the VM disk: colima is not on PATH"
    return 0
  fi
  log "trimming the disk of the Colima profile $profile"
  # fstrim's own line in the log says how much it trimmed. Into the file, not
  # $(...): an ssh connection left in the background would keep a pipe open.
  run_limited "$NOUS_RECLAIM_TIMEOUT" colima ssh -p "$profile" -- \
    sudo -n fstrim -v /var/lib/docker >>"$NOUS_LOG_FILE" 2>&1
}

reclaim_space() {  # best-effort: it can only add a warning
  # Call it with the lock held. Do not release the lock first: on_exit still
  # drops :pre-build, which could by then belong to another deploy.
  # The trim comes last: it hands back what the prunes freed.
  prune_build_cache || log "WARNING: could not prune the build cache (exit $?)"
  trim_vm_disk || log "WARNING: could not trim the VM disk (exit $?)"
}

finish() {
  # The new version is verified live. Record that first; every later step
  # is best-effort and can only add a warning, never fail the deploy.
  local public note=""
  record_verified_release "$SHA"
  write_state deployed_sha "$SHA" || {
    log "WARNING: could not write deployed_sha"
    note="; deployed_sha not written"
  }
  # :previous and previous_sha move together, and only after a verified
  # switch, so --rollback always gets a matching image and commit.
  if [[ "$KEEP_PREVIOUS" == 1 ]]; then
    log "left $NOUS_IMAGE:previous and previous_sha as they were"
  elif [[ -n "$RUNNING_IMAGE" ]]; then
    if ! dk tag "$RUNNING_IMAGE" "$NOUS_IMAGE:previous"; then
      log "WARNING: could not tag $NOUS_IMAGE:previous (rollback target may be stale)"
      note="$note; rollback target may be stale"
    elif [[ -n "$PREVIOUS_SHA" ]]; then
      write_state previous_sha "$PREVIOUS_SHA" ||
        log "WARNING: could not write previous_sha (rollback target may be stale)"
    else
      rm -f "$NOUS_STATE_DIR/previous_sha" || true  # unknown: --rollback checks health only
    fi
  fi
  prune_images || log "WARNING: could not prune old images"
  dk image prune -f >/dev/null 2>&1 || true  # dangling layers only
  if [[ "$(health_sha "$NOUS_PUBLIC_HEALTH_URL")" == "$SHA" ]]; then
    public="live at $NOUS_PUBLIC_HEALTH_URL"
  else
    public="live locally; $NOUS_PUBLIC_HEALTH_URL did not confirm"
    log "WARNING: $public"
  fi
  post_status "$SHA" success "$public$note"
  log "deployed ${SHA:0:12} ($public$note)"
  reclaim_space
}

manual_rollback() {
  local current
  acquire_lock
  ROLLBACK=manual
  current="$(read_state deployed_sha)"
  if ! dk image inspect "$NOUS_IMAGE:previous" >/dev/null 2>&1; then
    log "no previous image to roll back to"
    exit 1
  fi
  PREVIOUS_SHA="$(previous_target_sha)"
  # Pause and mark the current commit failed before touching anything, so a
  # rollback that stops halfway is never deployed over by poll.sh.
  write_state paused "rolled back from ${current:-unknown} at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  if [[ -n "$current" ]]; then mark_failures "$current" "$NOUS_MAX_FAILURES"; fi
  if ! dk tag "$NOUS_IMAGE:previous" "$NOUS_IMAGE:local"; then
    log "ROLLBACK FAILED: could not tag $NOUS_IMAGE:previous as :local; auto-deploy stays paused"
    exit 1
  fi
  checkout_rollback_commit "$PREVIOUS_SHA"
  if ! start_app_services; then
    log "ROLLBACK FAILED: compose up failed; auto-deploy stays paused"
    exit 1
  fi
  if wait_for_live_sha "$PREVIOUS_SHA"; then
    if [[ -n "$PREVIOUS_SHA" ]]; then
      record_verified_release "$PREVIOUS_SHA"
      write_state deployed_sha "$PREVIOUS_SHA"
      log "rolled back to ${PREVIOUS_SHA:0:12}; auto-deploy paused (deploy.sh --resume)"
    else
      rm -f "$NOUS_STATE_DIR/deployed_sha" "$NOUS_STATE_DIR/verified_release"
      log "rolled back to the previous image (commit unknown; checked by container health only); auto-deploy paused (deploy.sh --resume)"
    fi
    exit 0
  fi
  log "ROLLBACK FAILED: the previous version did not report healthy; auto-deploy stays paused"
  exit 1
}

pause_and_wait() {  # reason
  # No lock: a pause must land while a deploy runs. poll.sh checks it before
  # each deploy, and deploy.sh --from-poll again under the lock. Then wait
  # for a running deploy to finish, so a restore never races a migration.
  local pid checks every i=0
  write_state paused "paused by hand at $(date -u +%Y-%m-%dT%H:%M:%SZ): ${1:-no reason given}"
  log "auto-deploy paused (deploy.sh --resume)"
  checks="$(ceil_div "${NOUS_PAUSE_WAIT:-1800}" "${NOUS_PAUSE_INTERVAL:-1}")"
  every="$(ceil_div 30 "${NOUS_PAUSE_INTERVAL:-1}")"
  while pid="$(deploy_lock_pid)"; do
    if ((i >= checks)); then
      log "a deploy (pid $pid) still runs after ${NOUS_PAUSE_WAIT:-1800}s; auto-deploy stays paused"
      exit 75
    fi
    if ((i % every == 0)); then log "waiting for the running deploy (pid $pid) to finish"; fi
    i=$((i + 1))
    sleep "${NOUS_PAUSE_INTERVAL:-1}"
  done
  exit 0
}

main() {
  # Where a command failed: file:line, then the function stack and the lines
  # each function was called from (deploy.sh lines, for lib.sh helpers).
  trap 'ERR_LINE="${BASH_SOURCE[0]##*/}:$LINENO in ${FUNCNAME[*]:-main}, called from ${BASH_LINENO[*]:-}"' ERR
  trap on_exit EXIT
  case "${1:-}" in
    --recover) recover; return ;;
    --rollback) manual_rollback ;;
    --pause) pause_and_wait "${2:-}" ;;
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
  refuse_during_backup
  if [[ "$FROM_POLL" == 1 ]]; then
    # A --rollback or --pause may have landed since poll.sh checked.
    local failures
    failures="$(read_state "failures/$SHA")"
    [[ "$failures" =~ ^[0-9]+$ ]] || failures=0
    if [[ -f "$NOUS_STATE_DIR/paused" ]]; then
      log "skipping ${SHA:0:12}: auto-deploy is paused"
      exit 0
    fi
    if install_in_progress; then
      log "skipping ${SHA:0:12}: install.sh is reloading the agent"
      exit 0
    fi
    if ((failures >= NOUS_MAX_FAILURES)); then
      log "skipping ${SHA:0:12}: it failed $failures times"
      exit 0
    fi
  fi
  require_disk_space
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
  check_app_role_env
  checkout
  scan_compose
  inspect_current
  hold_images
  build_image
  migrate
  langgraph_owner_setup
  if [[ "$DRY_RUN" == 1 ]]; then
    restore_local
    log "dry run ok for ${SHA:0:12}"
    exit 0
  fi
  switch_and_verify
  finish
}

main "$@"
