#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Install the nous-home deployer into $NOUS_ROOT/deployer (default ~/nous) and
# load its LaunchAgent. Run it again after changing the scripts: the agent runs
# the installed copy, never this checkout.
#
#   install.sh            install and (re)load the LaunchAgent
#   install.sh --no-load  install only; run deploy.sh by hand first
#   install.sh --force    reload even while a deploy runs (that deploy is killed)
#
# Reloading the agent kills a running poll.sh and its deploy.sh, possibly in
# the middle of the switch. So while a deploy holds the lock, install.sh
# refuses to reload and exits 75, before it changes anything. --no-load never
# touches launchd and always runs.
#
# Exit codes: 0 ok, 1 failed, 2 usage, 75 a deploy is running.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
NOUS_LOG_TAG=install

LABEL=com.nous-home.deployer
AGENT_DIR="${NOUS_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
DEST="$NOUS_ROOT/deployer"
LAUNCHD_WAIT="${NOUS_LAUNCHD_WAIT:-10}"                  # seconds to wait for bootout
LAUNCHD_INTERVAL="${NOUS_LAUNCHD_INTERVAL:-0.5}"         # seconds between checks
BOOTSTRAP_RETRY_DELAY="${NOUS_BOOTSTRAP_RETRY_DELAY:-2}" # seconds before the one retry
LOAD=1
FORCE=0

usage() {
  printf 'usage: install.sh [--no-load] [--force]\n' >&2
  exit 2
}

die() {  # exit-code message
  log "$2"
  printf 'install.sh: %s\n' "$2" >&2
  exit "$1"
}

for arg in "$@"; do
  case "$arg" in
    --no-load) LOAD=0 ;;
    --force) FORCE=1 ;;
    *) usage ;;
  esac
done

# The path goes into a sed replacement and an XML plist unescaped.
case "$NOUS_ROOT" in
  *[\&\<\>\|\\]*) die 1 "NOUS_ROOT must not contain & < > | or \\" ;;
esac

if ((LOAD)); then
  # Mark the reload before checking the lock: from here on, poll.sh skips,
  # and deploy.sh --from-poll re-checks the marker under the lock, so no new
  # deploy starts between the check below and the bootout.
  mkdir -p "$NOUS_STATE_DIR"
  printf 'install.sh pid %s\n' "$$" >"$NOUS_INSTALL_MARKER"
  trap 'rm -f "$NOUS_INSTALL_MARKER"' EXIT
fi

if ((LOAD)) && pid="$(deploy_lock_pid)"; then
  if ((FORCE)); then
    log "WARNING: --force: reloading $LABEL while deploy pid $pid runs; it will be killed"
  else
    die 75 "a deploy (pid $pid) holds $NOUS_LOCK_DIR; reloading $LABEL would kill it. Wait for it to finish, or run with --no-load (copies only) or --force"
  fi
fi

mkdir -p "$DEST" "$NOUS_STATE_DIR" "$NOUS_BACKUP_DIR" "$AGENT_DIR" "$(dirname "$NOUS_LOG_FILE")"
chmod 700 "$NOUS_BACKUP_DIR"
for file in lib.sh deploy.sh poll.sh; do
  install -m 0755 "$SCRIPT_DIR/$file" "$DEST/$file"
done
sed "s|__NOUS_ROOT__|$NOUS_ROOT|g" "$SCRIPT_DIR/$LABEL.plist" >"$AGENT_DIR/$LABEL.plist.tmp"
mv "$AGENT_DIR/$LABEL.plist.tmp" "$AGENT_DIR/$LABEL.plist"

if ((LOAD)); then
  DOMAIN="gui/$(id -u)"
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  # A bootstrap straight after a bootout can fail with "Bootstrap failed: 5:
  # Input/output error" while the old job is still unloading: wait for it.
  # Count checks, not SECONDS: SECONDS has whole-second steps.
  checks="$(ceil_div "$LAUNCHD_WAIT" "$LAUNCHD_INTERVAL")"
  checked=0
  while launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; do
    checked=$((checked + 1))
    if ((checked >= checks)); then
      log "WARNING: $LABEL still loaded ${LAUNCHD_WAIT}s after bootout; bootstrapping anyway"
      break
    fi
    sleep "$LAUNCHD_INTERVAL"
  done
  if ! launchctl bootstrap "$DOMAIN" "$AGENT_DIR/$LABEL.plist"; then
    log "launchctl bootstrap failed; retrying in ${BOOTSTRAP_RETRY_DELAY}s"
    sleep "$BOOTSTRAP_RETRY_DELAY"
    launchctl bootstrap "$DOMAIN" "$AGENT_DIR/$LABEL.plist" ||
      die 1 "launchctl bootstrap failed twice for $AGENT_DIR/$LABEL.plist; $LABEL is not loaded"
  fi
  log "installed $DEST and loaded $LABEL"
else
  log "installed $DEST; $LABEL written but not loaded"
fi
