#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# The backup recovery agent can run without poll.sh or deploy.sh installed.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
NOUS_LOG_TAG=backup-recovery

# Only an interrupted dump needs attention. backup.sh rechecks under its
# marker in case a backup, deploy or legacy poll starts between these checks.
if [[ -f "$NOUS_NEO4J_STOPPED_FILE" ]] && ! backup_pid >/dev/null && ! deploy_lock_pid >/dev/null; then
  "$SCRIPT_DIR/backup.sh" --start-neo4j ||
    log "Neo4j may still be down after an interrupted backup. Will retry next interval."
fi
