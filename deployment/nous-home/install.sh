#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Install the nous-home deployer and backup scripts into $NOUS_ROOT/deployer
# (default ~/nous) and load the deployer's LaunchAgent. Run it again after
# changing the scripts: the agents run the installed copy, never this checkout.
#
#   install.sh                install and (re)load the deployer agent
#   install.sh --with-backup  also (re)load the nightly backup agent
#   install.sh --no-load      install only; run deploy.sh by hand first
#   install.sh --force        reload even while a deploy or a backup runs (it is
#                             killed if its agent is one of those reloaded)
#
# The backup agent stops Neo4j for a short time every night, so it is loaded
# only on request. Without --with-backup its plist is written, but the agent
# is left as it is, loaded or not.
#
# Reloading the deployer agent kills a running poll.sh and its deploy.sh,
# possibly in the middle of the switch; reloading the backup agent kills its
# running backup.sh. So while a deploy or a backup runs, install.sh refuses to
# reload and exits 75, before it changes anything. --no-load never touches
# launchd and always runs.
#
# Exit codes: 0 ok, 1 failed, 2 usage, 75 a deploy or a backup is running.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
NOUS_LOG_TAG=install

LABEL=com.nous-home.deployer
BACKUP_LABEL=com.nous-home.backup
AGENT_DIR="${NOUS_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
DEST="$NOUS_ROOT/deployer"
LAUNCHD_WAIT="${NOUS_LAUNCHD_WAIT:-10}"                  # seconds to wait for bootout
# The backup plist's ExitTimeOut: how long launchd lets a killed backup.sh
# start Neo4j again before the job is gone.
LAUNCHD_BACKUP_WAIT="${NOUS_LAUNCHD_BACKUP_WAIT:-180}"
LAUNCHD_INTERVAL="${NOUS_LAUNCHD_INTERVAL:-0.5}"         # seconds between checks
BOOTSTRAP_RETRY_DELAY="${NOUS_BOOTSTRAP_RETRY_DELAY:-2}" # seconds before the one retry
LOAD=1
WITH_BACKUP=0
FORCE=0

usage() {
  printf 'usage: install.sh [--no-load | --with-backup] [--force]\n' >&2
  exit 2
}

die() {  # exit-code message
  log "$2"
  printf 'install.sh: %s\n' "$2" >&2
  exit "$1"
}

refuse_during_backup() {
  local pid
  pid="$(backup_pid)" || pid="$(backup_push_pid)" || return 0
  if ((FORCE)); then
    log "WARNING: --force: reloading while backup pid $pid runs; reloading $BACKUP_LABEL kills it"
  else
    die 75 "a backup (pid $pid) is running. Wait for it to finish, or run with --no-load (copies only) or --force"
  fi
}

reload_agent() {  # label
  local label="$1" wait="$LAUNCHD_WAIT" domain checks checked=0
  if [[ "$label" == "$BACKUP_LABEL" ]]; then wait="$LAUNCHD_BACKUP_WAIT"; fi
  domain="gui/$(id -u)"
  launchctl bootout "$domain/$label" 2>/dev/null || true
  # A bootstrap straight after a bootout can fail with "Bootstrap failed: 5:
  # Input/output error" while the old job is still unloading: wait for it.
  # Count checks, not SECONDS: SECONDS has whole-second steps.
  checks="$(ceil_div "$wait" "$LAUNCHD_INTERVAL")"
  while launchctl print "$domain/$label" >/dev/null 2>&1; do
    checked=$((checked + 1))
    if ((checked >= checks)); then
      log "WARNING: $label still loaded ${wait}s after bootout; bootstrapping anyway"
      break
    fi
    sleep "$LAUNCHD_INTERVAL"
  done
  if ! launchctl bootstrap "$domain" "$AGENT_DIR/$label.plist"; then
    log "launchctl bootstrap failed; retrying in ${BOOTSTRAP_RETRY_DELAY}s"
    sleep "$BOOTSTRAP_RETRY_DELAY"
    launchctl bootstrap "$domain" "$AGENT_DIR/$label.plist" ||
      die 1 "launchctl bootstrap failed twice for $AGENT_DIR/$label.plist; $label is not loaded"
  fi
  log "loaded $label"
}

for arg in "$@"; do
  case "$arg" in
    --no-load) LOAD=0 ;;
    --with-backup) WITH_BACKUP=1 ;;
    --force) FORCE=1 ;;
    *) usage ;;
  esac
done
# --no-load loads nothing, so it cannot also load the backup agent.
if ((WITH_BACKUP && !LOAD)); then usage; fi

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
if ((LOAD)); then refuse_during_backup; fi

mkdir -p "$DEST" "$NOUS_STATE_DIR" "$NOUS_BACKUP_DIR" "$AGENT_DIR" "$(dirname "$NOUS_LOG_FILE")"
chmod 700 "$NOUS_BACKUP_DIR"
for file in lib.sh deploy.sh poll.sh backup.sh restore-check.sh; do
  install -m 0755 "$SCRIPT_DIR/$file" "$DEST/$file"
done
for label in "$LABEL" "$BACKUP_LABEL"; do
  sed "s|__NOUS_ROOT__|$NOUS_ROOT|g" "$SCRIPT_DIR/$label.plist" >"$AGENT_DIR/$label.plist.tmp"
  mv "$AGENT_DIR/$label.plist.tmp" "$AGENT_DIR/$label.plist"
done
log "installed $DEST and wrote both LaunchAgents"

if ((WITH_BACKUP)); then
  # Before the deployer agent, straight after another look: the nightly run
  # does not check install.sh's marker and may have started meanwhile.
  refuse_during_backup
  reload_agent "$BACKUP_LABEL"
fi
if ((LOAD)); then
  reload_agent "$LABEL"
else
  log "$LABEL and $BACKUP_LABEL written but not loaded"
fi
