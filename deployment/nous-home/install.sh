#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Install only the selected jobs into the user's LaunchAgents directory.
#   install.sh --no-load                   copy scripts only, even across login
#   install.sh --with-backup               nightly backups and Neo4j recovery
#   install.sh --with-deploy               automatic deployment only
#   install.sh --with-backup --with-deploy both sets of jobs
# Add --force to reload during a running job. Reloading can kill that job.
# Unselected agents and their plist files are always left alone.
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
RECOVERY_LABEL=com.nous-home.backup-recovery
AGENT_DIR="${NOUS_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
DEST="$NOUS_ROOT/deployer"
LAUNCHD_WAIT="${NOUS_LAUNCHD_WAIT:-10}"                  # seconds to wait for bootout
# The backup plist's ExitTimeOut: how long launchd lets a killed backup.sh
# start Neo4j again before the job is gone.
LAUNCHD_BACKUP_WAIT="${NOUS_LAUNCHD_BACKUP_WAIT:-180}"
LAUNCHD_INTERVAL="${NOUS_LAUNCHD_INTERVAL:-0.5}"         # seconds between checks
BOOTSTRAP_RETRY_DELAY="${NOUS_BOOTSTRAP_RETRY_DELAY:-2}" # seconds before the one retry
NO_LOAD=0
WITH_DEPLOY=0
WITH_BACKUP=0
FORCE=0

usage() {
  printf 'usage: install.sh --no-load | (--with-backup | --with-deploy | --with-backup --with-deploy) [--force]\n' >&2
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
  if [[ "$label" != "$LABEL" ]]; then wait="$LAUNCHD_BACKUP_WAIT"; fi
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
    --no-load) NO_LOAD=1 ;;
    --with-deploy) WITH_DEPLOY=1 ;;
    --with-backup) WITH_BACKUP=1 ;;
    --force) FORCE=1 ;;
    *) usage ;;
  esac
done
# Never infer permission to enable a job from an omitted mode or --force.
if ((NO_LOAD)); then
  if ((WITH_DEPLOY || WITH_BACKUP || FORCE)); then usage; fi
elif ((!WITH_DEPLOY && !WITH_BACKUP)); then
  usage
fi

# The path goes into a sed replacement and an XML plist unescaped.
case "$NOUS_ROOT" in
  *[\&\<\>\|\\]*) die 1 "NOUS_ROOT must not contain & < > | or \\" ;;
esac

if ((WITH_DEPLOY)); then
  # Mark the reload before checking the lock: from here on, poll.sh skips,
  # and deploy.sh --from-poll re-checks the marker under the lock, so no new
  # deploy starts between the check below and the bootout.
  mkdir -p "$NOUS_STATE_DIR"
  printf 'install.sh pid %s\n' "$$" >"$NOUS_INSTALL_MARKER"
  trap 'rm -f "$NOUS_INSTALL_MARKER"' EXIT
fi

if ((!NO_LOAD)) && pid="$(deploy_lock_pid)"; then
  if ((FORCE)); then
    log "WARNING: --force: installing while deploy pid $pid runs; reloading $LABEL would kill it"
  else
    die 75 "a deploy (pid $pid) holds $NOUS_LOCK_DIR; reloading $LABEL would kill it. Wait for it to finish, or run with --no-load (copies only) or --force"
  fi
fi
if ((!NO_LOAD)); then refuse_during_backup; fi

mkdir -p "$DEST" "$NOUS_STATE_DIR" "$NOUS_BACKUP_DIR" "$(dirname "$NOUS_LOG_FILE")"
chmod 700 "$NOUS_BACKUP_DIR"
files=(lib.sh)
if ((NO_LOAD || WITH_DEPLOY)); then files+=(monitor.py deploy.sh poll.sh); fi
if ((NO_LOAD || WITH_BACKUP)); then files+=(backup.sh restore-check.sh recover-neo4j.sh); fi
for file in "${files[@]}"; do
  install -m 0755 "$SCRIPT_DIR/$file" "$DEST/$file"
done
log "installed scripts in $DEST"

# A plist in LaunchAgents persists across logins even without bootstrap.
if ((NO_LOAD)); then exit 0; fi
mkdir -p "$AGENT_DIR"
install_agent() {
  local label="$1"
  sed "s|__NOUS_ROOT__|$NOUS_ROOT|g" "$SCRIPT_DIR/$label.plist" >"$AGENT_DIR/$label.plist.tmp"
  mv "$AGENT_DIR/$label.plist.tmp" "$AGENT_DIR/$label.plist"
  reload_agent "$label"
}

if ((WITH_BACKUP)); then
  # Keep crash recovery available even on a host with no deployer installed.
  # The nightly run could have started since our initial check.
  refuse_during_backup
  install_agent "$RECOVERY_LABEL"
  refuse_during_backup
  install_agent "$BACKUP_LABEL"
fi
if ((WITH_DEPLOY)); then install_agent "$LABEL"; fi
