#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Prove that a backup.sh snapshot restores: load it into throwaway containers
# and compare them with the snapshot's manifest.
#
#   restore-check.sh                 check the newest complete local snapshot
#   restore-check.sh <snapshot-dir>  check that snapshot
#   restore-check.sh --offbox        fetch the latest off-box snapshot and check it
#
# It never touches the live stack. It uses plain `docker` commands (never
# Compose), mounts nothing, publishes no port, refuses to start if one of its
# names is taken, and removes only containers and networks that have both the
# exact name it chose and its own label.
#
# Exit codes: 0 every check passed (or was skipped because the manifest says
# that the snapshot lacks that store), 1 failed, 2 usage, 128+n stopped by a
# signal.
set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
NOUS_LOG_TAG=restore-check

POSTGRES_IMAGE=pgvector/pgvector:pg17
NEO4J_IMAGE=neo4j:5.26-community
DATABASE=restore_check
LABEL=com.nous-home.restore-check
PREFIX="nous-restore-check-$$"
NETWORK="$PREFIX-net"
POSTGRES="$PREFIX-postgres"
NEO4J="$PREFIX-neo4j"
# The installed copy has no repository next to it, so the SQL comes from the
# release checkout.
INIT_SQL="${NOUS_RESTORE_INIT_SQL:-$NOUS_RELEASE_DIR/config/docker-compose/nous-home-postgres-init.sql}"
START_TIMEOUT="${NOUS_RESTORE_START_TIMEOUT:-180}"  # seconds for one database to come up

WORK=""         # private temporary directory
CHILD=""        # pid of the long command that run_child waits for
NAMES_FREE=0    # 1 once our names were checked: only then may cleanup remove them
FINISHED=0      # 1 once every check has run, or die() has said why not
ERR_LINE=""
FAILURES=0
RESULT=""       # passed or failed, once every check has run
SKIPPED=""      # ", <store> SKIPPED" for each store the snapshot lacks
POSTGRES_UP=0   # 1 while the restored database can be queried
NEO4J_UP=0

usage() {
  printf 'usage: restore-check.sh [<snapshot-dir> | --offbox]\n' >&2
  exit 2
}

say() {
  printf '%s\n' "$*"
  # lib.sh's log() echoes to a terminal; the line above did that already.
  log "$*" 2>/dev/null
}

die() {
  say "FAILED: $*"
  FINISHED=1
  exit 1
}

report() {  # PASS|FAIL|SKIPPED name detail
  case "$1" in
    FAIL) FAILURES=$((FAILURES + 1)) ;;
    SKIPPED) SKIPPED="$SKIPPED, $2 SKIPPED" ;;
  esac
  say "$(printf '%-7s %-28s %s' "$1" "$2" "$3")"
}

check_equal() {  # name expected actual
  local verdict=FAIL
  if [[ "$2" == "$3" ]]; then verdict=PASS; fi
  report "$verdict" "$1" "expected $2, actual $3"
}

check_range() {  # name low high actual
  local verdict=FAIL expected="$2"
  if [[ "$2" != "$3" ]]; then expected="$2 to $3"; fi
  if [[ "$3" == unknown ]]; then
    # backup.sh could not count a second time, so the writes since the first
    # count are not bounded. Only an empty store is certainly wrong.
    expected="about $2 (not counted after the dump)"
    if [[ "$4" =~ ^[0-9]+$ ]] && (($4 > 0 || $2 == 0)); then verdict=PASS; fi
  elif [[ "$4" =~ ^[0-9]+$ ]] && (($4 >= $2 && $4 <= $3)); then
    verdict=PASS
  fi
  report "$verdict" "$1" "expected $expected, actual $4"
}

has_line() {  # text line
  case $'\n'"$1"$'\n' in
    *$'\n'"$2"$'\n'*) return 0 ;;
  esac
  return 1
}

run_child() {  # stdin-file stdout-file stderr-file command...
  # bash runs a trap only once the foreground command has ended. Waiting for
  # a background child instead lets a signal stop a long restore at once.
  local in="$1" out="$2" err="$3" rc=0
  shift 3
  "$@" <"$in" >"$out" 2>"$err" &
  CHILD=$!
  wait "$CHILD" || rc=$?
  CHILD=""
  return "$rc"
}

# --- cleanup --------------------------------------------------------------

drop_container() {  # name -> remove it with its anonymous volumes, if it is ours
  local names owner
  if ! names="$(dk ps -a --format '{{.Names}}' 2>/dev/null)"; then
    say "WARNING: could not list containers; $1 may be left behind"
    return 1
  fi
  has_line "$names" "$1" || return 0
  owner="$(dk container inspect --format "{{index .Config.Labels \"$LABEL\"}}" "$1" 2>/dev/null || true)"
  if [[ "$owner" != "$$" ]]; then
    say "WARNING: $1 does not carry this run's label; left alone"
    return 1
  fi
  if ! dk rm -f -v "$1" >/dev/null 2>&1; then
    say "WARNING: could not remove container $1"
    return 1
  fi
}

drop_network() {
  local names owner
  if ! names="$(dk network ls --format '{{.Name}}' 2>/dev/null)"; then
    say "WARNING: could not list networks; $NETWORK may be left behind"
    return 1
  fi
  has_line "$names" "$NETWORK" || return 0
  owner="$(dk network inspect --format "{{index .Labels \"$LABEL\"}}" "$NETWORK" 2>/dev/null || true)"
  if [[ "$owner" != "$$" ]]; then
    say "WARNING: $NETWORK does not carry this run's label; left alone"
    return 1
  fi
  if ! dk network rm "$NETWORK" >/dev/null 2>&1; then
    say "WARNING: could not remove network $NETWORK"
    return 1
  fi
}

on_exit() {
  local rc=$? clean=1
  trap - EXIT ERR
  trap '' INT TERM HUP  # a second Ctrl-C must not cut the cleanup short
  set +e
  if [[ -n "$CHILD" ]]; then
    kill "$CHILD" 2>/dev/null
    wait "$CHILD" 2>/dev/null
  fi
  if [[ "$NAMES_FREE" == 1 ]]; then
    drop_container "$POSTGRES" || clean=0
    drop_container "$NEO4J" || clean=0
    drop_network || clean=0
  fi
  if [[ -n "$WORK" ]]; then rm -rf "$WORK" || clean=0; fi
  if [[ "$rc" != 0 && "$FINISHED" == 0 ]]; then
    say "FAILED: stopped before every check ran (exit $rc${ERR_LINE:+, last error at $ERR_LINE})"
  fi
  if [[ "$rc" == 0 && "$clean" == 0 ]]; then rc=1; fi
  # The result is final only now: a failed cleanup fails the run too. Record a
  # run that stopped early as well, or an older "passed" would stay.
  if [[ -z "$RESULT" ]]; then SKIPPED=", not every check ran"; fi
  if [[ "$clean" == 0 ]]; then SKIPPED="$SKIPPED, cleanup incomplete"; fi
  if [[ "$rc" != 0 || -z "$RESULT" ]]; then RESULT=failed; fi
  write_state last_restore_check \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ) $SOURCE $SNAPSHOT_NAME $RESULT$SKIPPED" || rc=1
  say "restore check of $SNAPSHOT_NAME: $RESULT$SKIPPED ($FAILURES failed)"
  exit "$rc"
}

# --- the snapshot ---------------------------------------------------------

newest_snapshot() {  # -> the newest complete snapshot; fails if there is none
  local dir name newest=""
  # The names are UTC timestamps, so the glob's order is their age.
  for dir in "$NOUS_NIGHTLY_DIR"/*; do
    name="${dir##*/}"
    if [[ -d "$dir" && "$name" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then newest="$dir"; fi
  done
  [[ -n "$newest" ]] || return 1
  printf '%s\n' "$newest"
}

is_private_file() {  # path -> true for a regular file with mode 600
  python3 -I -c 'import os, stat, sys
info = os.lstat(sys.argv[1])
sys.exit(not (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600))' "$1" 2>/dev/null
}

restic_restore() {  # target -> run by run_child in a subshell, so no setting leaks out
  # Errors in the file could quote a secret: drop them, like backup.sh does.
  set +u
  set -a
  # shellcheck source=/dev/null
  . "$NOUS_BACKUP_ENV_FILE" >/dev/null 2>&1 || {
    printf '%s is not valid shell syntax\n' "${NOUS_BACKUP_ENV_FILE##*/}" >&2
    exit 1
  }
  set +a
  # Only the snapshot directory, by its name. backup.sh can add the live env
  # file to the push: keep that secret off the disk, whatever its path was on
  # the Mac that pushed it.
  local d='[0-9]'
  exec restic restore latest --host nous-home --tag nous-home \
    --include "$d$d$d$d$d$d$d${d}T$d$d$d$d$d${d}Z" --target "$1"
}

# restic restores the snapshot under its original absolute path. Prints the one
# snapshot directory below argv[1]. It does not look inside a snapshot, whose
# objects can have any name.
FIND_SNAPSHOT='
import os, re, sys
found = []
for path, dirs, files in os.walk(sys.argv[1]):
    named = re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", os.path.basename(path))
    if "SHA256SUMS" in files and (named or path == sys.argv[1]):
        found.append(path)
        dirs[:] = []
if len(found) != 1:
    sys.exit("expected one snapshot in the restic restore, found %d" % len(found))
print(found[0])
'

fetch_offbox() {  # sets SNAPSHOT
  local target="$WORK/offbox"
  command -v restic >/dev/null || die "restic is not installed"
  [[ -f "$NOUS_BACKUP_ENV_FILE" ]] || die "no off-box settings: $NOUS_BACKUP_ENV_FILE is missing"
  is_private_file "$NOUS_BACKUP_ENV_FILE" || die "$NOUS_BACKUP_ENV_FILE must be a file with mode 600"
  mkdir "$target"
  say "fetching the latest off-box snapshot"
  if ! run_child /dev/null "$WORK/out" "$WORK/err" restic_restore "$target"; then
    # The repository URL can hold a login.
    tail -n 5 "$WORK/err" | sed 's#://[^/@[:space:]]*@#://***@#g' >&2
    die "restic could not restore the latest snapshot"
  fi
  SNAPSHOT="$(python3 -I -c "$FIND_SNAPSHOT" "$target" 2>"$WORK/err")" || die "$(cat "$WORK/err")"
}

# Hashes every file against SHA256SUMS, and requires that the two name the same
# set of files. Prints "files N", "objects COUNT BYTES" and one "bad" line per
# problem. Names are printed with ascii(), so that no object key can write
# control characters to the terminal.
VERIFY_FILES='
import hashlib, os, re, stat, sys
os.chdir(sys.argv[1])
bad, sums = [], {}
def problem(path, reason):
    bad.append("bad %s: %s" % (ascii(os.fsdecode(path)), reason))
try:
    with open("SHA256SUMS", "rb") as fh:
        lines = fh.read().split(b"\n")
except OSError:
    lines = []
    problem(b"SHA256SUMS", "missing or unreadable")
for line in lines:
    if not line:
        continue
    match = re.fullmatch(rb"(\\?)([0-9a-f]{64}) [ *](.+)", line, re.S)
    if not match:
        problem(b"SHA256SUMS", "malformed line")
        continue
    path = match[3]
    if match[1]:  # shasum escapes a name that holds a newline or a backslash
        path = re.sub(rb"\\(.)", lambda m: b"\n" if m[1] == b"n" else m[1], path)
    sums[os.path.normpath(path)] = match[2].decode()
seen, count, size = set(), 0, 0
for top, dirs, files in os.walk(b"."):
    for name in files + [d for d in dirs if os.path.islink(os.path.join(top, d))]:
        path = os.path.normpath(os.path.join(top, name))
        if path == b"SHA256SUMS":
            continue
        if name == b".DS_Store" and path not in sums:
            continue  # Finder leaves these behind
        seen.add(path)
        info = os.lstat(path)
        if path.startswith(b"objects/"):
            count += 1
            size += info.st_size
        if not stat.S_ISREG(info.st_mode):
            problem(path, "not a regular file")
        elif path not in sums:
            problem(path, "not in SHA256SUMS")
        else:
            digest = hashlib.sha256()
            with open(path, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(block)
            if digest.hexdigest() != sums[path]:
                problem(path, "checksum mismatch")
for path in sorted(set(sums) - seen):
    problem(path, "missing")
print("files %d" % len(seen))
print("objects %d %d" % (count, size))
print("\n".join(bad))
'

check_files() {  # sets OBJECT_COUNT and OBJECT_BYTES
  local kind rest files=0 bad=0 first=""
  OBJECT_COUNT=unknown
  OBJECT_BYTES=unknown
  if ! run_child /dev/null "$WORK/files" "$WORK/err" python3 -I -c "$VERIFY_FILES" "$SNAPSHOT"; then
    report FAIL checksums "expected a readable snapshot, actual: $(tail -n 1 "$WORK/err")"
    return 0
  fi
  while read -r kind rest; do
    case "$kind" in
      files) files="$rest" ;;
      objects)
        OBJECT_COUNT="${rest% *}"
        OBJECT_BYTES="${rest#* }"
        ;;
      bad)
        bad=$((bad + 1))
        if ((bad == 1)); then first="$rest"; fi
        ;;
    esac
  done <"$WORK/files"
  if ((bad == 0)); then
    report PASS checksums "expected 0 problems, actual 0 in $files files"
  else
    report FAIL checksums "expected 0 problems, actual $bad in $files files; first: $first"
  fi
}

# Turns manifest.json into plain "kind value..." lines, and refuses anything
# that does not have the documented shape. The names it prints match a strict
# pattern, so the shell and SQL only ever see safe words.
READ_MANIFEST='
import json, re, sys
def need(ok, what):
    if not ok:
        sys.exit("manifest.json: " + what)
def number(value, what):
    need(type(value) is int and 0 <= value < 2**53, what + " must be a whole number")
    return value
def pair(value, what):
    need(type(value) is list and len(value) == 2, what + " must be a pair")
    return "%d %d" % tuple(sorted(number(v, what) for v in value))
def neo4j_pair(value, what):
    if type(value) is list and len(value) == 2 and value[1] is None:
        return "%d unknown" % number(value[0], what)
    return pair(value, what)
def section(parent, key):
    need(type(parent.get(key)) is dict, key + " must be an object")
    return parent[key]
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
except (OSError, ValueError):
    data = None
need(type(data) is dict, "missing or not a JSON object")
need(data.get("version") == 1, "version must be 1")
out = []
postgres = section(data, "postgres")
revisions = postgres.get("alembic")
need(type(revisions) is list and revisions, "postgres.alembic must list a revision")
for revision in revisions:
    need(type(revision) is str and re.fullmatch(r"[A-Za-z0-9_.-]+", revision), "bad alembic revision")
    out.append("alembic " + revision)
out.append("tables %d" % number(postgres.get("public_tables"), "postgres.public_tables"))
rows = section(postgres, "rows")
for table in ("documents", "chat_messages", "organizations"):
    need(table in rows, "postgres.rows lacks " + table)
for table in rows:
    need(re.fullmatch(r"[a-z_][a-z0-9_]*", table), "bad table name in postgres.rows")
    out.append("rows %s %s" % (table, pair(rows[table], "postgres.rows." + table)))
need("neo4j" in data, "neo4j is missing (null means skipped)")
if data["neo4j"] is None:
    out.append("neo4j-skipped")
else:
    neo4j = section(data, "neo4j")
    for kind in ("nodes", "relationships"):
        out.append("%s %s" % (kind, neo4j_pair(neo4j.get(kind), "neo4j." + kind)))
need("objects" in data, "objects is missing (null means skipped)")
if data["objects"] is None:
    out.append("objects-skipped")
else:
    objects = section(data, "objects")
    for key in ("count", "bytes"):
        out.append("object-%s %d" % (key, number(objects.get(key), "objects." + key)))
print("\n".join(out))
'

manifest() {  # kind -> the values of that kind, one line each
  awk -v kind="$1" '$1 == kind { sub(/^[^ ]+ ?/, ""); print }' "$WORK/manifest"
}

# --- throwaway containers -------------------------------------------------

check_names_free() {
  local containers networks name
  containers="$(dk ps -a --format '{{.Names}}')" || die "docker is not reachable (context $NOUS_DOCKER_CONTEXT)"
  networks="$(dk network ls --format '{{.Name}}')" || die "could not list the docker networks"
  for name in "$POSTGRES" "$NEO4J"; do
    if has_line "$containers" "$name"; then die "refusing to run: a container named $name already exists"; fi
  done
  if has_line "$networks" "$NETWORK"; then die "refusing to run: a network named $NETWORK already exists"; fi
  NAMES_FREE=1
}

start_container() {  # name docker-run-arguments...
  local name="$1"
  shift
  dk run -d --name "$name" --label "$LABEL=$$" --network "$NETWORK" --memory 1g "$@" \
    >/dev/null 2>"$WORK/err"
}

wait_ready() {  # name probe... -> runs the probe in the container until it works
  local name="$1" deadline=$((SECONDS + START_TIMEOUT))
  shift
  while ! dk exec "$name" "$@" </dev/null >/dev/null 2>&1; do
    if [[ "$(dk container inspect --format '{{.State.Running}}' "$name" 2>/dev/null || true)" != true ]]; then
      printf 'the container stopped\n' >"$WORK/err"
      return 1
    fi
    if ((SECONDS >= deadline)); then
      printf 'not ready after %s seconds\n' "$START_TIMEOUT" >"$WORK/err"
      return 1
    fi
    sleep 1
  done
}

reason() {  # -> one line of the last command's errors
  # Prefer the error line itself. PostgreSQL's DETAIL and CONTEXT lines can
  # quote rows of real data, so never print those. The rest is neo4j-admin's
  # progress and its closing hint.
  local line lines
  lines="$(tr '\r' '\n' <"$WORK/err" | grep -Ev "^(DETAIL|CONTEXT|Files|Done):|^Run with '--verbose'|^[[:space:]]*$" || true)"
  line="$(grep -iE 'error|failed' <<<"$lines" | head -n 1 || true)"
  if [[ -z "$line" ]]; then line="${lines##*$'\n'}"; fi
  printf '%s' "${line:0:300}"
}

# --- PostgreSQL -----------------------------------------------------------

# Reads the dump's post-data SQL and prints SQL that creates every role that a
# policy names, unless it is there: the application role's name is a setting of
# the live server. pg_dump writes a policy's roles on its first line. A name
# with unusual characters gets no role; the restore then fails and names it.
# shellcheck disable=SC2016  # Python and SQL, not shell expansions
POLICY_ROLES='
import re, sys
name = r"(?:\"(?:[^\"]|\"\")+\"|[a-z_][a-z0-9_$]*)"
policy = re.compile(
    r"CREATE POLICY %s ON %s(?:\.%s)?(?: AS RESTRICTIVE)?(?: FOR [A-Z]+)? TO (%s(?:, %s)*)" % ((name,) * 5)
)
roles = set()
with open(sys.argv[1], encoding="utf-8", errors="surrogateescape") as fh:
    for line in fh:
        match = policy.match(line)
        if match:
            roles.update(re.findall(name, match[1]))
for role in sorted(roles):
    role = role.strip("\"")
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", role):
        print("DO $r$ BEGIN CREATE ROLE \"%s\" NOLOGIN; "
              "EXCEPTION WHEN duplicate_object THEN NULL; END $r$;" % role)
'

create_policy_roles() {  # fails with the cause in $WORK/err
  run_child "$SNAPSHOT/postgres.dump" "$WORK/post-data.sql" "$WORK/err" dk exec -i "$POSTGRES" \
    pg_restore --section=post-data -f - || return 1
  python3 -I -c "$POLICY_ROLES" "$WORK/post-data.sql" >"$WORK/roles.sql" 2>"$WORK/err" || return 1
  [[ -s "$WORK/roles.sql" ]] || return 0
  run_child "$WORK/roles.sql" /dev/null "$WORK/err" dk exec -i "$POSTGRES" \
    psql -X -q -v ON_ERROR_STOP=1 -U postgres -d "$DATABASE"
}

restore_postgres() {  # fails with the cause in $WORK/err
  # /dev/shm: Docker's 64 MB is too small for a parallel HNSW index build.
  # The password is never used: psql connects over the container's socket.
  start_container "$POSTGRES" --shm-size 256m -e POSTGRES_DB="$DATABASE" \
    -e POSTGRES_PASSWORD="unused-$RANDOM$RANDOM$RANDOM" "$POSTGRES_IMAGE" || return 1
  # Over TCP: the image's first-start server listens on its socket only, and
  # goes away again.
  wait_ready "$POSTGRES" pg_isready -q -h 127.0.0.1 -U postgres -d "$DATABASE" || return 1
  run_child "$INIT_SQL" /dev/null "$WORK/err" dk exec -i "$POSTGRES" \
    psql -X -q -v ON_ERROR_STOP=1 -U postgres -d "$DATABASE" || return 1
  # Owners and grants name roles of the live server that do not exist here,
  # so leave them out. No option leaves out the roles that policies name.
  create_policy_roles || return 1
  run_child "$SNAPSHOT/postgres.dump" /dev/null "$WORK/err" dk exec -i "$POSTGRES" \
    pg_restore --exit-on-error --no-owner --no-privileges -U postgres -d "$DATABASE" || return 1
}

pg_value() {  # sql -> its result, or "unavailable"
  if [[ "$POSTGRES_UP" == 1 ]] &&
    dk exec "$POSTGRES" psql -X -A -t -q -v ON_ERROR_STOP=1 -U postgres -d "$DATABASE" \
      -c "$1" </dev/null 2>/dev/null; then
    return 0
  fi
  printf 'unavailable\n'
}

one_line() { LC_ALL=C sort | tr '\n' ' ' | sed 's/ $//'; }

check_postgres() {
  local table low high
  say "restoring PostgreSQL"
  if [[ ! -f "$SNAPSHOT/postgres.dump" ]]; then
    report FAIL "postgres restore" "expected postgres.dump, actual missing"
  elif restore_postgres; then
    POSTGRES_UP=1
    report PASS "postgres restore" "expected a clean pg_restore, actual clean"
  else
    report FAIL "postgres restore" "expected a clean pg_restore, actual: $(reason)"
  fi
  check_equal "postgres alembic" "$(manifest alembic | one_line)" \
    "$(pg_value 'SELECT version_num FROM public.alembic_version' | one_line)"
  check_equal "postgres public tables" "$(manifest tables)" \
    "$(pg_value "SELECT count(*) FROM pg_catalog.pg_tables WHERE schemaname = 'public'")"
  # The builder cannot reopen process substitutions through /dev/fd.
  manifest rows >"$WORK/rows"
  while read -r table low high; do
    check_range "postgres rows $table" "$low" "$high" "$(pg_value "SELECT count(*) FROM public.\"$table\"")"
  done <"$WORK/rows"
  # Give its memory back before Neo4j starts: the live stack shares this VM.
  # On failure the exit trap tries again and turns the result into a failure.
  POSTGRES_UP=0
  drop_container "$POSTGRES" || true
}

# --- Neo4j ----------------------------------------------------------------

restore_neo4j() {  # fails with the cause in $WORK/err
  # The database must be down while it loads, and its files live in this
  # container's own anonymous volume. So the container first waits, and hands
  # over to the image's normal entrypoint once the dump is loaded.
  start_container "$NEO4J" -e NEO4J_AUTH=none \
    -e NEO4J_server_memory_heap_initial__size=256m \
    -e NEO4J_server_memory_heap_max__size=384m \
    -e NEO4J_server_memory_pagecache_size=128m \
    --entrypoint /bin/bash "$NEO4J_IMAGE" \
    -c 'until [ -e /tmp/loaded ]; do sleep 1; done; exec /startup/docker-entrypoint.sh neo4j' || return 1
  # As the image's own user, or the server could not open the loaded files.
  run_child "$SNAPSHOT/neo4j.dump" /dev/null "$WORK/err" dk exec -i -u neo4j "$NEO4J" \
    neo4j-admin database load neo4j --from-stdin --overwrite-destination=true || return 1
  dk exec "$NEO4J" touch /tmp/loaded </dev/null 2>"$WORK/err" || return 1
  wait_ready "$NEO4J" cypher-shell 'RETURN 1' || return 1
}

neo4j_value() {  # cypher -> the last line of its result, or "unavailable"
  local out
  if [[ "$NEO4J_UP" == 1 ]] &&
    out="$(dk exec "$NEO4J" cypher-shell --format plain "$1" </dev/null 2>/dev/null)"; then
    printf '%s\n' "${out##*$'\n'}"
    return 0
  fi
  printf 'unavailable\n'
}

check_neo4j() {
  local low high
  if grep -qx neo4j-skipped "$WORK/manifest"; then
    report SKIPPED neo4j "expected no dump (null in the manifest), actual not checked"
    return 0
  fi
  say "restoring Neo4j"
  if [[ ! -f "$SNAPSHOT/neo4j.dump" ]]; then
    report FAIL "neo4j restore" "expected neo4j.dump, actual missing"
  elif restore_neo4j; then
    NEO4J_UP=1
    report PASS "neo4j restore" "expected a clean load and start, actual clean"
  else
    report FAIL "neo4j restore" "expected a clean load and start, actual: $(reason)"
  fi
  manifest nodes >"$WORK/nodes"
  read -r low high <"$WORK/nodes"
  check_range "neo4j nodes" "$low" "$high" "$(neo4j_value 'MATCH (n) RETURN count(n)')"
  manifest relationships >"$WORK/relationships"
  read -r low high <"$WORK/relationships"
  check_range "neo4j relationships" "$low" "$high" "$(neo4j_value 'MATCH ()-[r]->() RETURN count(r)')"
}

# --- main -----------------------------------------------------------------

[[ $# -le 1 ]] || usage
SOURCE=local
SNAPSHOT=""
SNAPSHOT_NAME="an unknown snapshot"
case "${1-}" in
  --offbox) SOURCE=offbox ;;
  -*) usage ;;
  "") if [[ $# == 1 ]]; then usage; fi ;;
  *) SNAPSHOT="$1" ;;
esac

trap on_exit EXIT
trap 'ERR_LINE="line $LINENO"' ERR
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

umask 077
WORK="$(mktemp -d "${TMPDIR:-/tmp}/nous-restore-check.XXXXXX")"
[[ -r "$INIT_SQL" ]] || die "the PostgreSQL init SQL is missing: $INIT_SQL"

if [[ "$SOURCE" == offbox ]]; then
  fetch_offbox
elif [[ -z "$SNAPSHOT" ]]; then
  SNAPSHOT="$(newest_snapshot)" || die "no complete snapshot in $NOUS_NIGHTLY_DIR"
fi
[[ -d "$SNAPSHOT" ]] || die "no such snapshot directory: $SNAPSHOT"
SNAPSHOT="$(cd "$SNAPSHOT" && pwd)"
SNAPSHOT_NAME="${SNAPSHOT##*/}"
case "$SNAPSHOT_NAME" in
  *.partial) die "$SNAPSHOT_NAME is an unfinished snapshot" ;;
esac
say "checking the $SOURCE snapshot $SNAPSHOT_NAME"

check_files
if python3 -I -c "$READ_MANIFEST" "$SNAPSHOT/manifest.json" >"$WORK/manifest" 2>"$WORK/err"; then
  check_names_free
  dk network create --internal --label "$LABEL=$$" "$NETWORK" >/dev/null ||
    die "could not create the network $NETWORK"
  check_postgres
  check_neo4j
  if grep -qx objects-skipped "$WORK/manifest"; then
    report SKIPPED objects "expected no copy (null in the manifest), actual not checked"
  else
    check_equal "objects count" "$(manifest object-count)" "$OBJECT_COUNT"
    check_equal "objects bytes" "$(manifest object-bytes)" "$OBJECT_BYTES"
  fi
else
  # Nothing to compare a restore with.
  report FAIL manifest "expected a version 1 manifest, actual $(tail -n 1 "$WORK/err")"
fi

RESULT=passed
if ((FAILURES > 0)); then RESULT=failed; fi
FINISHED=1  # on_exit cleans up, then records and prints the result
if ((FAILURES > 0)); then exit 1; fi
