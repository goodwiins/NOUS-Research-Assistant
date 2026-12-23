#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Deploy the newest green develop commit to nous-home if it is new.
# The com.nous-home.deployer LaunchAgent runs this every 120 s. It stays
# quiet when there is nothing to do, and it always exits 0 so launchd keeps
# the schedule. A failed deploy.sh is logged with its exit code and the
# commit's failure count; after NOUS_MAX_FAILURES failures the commit is
# skipped until a newer green commit appears.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
NOUS_LOG_TAG=poll

in_clone() { git -C "$NOUS_RELEASE_DIR" "$@" 2>/dev/null; }

skip_reason() {  # candidate deployed -> why not to deploy candidate, or nothing
  local candidate="$1" deployed="$2"
  is_sha "$deployed" || return 0
  # Never go backwards.
  if in_clone merge-base --is-ancestor "$candidate" "$deployed"; then
    printf 'older than'
    return 0
  fi
  # Move forward only along develop. That rule needs a deployed commit that
  # is on develop: a PR-branch commit (later squash-merged) or a --rollback
  # target may not be, and develop must still be able to replace it.
  if in_clone merge-base --is-ancestor "$deployed" "refs/remotes/origin/$NOUS_BRANCH" &&
    ! in_clone merge-base --is-ancestor "$deployed" "$candidate"; then
    printf 'not a descendant of'
  fi
}

rotate_log() {
  # One old generation, deployer.log.1. Never while a deploy or a backup
  # writes the log.
  local size
  [[ -f "$NOUS_LOG_FILE" ]] || return 0
  size="$(wc -c <"$NOUS_LOG_FILE")"
  ((size > NOUS_LOG_MAX_BYTES)) || return 0
  if deploy_lock_pid >/dev/null || backup_pid >/dev/null; then return 0; fi
  mv -f "$NOUS_LOG_FILE" "$NOUS_LOG_FILE.1"
  log "rotated the log ($size bytes) to ${NOUS_LOG_FILE##*/}.1"
}

main() {
  local candidate deployed failures rc pid reason
  rotate_log
  # A backup was killed, or the power went, while Neo4j was down for its dump.
  # A pause must not keep Neo4j down, so do this first. backup.sh does it under
  # its own marker, so it cannot cross a backup that starts at this moment, and
  # it does not wait for Neo4j to turn healthy.
  if [[ -f "$NOUS_NEO4J_STOPPED_FILE" ]] && ! backup_pid >/dev/null && ! deploy_lock_pid >/dev/null; then
    "$SCRIPT_DIR/backup.sh" --start-neo4j ||
      log "Neo4j may still be down after an interrupted backup; will retry next poll"
  fi
  if [[ -f "$NOUS_STATE_DIR/paused" ]]; then return 0; fi
  if install_in_progress; then
    log "install.sh is reloading the agent; skipping this poll"
    return 0
  fi
  if [[ -f "$NOUS_INSTALL_MARKER" ]]; then
    # Older than NOUS_INSTALL_STALE: an install.sh that crashed.
    log "removing a stale install marker ($NOUS_INSTALL_MARKER)"
    rm -f "$NOUS_INSTALL_MARKER"
  fi
  # launchd never overlaps two polls, so this is a deploy started by hand.
  # Leave the release clone alone until it finishes.
  if pid="$(deploy_lock_pid)"; then
    log "a deploy (pid $pid) is running; skipping this poll"
    return 0
  fi
  # A deploy now would change the compose file and the database under the
  # backup. deploy.sh checks again under its lock.
  if pid="$(backup_pid)"; then
    log "a backup (pid $pid) is running; skipping this poll"
    return 0
  fi

  # Check the running release even when GitHub is down or the SHA is unchanged.
  # A failed repair must never block a newer green fix or spend its retry budget.
  if [[ -s "$NOUS_STATE_DIR/deployed_sha" || -s "$NOUS_STATE_DIR/verified_release" ]]; then
    "$SCRIPT_DIR/deploy.sh" --recover || log "stack check deferred or failed (exit $?)"
  fi

  candidate="$(gh run list -R "$NOUS_REPO" --workflow "Test Pipeline" \
    --branch "$NOUS_BRANCH" --event push --status success --limit 1 \
    --json headSha --jq '.[0].headSha // ""' 2>>"$NOUS_LOG_FILE")" || {
    log "could not query GitHub for green $NOUS_BRANCH runs"
    return 0
  }
  is_sha "$candidate" || return 0

  deployed="$(read_state deployed_sha)"
  if [[ "$candidate" == "$deployed" ]]; then return 0; fi
  failures="$(read_state "failures/$candidate")"
  # Only a plain number reaches the arithmetic below.
  [[ "$failures" =~ ^[0-9]+$ ]] || failures=0
  if ((failures >= NOUS_MAX_FAILURES)); then return 0; fi

  ensure_release_clone >>"$NOUS_LOG_FILE" 2>&1 || {
    log "git fetch failed"
    return 0
  }
  if ! git -C "$NOUS_RELEASE_DIR" cat-file -e "$candidate^{commit}" 2>/dev/null; then
    log "${candidate:0:12} is not in the release clone after the fetch; will retry next poll"
    return 0
  fi
  reason="$(skip_reason "$candidate" "$deployed")"
  if [[ -n "$reason" ]]; then
    log "skipping ${candidate:0:12}: $reason the deployed ${deployed:0:12}"
    mark_failures "$candidate" "$NOUS_MAX_FAILURES"
    return 0
  fi
  # A green run can outlive its commit: a force-push or abandoned history
  # leaves it off the branch. Deploy only what is on the fetched branch.
  if ! in_clone merge-base --is-ancestor "$candidate" "refs/remotes/origin/$NOUS_BRANCH"; then
    log "skipping ${candidate:0:12}: not on $NOUS_BRANCH"
    mark_failures "$candidate" "$NOUS_MAX_FAILURES"
    return 0
  fi

  # At login Colima may not be up yet: that is not the commit's fault.
  dk info >/dev/null 2>&1 || {
    log "docker ($NOUS_DOCKER_CONTEXT) unreachable; will retry next poll"
    return 0
  }

  log "new green commit ${candidate:0:12} (deployed: ${deployed:-none})"
  rc=0
  # --from-poll: deploy.sh re-checks the pause and the failure count under
  # the lock, and exits 0 without deploying if either changed meanwhile.
  "$SCRIPT_DIR/deploy.sh" --from-poll "$candidate" || rc=$?
  case "$rc" in
    0)
      if [[ "$(read_state deployed_sha)" == "$candidate" ]]; then
        rm -f "$NOUS_STATE_DIR/failures/$candidate"
      fi
      ;;
    75) log "a deploy or a backup is running; will try ${candidate:0:12} again next poll" ;;
    *)
      failures=$((failures + 1))
      mark_failures "$candidate" "$failures"
      log "deploy.sh ${candidate:0:12} exited $rc; failure $failures/$NOUS_MAX_FAILURES"
      if ((failures >= NOUS_MAX_FAILURES)); then
        log "giving up on ${candidate:0:12}; delete $NOUS_STATE_DIR/failures/$candidate to retry it"
      fi
      ;;
  esac
  return 0
}

main "$@"
