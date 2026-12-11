#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Deploy one commit of NOUS to the nous-home Compose stack on the Mac mini.
#
#   deploy.sh <sha>            deploy a full 40-character commit SHA
#   deploy.sh --dry-run <sha>  check out, scan, build and check migrations; change nothing
#   deploy.sh --rollback       go back to the previous image and pause auto-deploy
#   deploy.sh --resume         let poll.sh deploy again after a rollback
#
# Exit codes: 0 ok, 1 failed (rolled back where possible), 2 usage,
# 75 another deploy is running.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
NOUS_LOG_TAG=deploy

APP_SERVICES=(backend celery-worker celery-beat)
LOCK_DIR="$NOUS_STATE_DIR/lock"
DRY_RUN=0
SHA=""
PREVIOUS_SHA=""
BACKUP_FILE=""
MIGRATED=""
TAG_MOVED=0

usage() {
  printf 'usage: deploy.sh [--dry-run] <40-char sha> | --rollback | --resume\n' >&2
  exit 2
}

acquire_lock() {
  mkdir -p "$NOUS_STATE_DIR"
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    local pid
    pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      log "another deploy (pid $pid) is running"
      exit 75
    fi
    log "clearing a stale lock (pid ${pid:-unknown})"
    rm -f "$LOCK_DIR/pid"
    rmdir "$LOCK_DIR"
    mkdir "$LOCK_DIR"
  fi
  printf '%s\n' "$$" >"$LOCK_DIR/pid"
  trap 'rm -f "$LOCK_DIR/pid"; rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT
}

restore_previous_tag() {
  if dk image inspect "$NOUS_IMAGE:previous" >/dev/null 2>&1; then
    dk tag "$NOUS_IMAGE:previous" "$NOUS_IMAGE:local"
  fi
  TAG_MOVED=0
}

fail() {
  log "FAILED: $*"
  if [[ "$TAG_MOVED" == 1 ]]; then restore_previous_tag; fi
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
  rendered="$(GIT_SHA="$SHA" compose config 2>/dev/null)" ||
    fail "compose config failed (check $NOUS_ENV_FILE)"
  if grep -Eiq 'amazonaws|rds\.|elasticache|digitalocean' <<<"$rendered"; then
    fail "the rendered compose config names an AWS or DigitalOcean endpoint"
  fi
}

check_health_reports_sha() {
  # Health verification and rollback compare /health's git_sha, which the
  # backend returns only with HEALTH_EXPOSE_BUILD_SHA=true. Without it every
  # deploy would roll back, so stop before building. A backend that does not
  # answer at all is not this case: a deploy may be the fix for it.
  local cid body
  cid="$(compose ps -q backend 2>/dev/null || true)"
  [[ -n "$cid" ]] || return 0
  body="$(curl -fsS -m 10 "$NOUS_LOCAL_HEALTH_URL" 2>/dev/null || true)"
  if [[ -z "$body" ]]; then
    log "WARNING: the running backend did not answer $NOUS_LOCAL_HEALTH_URL"
    return 0
  fi
  [[ -n "$(sha_from_health_body <<<"$body")" ]] ||
    fail "/health reports no git_sha; set HEALTH_EXPOSE_BUILD_SHA=true in the env file"
}

build_image() {
  local cid running
  PREVIOUS_SHA="$(read_state deployed_sha)"
  if [[ -z "$PREVIOUS_SHA" ]]; then PREVIOUS_SHA="$(health_sha "$NOUS_LOCAL_HEALTH_URL")"; fi
  cid="$(compose ps -q backend 2>/dev/null || true)"
  if [[ -n "$cid" ]]; then
    running="$(dk inspect --format '{{.Image}}' "$cid")"
    dk tag "$running" "$NOUS_IMAGE:previous"
  elif dk image inspect "$NOUS_IMAGE:local" >/dev/null 2>&1; then
    # Nothing runs: :local is the newest known-good image, and an older
    # :previous must never be restored over it.
    dk tag "$NOUS_IMAGE:local" "$NOUS_IMAGE:previous"
  fi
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
  compose run --rm --no-deps -T --entrypoint alembic backend upgrade heads \
    >>"$NOUS_LOG_FILE" 2>&1 || fail "alembic upgrade failed; database backup: $BACKUP_FILE"
  MIGRATED="$BACKUP_FILE"
}

backend_healthy() {
  local cid
  cid="$(compose ps -q backend 2>/dev/null || true)"
  [[ -n "$cid" ]] &&
    [[ "$(dk inspect --format '{{.State.Health.Status}}' "$cid" 2>/dev/null)" == healthy ]]
}

wait_for_live_sha() {  # sha
  local deadline=$((SECONDS + NOUS_HEALTH_TIMEOUT))
  while ((SECONDS <= deadline)); do
    if [[ "$(health_sha "$NOUS_LOCAL_HEALTH_URL")" == "$1" ]] && backend_healthy; then
      return 0
    fi
    sleep "$NOUS_HEALTH_INTERVAL"
  done
  return 1
}

start_app_services() {
  compose up -d --no-build --no-deps "${APP_SERVICES[@]}" >>"$NOUS_LOG_FILE" 2>&1
}

rollback_and_fail() {
  local note=""
  log "rolling back: $*"
  if [[ -n "$MIGRATED" ]]; then note="; database was migrated, backup $MIGRATED"; fi
  if ! dk image inspect "$NOUS_IMAGE:previous" >/dev/null 2>&1; then
    TAG_MOVED=0
    fail "$*; no previous image to roll back to$note"
  fi
  restore_previous_tag
  start_app_services || true
  if [[ -n "$PREVIOUS_SHA" ]] && wait_for_live_sha "$PREVIOUS_SHA"; then
    fail "$*; rolled back to ${PREVIOUS_SHA:0:12}$note"
  fi
  fail "$*; ROLLBACK NOT VERIFIED$note"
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
  if [[ -n "$PREVIOUS_SHA" ]]; then write_state previous_sha "$PREVIOUS_SHA"; fi
  write_state deployed_sha "$SHA"
  prune_images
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
  restore_previous_tag
  start_app_services || { log "compose up failed during rollback"; exit 1; }
  write_state paused "rolled back from ${current:-unknown} at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  if [[ -n "$current" ]]; then mark_failures "$current" "$NOUS_MAX_FAILURES"; fi
  if [[ -n "$PREVIOUS_SHA" ]] && wait_for_live_sha "$PREVIOUS_SHA"; then
    write_state deployed_sha "$PREVIOUS_SHA"
    log "rolled back to ${PREVIOUS_SHA:0:12}; auto-deploy paused (deploy.sh --resume)"
    exit 0
  fi
  log "rollback started but the previous version did not report healthy"
  exit 1
}

main() {
  case "${1:-}" in
    --rollback) manual_rollback ;;
    --resume)
      rm -f "$NOUS_STATE_DIR/paused"
      log "auto-deploy resumed"
      exit 0
      ;;
    --dry-run)
      DRY_RUN=1
      SHA="${2:-}"
      ;;
    *) SHA="${1:-}" ;;
  esac
  is_sha "$SHA" || usage
  acquire_lock
  [[ -f "$NOUS_ENV_FILE" ]] || fail "missing $NOUS_ENV_FILE"
  if [[ "$DRY_RUN" == 1 ]]; then
    log "dry run for ${SHA:0:12}"
  else
    log "deploying ${SHA:0:12}"
    post_status "$SHA" pending "deploying to nous-home"
  fi
  checkout
  scan_compose
  check_health_reports_sha
  build_image
  migrate
  if [[ "$DRY_RUN" == 1 ]]; then
    restore_previous_tag
    log "dry run ok for ${SHA:0:12}"
    exit 0
  fi
  switch_and_verify
  finish
}

main "$@"
