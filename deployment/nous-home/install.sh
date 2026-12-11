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
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$AGENT_DIR/$LABEL.plist" ||
    die 1 "launchctl bootstrap failed for $AGENT_DIR/$LABEL.plist; $LABEL is not loaded"
  log "installed $DEST and loaded $LABEL"
else
  log "installed $DEST; $LABEL written but not loaded"
fi
