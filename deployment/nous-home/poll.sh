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

main() {
  local candidate deployed failures rc pid
  if [[ -f "$NOUS_STATE_DIR/paused" ]]; then return 0; fi
  # launchd never overlaps two polls, so this is a deploy started by hand.
  # Leave the release clone alone until it finishes.
  if pid="$(deploy_lock_pid)"; then
    log "a deploy (pid $pid) is running; skipping this poll"
    return 0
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
  # Never go backwards: skip a candidate that is already in the deployed history.
  if [[ -n "$deployed" ]] &&
    git -C "$NOUS_RELEASE_DIR" merge-base --is-ancestor "$candidate" "$deployed" 2>/dev/null; then
    log "skipping ${candidate:0:12}: older than the deployed ${deployed:0:12}"
    mark_failures "$candidate" "$NOUS_MAX_FAILURES"
    return 0
  fi

  log "new green commit ${candidate:0:12} (deployed: ${deployed:-none})"
  rc=0
  "$SCRIPT_DIR/deploy.sh" "$candidate" || rc=$?
  case "$rc" in
    0) rm -f "$NOUS_STATE_DIR/failures/$candidate" ;;
    75) log "another deploy is running; will try ${candidate:0:12} again next poll" ;;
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
