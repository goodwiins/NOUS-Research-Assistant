# nous-home Auto-Deploy Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Every `develop` commit whose Test Pipeline push run succeeds deploys itself to the nous-home Compose stack on the Mac mini. Failed deploys roll back automatically, and each deploy reports a `nous-home/deploy` commit status on GitHub.

**Architecture:** A user LaunchAgent on the Mac mini runs `poll.sh` every 120 s. `poll.sh` asks GitHub for the newest green `develop` commit and runs `deploy.sh <sha>` when that commit is newer than the deployed one. `deploy.sh` works through these steps:

1. Check out the commit in a dedicated clone.
2. Scan the rendered compose file for AWS or DigitalOcean endpoints.
3. Build the image.
4. If migrations are pending, run `pg_dump` and then `alembic upgrade heads`.
5. Restart only the backend and the two Celery services.
6. Check that `/health` reports the new `git_sha`.
7. Roll back to the `previous` image if any step fails.

Design: [`2026-12-10-nous-home-auto-deploy-design.md`](2026-12-10-nous-home-auto-deploy-design.md). Linear: GOO-1051.

**Tech Stack:** Bash 3.2. The scripts must run on macOS `/bin/bash`, so they can't use associative arrays, `mapfile` or `${var,,}`. They also use the Docker CLI with the Colima context `colima-nous-home`, Docker Compose, the `gh` CLI, `curl`, launchd, and pytest for the tests. In the tests, stub `docker`, `gh`, `curl` and `launchctl` executables come first on `PATH`, and git is real.

**Conventions:**

* Work in `.worktrees/goo-1051` on branch `allocs16/goo-1051-deploy-auto-deploy-green-develop-to-the`.
* Stage files by explicit path. Never use `git stash`.
* Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

**Run tests with:**

```bash
python3 -m pytest tests/unit/scripts/test_nous_home_deployer.py --confcutdir=tests/unit/scripts -q -p no:cacheprovider --no-cov
```

CI runs the same command for the whole folder ("Script and NOUS instruction contracts" in Lightweight Checks). Locally, use any Python that has `pytest` and `pytest-cov` installed.

---

### Task 1: Test harness and the failing `deploy.sh` tests

**Files:**
- Create: `tests/unit/scripts/test_nous_home_deployer.py`

**Step 1: Write the harness and the deploy tests**

```python
"""Behaviour tests for the nous-home deployer (deployment/nous-home/).

The scripts drive docker, gh, curl and launchctl. Stub versions of those four
commands come first on PATH. The stubs share one JSON state file that models
the image tags, the live backend and GitHub. git is real: each test gets a
throwaway origin repository with a develop branch.
"""

from __future__ import annotations

import json
import os
import plistlib
import stat
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
DEPLOYER = ROOT / "deployment" / "nous-home"
BASH = "/bin/bash"
IMAGE = "nous-home/backend"
OLD_SHA = "a" * 40

STUB_COMMON = r'''
import json, os, sys
IMAGE = "nous-home/backend"
def load():
    with open(os.environ["STUB_STATE"]) as fh:
        return json.load(fh)
def save(state):
    with open(os.environ["STUB_STATE"], "w") as fh:
        json.dump(state, fh)
def record(name, argv):
    with open(os.environ["STUB_CALLS"], "a") as fh:
        fh.write(name + " " + " ".join(argv) + "\n")
'''

DOCKER_STUB = r'''
def main(argv):
    record("docker", argv)
    if argv[:1] == ["--context"]:
        argv = argv[2:]
    state = load()
    images = state["images"]
    if argv[0] == "compose":
        rest = argv[1:]
        while rest and rest[0] in ("-f", "--project-directory", "--env-file"):
            rest = rest[2:]
        sub, args = rest[0], rest[1:]
        if sub == "config":
            if state.get("fail_config"):
                return 1
            print(state.get("rendered", "services: {}"))
        elif sub == "build":
            if state.get("fail_build"):
                return 1
            images[IMAGE + ":local"] = os.environ.get("GIT_SHA", "unknown")
        elif sub == "ps":
            if state.get("running"):
                print("cid-backend")
        elif sub == "run":
            alembic = args[args.index("backend") + 1:]
            if alembic == ["heads"]:
                print("\n".join(r + " (head)" for r in state["heads"]))
            elif alembic == ["current"]:
                print("\n".join(r + " (head)" for r in state["current"]))
            elif alembic[:1] == ["upgrade"]:
                if state.get("fail_migrate"):
                    return 1
                state["current"] = list(state["heads"])
        elif sub == "exec":
            if state.get("fail_dump"):
                return 1
            sys.stdout.write("PGDMP-fake-dump")
        elif sub == "up":
            new = images.get(IMAGE + ":local", "")
            state["live"] = "crashed" if state.get("crash_sha") == new else new
            state["running"] = True
        save(state)
        return 0
    if argv[0] == "inspect":
        fmt = argv[argv.index("--format") + 1]
        if fmt == "{{.Image}}":
            print("img-" + state["live"])
        elif fmt == "{{.State.Health.Status}}":
            print("unhealthy" if state["live"] == "crashed" else "healthy")
        return 0
    if argv[0] == "tag":
        src, dst = argv[1], argv[2]
        value = src[4:] if src.startswith("img-") else images.get(src)
        if value is None:
            return 1
        images[dst] = value
        save(state)
        return 0
    if argv[:2] == ["image", "inspect"]:
        return 0 if argv[-1] in images else 1
    if argv[:2] == ["image", "ls"]:
        tags = [k.split(":", 1)[1] for k in images if k.startswith(IMAGE + ":")]
        print("\n".join(reversed(tags)))
        return 0
    if argv[:2] == ["image", "rm"]:
        images.pop(argv[-1], None)
        save(state)
    return 0

sys.exit(main(sys.argv[1:]))
'''

CURL_STUB = r'''
argv = sys.argv[1:]
record("curl", argv)
state = load()
url = argv[-1]
if state["live"] == "crashed" or (state.get("public_down") and "127.0.0.1" not in url):
    sys.exit(22)
print(json.dumps({"status": "healthy", "git_sha": state["live"]}))
'''

GH_STUB = r'''
argv = sys.argv[1:]
record("gh", argv)
state = load()
if argv[:2] == ["run", "list"]:
    if state.get("gh_down"):
        sys.exit(1)
    print(state.get("green", ""))
elif argv[:1] == ["api"]:
    fields = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-f")
    sha = [a for a in argv if "/statuses/" in a][0].rsplit("/", 1)[1]
    fields["sha"] = sha
    state["statuses"].append(fields)
    save(state)
'''

LAUNCHCTL_STUB = r'''
record("launchctl", sys.argv[1:])
'''


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


class Rig:
    """A fake Mac mini: stub tools, an origin repo, and a NOUS_ROOT."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        stubs = {
            "docker": DOCKER_STUB,
            "gh": GH_STUB,
            "curl": CURL_STUB,
            "launchctl": LAUNCHCTL_STUB,
        }
        for name, body in stubs.items():
            path = bin_dir / name
            path.write_text("#!/usr/bin/env python3\n" + STUB_COMMON + body)
            path.chmod(0o755)
        self.calls_file = tmp / "calls.log"
        self.calls_file.touch()
        self.state_file = tmp / "stub-state.json"

        self.origin = tmp / "origin"
        self.origin.mkdir()
        _git(self.origin, "init", "-q", "-b", "develop")
        compose = self.origin / "config/docker-compose/docker-compose.nous-home.yml"
        compose.parent.mkdir(parents=True)
        compose.write_text("name: nous-home\n")
        _git(self.origin, "add", ".")
        _git(self.origin, "commit", "-q", "-m", "c1")
        self.c1 = _git(self.origin, "rev-parse", "HEAD")
        (self.origin / "README.md").write_text("two\n")
        _git(self.origin, "add", ".")
        _git(self.origin, "commit", "-q", "-m", "c2")
        self.c2 = _git(self.origin, "rev-parse", "HEAD")

        self.root = tmp / "nous"
        self.root.mkdir()
        (self.root / ".env.nous-home").write_text("POSTGRES_PASSWORD=test\n")
        (tmp / "home").mkdir()
        self._save(
            {
                "images": {f"{IMAGE}:local": OLD_SHA},
                "live": OLD_SHA,
                "running": True,
                "heads": ["rev2"],
                "current": ["rev2"],
                "statuses": [],
            }
        )
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp / "home"),
            "NOUS_ROOT": str(self.root),
            "NOUS_REMOTE_URL": str(self.origin),
            "NOUS_HEALTH_TIMEOUT": "1",
            "NOUS_HEALTH_INTERVAL": "0.1",
            "NOUS_LAUNCH_AGENTS_DIR": str(tmp / "LaunchAgents"),
            "STUB_STATE": str(self.state_file),
            "STUB_CALLS": str(self.calls_file),
        }

    def _save(self, state: dict) -> None:
        self.state_file.write_text(json.dumps(state))

    def state(self) -> dict:
        return json.loads(self.state_file.read_text())

    def update(self, **changes: object) -> None:
        state = self.state()
        state.update(changes)
        self._save(state)

    def run(self, script: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, str(DEPLOYER / script), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=120,
        )

    def calls(self) -> list[str]:
        return self.calls_file.read_text().splitlines()

    def log(self) -> str:
        path = self.root / "logs" / "deployer.log"
        return path.read_text() if path.exists() else ""

    def read_state(self, name: str) -> str:
        path = self.root / "state" / name
        return path.read_text().strip() if path.exists() else ""

    def write_state(self, name: str, value: str) -> None:
        path = self.root / "state" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n")


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def _ups(rig: Rig) -> list[str]:
    return [c for c in rig.calls() if c.startswith("docker") and " up -d " in c]


# --- deploy.sh -----------------------------------------------------------


def test_deploy_switches_only_the_app_services(rig: Rig) -> None:
    result = rig.run("deploy.sh", rig.c2)
    assert result.returncode == 0, rig.log()
    state = rig.state()
    assert state["live"] == rig.c2
    assert state["images"][f"{IMAGE}:previous"] == OLD_SHA
    assert state["images"][f"{IMAGE}:{rig.c2}"] == rig.c2
    ups = _ups(rig)
    assert len(ups) == 1
    assert ups[0].endswith("up -d --no-build --no-deps backend celery-worker celery-beat")
    assert rig.read_state("deployed_sha") == rig.c2
    assert rig.read_state("previous_sha") == OLD_SHA
    assert [s["state"] for s in state["statuses"]] == ["pending", "success"]
    assert {s["context"] for s in state["statuses"]} == {"nous-home/deploy"}
    assert not any("pg_dump" in c or "upgrade heads" in c for c in rig.calls())


def test_pending_migration_is_backed_up_before_upgrade(rig: Rig) -> None:
    rig.update(current=["rev1"])
    result = rig.run("deploy.sh", rig.c2)
    assert result.returncode == 0, rig.log()
    calls = rig.calls()
    dump = next(i for i, c in enumerate(calls) if "pg_dump" in c)
    upgrade = next(i for i, c in enumerate(calls) if "upgrade heads" in c)
    up = next(i for i, c in enumerate(calls) if " up -d " in c)
    assert dump < upgrade < up
    backups = list((rig.root / "backups").glob(f"pre-{rig.c2[:12]}-*.dump"))
    assert len(backups) == 1
    assert backups[0].read_text() == "PGDMP-fake-dump"
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    assert rig.state()["current"] == ["rev2"]


def test_failed_migration_leaves_the_old_containers_running(rig: Rig) -> None:
    rig.update(current=["rev1"], fail_migrate=True)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    state = rig.state()
    assert state["live"] == OLD_SHA
    assert state["images"][f"{IMAGE}:local"] == OLD_SHA
    assert _ups(rig) == []
    assert state["statuses"][-1]["state"] == "failure"
    assert "backup" in state["statuses"][-1]["description"]
    assert rig.read_state("deployed_sha") == ""


def test_compose_scan_blocks_aws_endpoints(rig: Rig) -> None:
    rig.update(rendered="DATABASE_URL: postgresql://u@db.x.rds.amazonaws.com/nous")
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    assert not any(" build " in c for c in rig.calls())
    assert rig.state()["live"] == OLD_SHA


def test_forced_health_failure_rolls_back(rig: Rig) -> None:
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_FAIL_HEALTH="1")
    assert result.returncode == 1
    state = rig.state()
    assert state["live"] == OLD_SHA
    assert state["images"][f"{IMAGE}:local"] == OLD_SHA
    assert len(_ups(rig)) == 2
    assert "rolled back to " + OLD_SHA[:12] in state["statuses"][-1]["description"]
    assert rig.read_state("deployed_sha") == ""


def test_unhealthy_new_image_rolls_back(rig: Rig) -> None:
    rig.update(crash_sha=rig.c2)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    assert rig.state()["live"] == OLD_SHA


def test_public_url_failure_does_not_roll_back(rig: Rig) -> None:
    rig.update(public_down=True)
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    status = rig.state()["statuses"][-1]
    assert status["state"] == "success"
    assert "did not confirm" in status["description"]


def test_dry_run_changes_nothing(rig: Rig) -> None:
    rig.update(current=["rev1"])
    result = rig.run("deploy.sh", "--dry-run", rig.c2)
    assert result.returncode == 0, rig.log()
    state = rig.state()
    assert state["live"] == OLD_SHA
    assert state["images"][f"{IMAGE}:local"] == OLD_SHA
    assert state["current"] == ["rev1"]
    assert state["statuses"] == []
    assert _ups(rig) == []
    assert not any("pg_dump" in c for c in rig.calls())
    assert "migrations pending" in rig.log()
    assert rig.read_state("deployed_sha") == ""


@pytest.mark.parametrize("args", [[], ["develop"], ["abc123"], ["--dry-run"]])
def test_rejects_anything_but_a_full_sha(rig: Rig, args: list[str]) -> None:
    assert rig.run("deploy.sh", *args).returncode == 2


def test_live_lock_makes_a_second_deploy_wait(rig: Rig) -> None:
    rig.write_state("lock/pid", str(os.getpid()))
    assert rig.run("deploy.sh", rig.c2).returncode == 75
    assert rig.state()["live"] == OLD_SHA


def test_stale_lock_is_cleared(rig: Rig) -> None:
    rig.write_state("lock/pid", "999999")
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert not (rig.root / "state" / "lock").exists()


def test_manual_rollback_restores_previous_and_pauses(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    result = rig.run("deploy.sh", "--rollback")
    assert result.returncode == 0, rig.log()
    assert rig.state()["live"] == OLD_SHA
    assert rig.read_state("deployed_sha") == OLD_SHA
    assert (rig.root / "state" / "paused").exists()
    assert rig.read_state(f"failures/{rig.c2}") == "2"
    assert rig.run("deploy.sh", "--resume").returncode == 0
    assert not (rig.root / "state" / "paused").exists()


def test_rollback_without_a_previous_image_fails(rig: Rig) -> None:
    assert rig.run("deploy.sh", "--rollback").returncode == 1
```

**Step 2: Run the tests and check that they fail**

Run: the test command from the header.
Expected: every test FAILS because `deployment/nous-home/deploy.sh` does not exist (bash exit 127).

**Step 3: Commit**

```bash
git add tests/unit/scripts/test_nous_home_deployer.py
git commit -m "test(deploy): nous-home deploy.sh behaviour (GOO-1051)"
```

---

### Task 2: `lib.sh` and `deploy.sh`

**Files:**
- Create: `deployment/nous-home/lib.sh`
- Create: `deployment/nous-home/deploy.sh` (mode 755)

**Step 1: Write `lib.sh`**

```bash
#!/bin/bash
# shellcheck disable=SC2034  # settings are used by the scripts that source this
# Shared settings and helpers for the nous-home deployer. deploy.sh, poll.sh
# and install.sh source this file; never run it directly.
# Keep it compatible with macOS /bin/bash 3.2: no associative arrays, no
# mapfile, no ${var,,}.

NOUS_ROOT="${NOUS_ROOT:-$HOME/nous}"
NOUS_RELEASE_DIR="${NOUS_RELEASE_DIR:-$NOUS_ROOT/release}"
NOUS_STATE_DIR="${NOUS_STATE_DIR:-$NOUS_ROOT/state}"
NOUS_BACKUP_DIR="${NOUS_BACKUP_DIR:-$NOUS_ROOT/backups}"
NOUS_LOG_FILE="${NOUS_LOG_FILE:-$NOUS_ROOT/logs/deployer.log}"
NOUS_ENV_FILE="${NOUS_ENV_FILE:-$NOUS_ROOT/.env.nous-home}"
NOUS_REPO="${NOUS_REPO:-goodwiins/NOUS-Research-Assistant}"
NOUS_REMOTE_URL="${NOUS_REMOTE_URL:-https://github.com/${NOUS_REPO}.git}"
NOUS_BRANCH="${NOUS_BRANCH:-develop}"
NOUS_DOCKER_CONTEXT="${NOUS_DOCKER_CONTEXT:-colima-nous-home}"
NOUS_IMAGE="${NOUS_IMAGE:-nous-home/backend}"
NOUS_LOCAL_HEALTH_URL="${NOUS_LOCAL_HEALTH_URL:-http://127.0.0.1:8000/health}"
NOUS_PUBLIC_HEALTH_URL="${NOUS_PUBLIC_HEALTH_URL:-https://dev-api.goodwiinz.tech/health}"
NOUS_HEALTH_TIMEOUT="${NOUS_HEALTH_TIMEOUT:-180}"
NOUS_HEALTH_INTERVAL="${NOUS_HEALTH_INTERVAL:-5}"
NOUS_MAX_FAILURES="${NOUS_MAX_FAILURES:-2}"
NOUS_KEEP_IMAGES="${NOUS_KEEP_IMAGES:-3}"
NOUS_STATUS_CONTEXT="nous-home/deploy"
NOUS_COMPOSE_FILE="config/docker-compose/docker-compose.nous-home.yml"
# The compose file reads NOUS_ENV_FILE for its env_file entries.
export NOUS_ENV_FILE
# Scripts redirect command output into the log before their first log() call.
mkdir -p "$(dirname "$NOUS_LOG_FILE")"

log() {
  local line
  line="$(date -u +%Y-%m-%dT%H:%M:%SZ) [${NOUS_LOG_TAG:-deployer}] $*"
  printf '%s\n' "$line" >>"$NOUS_LOG_FILE"
  if [[ -t 2 ]]; then printf '%s\n' "$line" >&2; fi
}

is_sha() { [[ "$1" =~ ^[0-9a-f]{40}$ ]]; }

dk() { docker --context "$NOUS_DOCKER_CONTEXT" "$@"; }

compose() {
  dk compose -f "$NOUS_RELEASE_DIR/$NOUS_COMPOSE_FILE" \
    --project-directory "$NOUS_RELEASE_DIR" --env-file "$NOUS_ENV_FILE" "$@"
}

read_state() { cat "$NOUS_STATE_DIR/$1" 2>/dev/null || true; }

write_state() {  # name value
  mkdir -p "$(dirname "$NOUS_STATE_DIR/$1")"
  printf '%s\n' "$2" >"$NOUS_STATE_DIR/$1.tmp"
  mv "$NOUS_STATE_DIR/$1.tmp" "$NOUS_STATE_DIR/$1"
}

mark_failures() { write_state "failures/$1" "$2"; }

ensure_release_clone() {
  if [[ ! -d "$NOUS_RELEASE_DIR/.git" ]]; then
    log "cloning $NOUS_REMOTE_URL into $NOUS_RELEASE_DIR"
    git clone --quiet --no-checkout "$NOUS_REMOTE_URL" "$NOUS_RELEASE_DIR"
  fi
  git -C "$NOUS_RELEASE_DIR" fetch --quiet origin "$NOUS_BRANCH"
}

health_sha() {  # url -> the git_sha /health reports, or nothing
  curl -fsS -m 10 "$1" 2>/dev/null |
    python3 -I -c 'import json,sys; print(json.load(sys.stdin).get("git_sha",""))' 2>/dev/null ||
    true
}

post_status() {  # sha state description
  gh api --silent -X POST "repos/$NOUS_REPO/statuses/$1" \
    -f state="$2" -f context="$NOUS_STATUS_CONTEXT" -f description="${3:0:140}" \
    >/dev/null 2>&1 || log "could not post the $2 status for ${1:0:12}"
}
```

**Step 2: Write `deploy.sh`**

```bash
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

build_image() {
  local cid running
  PREVIOUS_SHA="$(read_state deployed_sha)"
  if [[ -z "$PREVIOUS_SHA" ]]; then PREVIOUS_SHA="$(health_sha "$NOUS_LOCAL_HEALTH_URL")"; fi
  cid="$(compose ps -q backend 2>/dev/null || true)"
  if [[ -n "$cid" ]]; then
    running="$(dk inspect --format '{{.Image}}' "$cid")"
    dk tag "$running" "$NOUS_IMAGE:previous"
  fi
  TAG_MOVED=1  # from here on, :local may point at the new build
  log "building $NOUS_IMAGE:${SHA:0:12}"
  GIT_SHA="$SHA" compose build backend >>"$NOUS_LOG_FILE" 2>&1 || fail "image build failed"
  dk tag "$NOUS_IMAGE:local" "$NOUS_IMAGE:$SHA"
}

alembic_revisions() {  # heads|current -> sorted revision ids, one per line
  local out
  out="$(compose run --rm --no-deps -T --entrypoint alembic backend "$1" 2>/dev/null)" || return 1
  printf '%s\n' "$out" | awk '$1 ~ /^[0-9A-Za-z_]+$/ {print $1}' | sort -u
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
```

Then: `chmod 755 deployment/nous-home/deploy.sh`.

**Step 3: Run the tests and check that they pass**

Run: the test command from the header.
Expected: all Task 1 tests PASS. If one fails, read `rig.log()` in the assertion message, fix the script and run again. Don't weaken the test.

**Step 4: Run shellcheck**

Run: `shellcheck -x -P SCRIPTDIR deployment/nous-home/lib.sh deployment/nous-home/deploy.sh`
Expected: no output, exit 0.

**Step 5: Commit**

```bash
git add deployment/nous-home/lib.sh deployment/nous-home/deploy.sh
git commit -m "feat(deploy): nous-home deploy.sh with backup, migration and rollback (GOO-1051)"
```

---

### Task 3: `poll.sh`

**Files:**
- Modify: `tests/unit/scripts/test_nous_home_deployer.py` (append)
- Create: `deployment/nous-home/poll.sh` (mode 755)

**Step 1: Append the failing tests**

```python
# --- poll.sh -------------------------------------------------------------


def test_poll_deploys_a_new_green_commit_once(rig: Rig) -> None:
    rig.update(green=rig.c2)
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c2, rig.log()
    before = len(rig.calls())
    assert rig.run("poll.sh").returncode == 0
    assert not any(c.startswith("docker") for c in rig.calls()[before:])


def test_poll_stops_retrying_after_two_failures(rig: Rig) -> None:
    rig.update(green=rig.c2, fail_build=True)
    for _ in range(3):
        assert rig.run("poll.sh").returncode == 0
    assert len([c for c in rig.calls() if " build " in c]) == 2
    assert rig.read_state(f"failures/{rig.c2}") == "2"


def test_poll_does_nothing_while_paused(rig: Rig) -> None:
    rig.update(green=rig.c2)
    rig.write_state("paused", "manual rollback")
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == OLD_SHA


def test_poll_never_deploys_an_older_commit(rig: Rig) -> None:
    rig.write_state("deployed_sha", rig.c2)
    rig.update(green=rig.c1)
    assert rig.run("poll.sh").returncode == 0
    assert not any(" build " in c for c in rig.calls())


def test_poll_survives_github_being_unreachable(rig: Rig) -> None:
    rig.update(gh_down=True)
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == OLD_SHA
```

**Step 2: Run them and check that they fail**

Run: the header command with `-k poll`.
Expected: the 5 poll tests FAIL with exit 127, because `poll.sh` is missing.

**Step 3: Write `poll.sh`**

```bash
#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Deploy the newest green develop commit to nous-home if it is new.
# The com.nous-home.deployer LaunchAgent runs this every 120 s. It stays
# quiet when there is nothing to do, and it always exits 0 so launchd keeps
# the schedule.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
NOUS_LOG_TAG=poll

main() {
  local candidate deployed failures rc
  if [[ -f "$NOUS_STATE_DIR/paused" ]]; then return 0; fi

  candidate="$(gh run list -R "$NOUS_REPO" --workflow "Test Pipeline" \
    --branch "$NOUS_BRANCH" --event push --status success --limit 1 \
    --json headSha --jq '.[0].headSha // ""' 2>/dev/null)" || {
    log "could not query GitHub for green $NOUS_BRANCH runs"
    return 0
  }
  is_sha "$candidate" || return 0

  deployed="$(read_state deployed_sha)"
  if [[ "$candidate" == "$deployed" ]]; then return 0; fi
  failures="$(read_state "failures/$candidate")"
  failures="${failures:-0}"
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
    75) log "another deploy is running; will try again next poll" ;;
    *)
      mark_failures "$candidate" "$((failures + 1))"
      log "deploy of ${candidate:0:12} failed ($((failures + 1))/$NOUS_MAX_FAILURES)"
      ;;
  esac
  return 0
}

main "$@"
```

Then: `chmod 755 deployment/nous-home/poll.sh`.

**Step 4: Run all tests and shellcheck**

Run: the header command, then `shellcheck -x -P SCRIPTDIR deployment/nous-home/*.sh`
Expected: all tests PASS, and shellcheck prints nothing.

**Step 5: Commit**

```bash
git add tests/unit/scripts/test_nous_home_deployer.py deployment/nous-home/poll.sh
git commit -m "feat(deploy): nous-home poller for green develop commits (GOO-1051)"
```

---

### Task 4: LaunchAgent and `install.sh`

**Files:**
- Modify: `tests/unit/scripts/test_nous_home_deployer.py` (append)
- Create: `deployment/nous-home/com.nous-home.deployer.plist`
- Create: `deployment/nous-home/install.sh` (mode 755)

**Step 1: Append the failing tests**

```python
# --- install.sh ----------------------------------------------------------


def test_install_no_load_copies_scripts_and_writes_the_agent(rig: Rig) -> None:
    result = rig.run("install.sh", "--no-load")
    assert result.returncode == 0, result.stderr
    dest = rig.root / "deployer"
    for name in ("lib.sh", "deploy.sh", "poll.sh"):
        assert (dest / name).read_text() == (DEPLOYER / name).read_text()
        assert os.access(dest / name, os.X_OK)
    agent = rig.tmp / "LaunchAgents" / "com.nous-home.deployer.plist"
    plist = plistlib.loads(agent.read_bytes())
    assert plist["Label"] == "com.nous-home.deployer"
    assert plist["ProgramArguments"] == ["/bin/bash", str(dest / "poll.sh")]
    assert plist["StartInterval"] == 120
    assert "/opt/homebrew/bin" in plist["EnvironmentVariables"]["PATH"]
    assert not any(c.startswith("launchctl") for c in rig.calls())


def test_install_loads_the_agent(rig: Rig) -> None:
    assert rig.run("install.sh").returncode == 0
    assert any(c.startswith("launchctl bootstrap gui/") for c in rig.calls())
```

**Step 2: Run them and check that they fail**

Run: the header command with `-k install`.
Expected: 2 FAILED (exit 127).

**Step 3: Write the plist template**

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<!-- Template: install.sh replaces __NOUS_ROOT__ and writes the result to
     ~/Library/LaunchAgents/com.nous-home.deployer.plist. -->
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.nous-home.deployer</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>__NOUS_ROOT__/deployer/poll.sh</string>
  </array>
  <key>StartInterval</key>
  <integer>120</integer>
  <key>RunAtLoad</key>
  <true/>
  <key>ProcessType</key>
  <string>Background</string>
  <key>LimitLoadToSessionType</key>
  <array>
    <string>Aqua</string>
    <string>Background</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>SSH_AUTH_SOCK</key>
    <string></string>
  </dict>
  <key>StandardOutPath</key>
  <string>__NOUS_ROOT__/logs/deployer.launchd.log</string>
  <key>StandardErrorPath</key>
  <string>__NOUS_ROOT__/logs/deployer.launchd.log</string>
</dict>
</plist>
```

**Step 4: Write `install.sh`**

```bash
#!/bin/bash
# shellcheck source-path=SCRIPTDIR
# Install the nous-home deployer into $NOUS_ROOT/deployer (default ~/nous) and
# load its LaunchAgent. Run it again after changing the scripts: the agent runs
# the installed copy, never this checkout.
#
#   install.sh            install and (re)load the LaunchAgent
#   install.sh --no-load  install only; run deploy.sh by hand first
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
NOUS_LOG_TAG=install

LABEL=com.nous-home.deployer
AGENT_DIR="${NOUS_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
DEST="$NOUS_ROOT/deployer"
LOAD=1
case "${1:-}" in
  "") ;;
  --no-load) LOAD=0 ;;
  *)
    printf 'usage: install.sh [--no-load]\n' >&2
    exit 2
    ;;
esac

mkdir -p "$DEST" "$NOUS_STATE_DIR" "$NOUS_BACKUP_DIR" "$AGENT_DIR" "$(dirname "$NOUS_LOG_FILE")"
chmod 700 "$NOUS_BACKUP_DIR"
for file in lib.sh deploy.sh poll.sh; do
  install -m 0755 "$SCRIPT_DIR/$file" "$DEST/$file"
done
sed "s|__NOUS_ROOT__|$NOUS_ROOT|g" "$SCRIPT_DIR/$LABEL.plist" >"$AGENT_DIR/$LABEL.plist"

if ((LOAD)); then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$AGENT_DIR/$LABEL.plist"
  log "installed $DEST and loaded $LABEL"
else
  log "installed $DEST; $LABEL written but not loaded"
fi
```

Then: `chmod 755 deployment/nous-home/install.sh`.

**Step 5: Run all tests and shellcheck, and lint the plist**

Run: the header command, then `shellcheck -x -P SCRIPTDIR deployment/nous-home/*.sh`, then `plutil -lint deployment/nous-home/com.nous-home.deployer.plist`
Expected: all tests PASS, shellcheck prints nothing, and plutil prints `OK`.

**Step 6: Commit**

```bash
git add tests/unit/scripts/test_nous_home_deployer.py deployment/nous-home/install.sh deployment/nous-home/com.nous-home.deployer.plist
git commit -m "feat(deploy): nous-home LaunchAgent and installer (GOO-1051)"
```

---

### Task 5: Docs and the CI shellcheck step

**Files:**
- Create: `deployment/nous-home/README.md`
- Modify: `deployment/README.md` (title, status note and "Where the live path is")
- Modify: `deployment/AGENTS.md` (first paragraph of "Scope and sources of truth")
- Modify: `.github/workflows/test-pipeline.yml` (Lightweight Checks: add a step after "Directory docs lint")
- Modify: `CLAUDE.md` (the **Deploy.** paragraph)

**Step 1: Write `deployment/nous-home/README.md`**

````markdown
# deployment/nous-home — auto-deploy to the Mac mini

This directory deploys NOUS to the nous-home Mac mini, which is the live
backend. It deploys every `develop` commit whose Test Pipeline push run
succeeded. The stack is the Compose project `nous-home`
([compose file](../../config/docker-compose/docker-compose.nous-home.yml)),
which runs in the Colima profile `nous-home` and is served at
`dev-api.goodwiinz.tech` through a Cloudflare tunnel. Design:
[2026-12-10 design](../../docs/plans/2026-12-10-nous-home-auto-deploy-design.md).

| File | What it does |
| --- | --- |
| `poll.sh` | Run every 120 s by the LaunchAgent. Finds the newest green `develop` commit and runs `deploy.sh` if that commit is newer than the deployed one. Skips a commit after two failures. |
| `deploy.sh` | Deploys one commit. It checks out the commit, scans the rendered compose file for AWS or DigitalOcean endpoints and builds `nous-home/backend:<sha>`. If migrations are pending, it runs `pg_dump` and then `alembic upgrade heads`. It restarts the backend and the two Celery services, checks `/health`, and rolls back on failure. |
| `lib.sh` | Settings and helpers that the other scripts source. |
| `install.sh` | Copies the scripts to `~/nous/deployer/` and loads the LaunchAgent. |
| `com.nous-home.deployer.plist` | The LaunchAgent template. |

The LaunchAgent runs the installed copy in `~/nous/deployer/`, not this
checkout. A change to these scripts takes effect only after `install.sh` is
run again.

## Commands

```bash
deployment/nous-home/install.sh --no-load                  # install without starting the agent
~/nous/deployer/deploy.sh --dry-run "$(git rev-parse origin/develop)"
~/nous/deployer/deploy.sh "$(git rev-parse origin/develop)" # deploy by hand
~/nous/deployer/deploy.sh --rollback                        # previous image; pauses auto-deploy
~/nous/deployer/deploy.sh --resume                          # let auto-deploy run again
deployment/nous-home/install.sh                             # install and start the agent
tail -f ~/nous/logs/deployer.log
```

Each deploy posts a `nous-home/deploy` commit status on GitHub. To stop the
agent, run `launchctl bootout "gui/$(id -u)/com.nous-home.deployer"`.

## State on the Mac mini

| Path | What it holds |
| --- | --- |
| `~/nous/.env.nous-home` | Runtime secrets (`chmod 600`, never in Git). |
| `~/nous/release/` | The deployer's own clone. |
| `~/nous/state/` | `deployed_sha`, `previous_sha`, `failures/<sha>`, `paused` and `lock/`. |
| `~/nous/backups/` | `pg_dump` files taken before each migration. |
| `~/nous/logs/deployer.log` | The deployer's log. |

Restore a pre-migration backup by hand:

```bash
docker --context colima-nous-home exec -i nous-home-postgres-1 sh -c 'pg_restore --clean --if-exists -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < ~/nous/backups/pre-<sha>-<time>.dump
```
````

**Step 2: Update `deployment/README.md`**

Replace everything from the first line down to (but not including) `## What is actually here` with:

```markdown
# deployment/

> **Status:** [`nous-home/`](nous-home/README.md) is the live deploy path.
> Since 2026-12-10, NOUS runs on the owner's Mac mini, and that directory
> auto-deploys green `develop` there. Everything else in this directory is
> legacy: no workflow or live system consumes it.

## Where the live path is

- [nous-home auto-deploy](nous-home/README.md)
- [nous-home compose file](../config/docker-compose/docker-compose.nous-home.yml)
- [CI workflows](../.github/workflows/README.md)
- [Agent guidance for this directory](AGENTS.md)

The AWS EKS deployment is retired: the account was suspended. The AWS
infrastructure still in the tree is tracked for removal in GOO-1048.
```

Also add this row to the "What is actually here" table:

```markdown
| `nous-home/` | Live auto-deploy to the nous-home Mac mini. See its README. |
```

**Step 3: Update `deployment/AGENTS.md`**

Replace the first two paragraphs under "## Scope and sources of truth" (from `This directory holds only the legacy` to the end of `fixtures. Qdrant is removed; any Qdrant reference left in this tree is dead.`) with:

```markdown
`nous-home/` is the live deploy path. It auto-deploys green `develop` to the
owner's Mac mini, which runs the Compose project `nous-home`; see
[`nous-home/README.md`](nous-home/README.md). The rest of this directory
(`deploy.sh` and this README's legacy notes) is retired. Treat it as
historical, not as proof of what is deployed. The AWS EKS path (Argo CD
`nous-dev-aws`, `values-aws.yaml`) is retired too, because the account was
suspended (GOO-1044, GOO-1048).

Changing `nous-home/` changes how the live backend is deployed. Run its tests
(`tests/unit/scripts/test_nous_home_deployer.py`) and
`shellcheck -x -P SCRIPTDIR deployment/nous-home/*.sh`. Never run
`deploy.sh` or `install.sh` against the Mac mini without the owner's approval.
```

**Step 4: Add the CI step**

In `.github/workflows/test-pipeline.yml`, Lightweight Checks job, add this step directly after the "Directory docs lint" step:

```yaml
      - name: Shellcheck nous-home deployer
        run: shellcheck -x -P SCRIPTDIR deployment/nous-home/*.sh
```

`shellcheck` is preinstalled on the `ubuntu-latest` runners.

**Step 5: Update `CLAUDE.md`**

In the **Deploy.** paragraph, replace `and the backend now runs on the owner's Mac. CI does not deploy it;` with `and the backend now runs on the owner's Mac mini as the Compose project `nous-home`. `deployment/nous-home/` auto-deploys every green `develop` commit there (GOO-1051); CI itself does not deploy, and`.

**Step 6: Verify**

```bash
make docs-lint
python3 scripts/docs/check_doc_snippets.py deployment/nous-home/README.md deployment/README.md
actionlint .github/workflows/test-pipeline.yml
git diff --check
```

Expected: the docs lint passes, the snippet check reports no syntax errors, actionlint prints nothing, and `git diff --check` prints nothing.

**Step 7: Commit**

```bash
git add deployment/nous-home/README.md deployment/README.md deployment/AGENTS.md .github/workflows/test-pipeline.yml CLAUDE.md
git commit -m "docs(deploy): nous-home is the live deploy path; shellcheck it in CI (GOO-1051)"
```

---

### Task 6: Full verification, push and draft PR

**Step 1: Run every check on this branch**

```bash
/bin/bash --version | head -1        # must be 3.2 on the Mac, so the tests ran under it
python3 -m pytest tests/unit/scripts/ --confcutdir=tests/unit/scripts -q -p no:cacheprovider --no-cov
shellcheck -x -P SCRIPTDIR deployment/nous-home/*.sh
plutil -lint deployment/nous-home/com.nous-home.deployer.plist
make docs-lint
actionlint
```

Expected: everything passes. Record the counts for the PR body.

**Step 2: Push and open a draft PR against `develop`**

* Title: `[GOO-1051] Auto-deploy green develop to the nous-home Mac mini`
* Body: `Fixes GOO-1051`, then a summary, the verification output, and the rollout steps from Task 7.
* State in the body that the PR deploys nothing by itself: the owner runs `install.sh` on the Mac.
* The body ends with the Claude Code attribution line.

---

### Task 7: Rollout on the Mac mini (owner approval for each step)

None of these steps run without the owner saying yes. Each one changes the live backend.

1. **Prerequisites:**
   * #2436 is merged into `develop`.
   * `neo4j` and `celery-worker` are healthy. Check with `docker --context colima-nous-home ps`.
   * `gh auth status` shows the `repo` scope, which posting commit statuses needs.
2. **Install without starting the agent:** run `deployment/nous-home/install.sh --no-load` from an up-to-date `develop` checkout.
3. **Dry run:** `~/nous/deployer/deploy.sh --dry-run <develop sha>`. The log should show the checkout, scan, build and pending-migration check. The live `git_sha` must not change.
4. **First real deploy, with the owner watching:** `~/nous/deployer/deploy.sh <develop sha>`.
   * Expect a `pg_dump` in `~/nous/backups/`, because 1 migration is pending.
   * `/health` should show the new `git_sha` locally and at `https://dev-api.goodwiinz.tech/health`.
   * The commit should get a ✓ `nous-home/deploy` status.
5. **Rollback drill:** `NOUS_DEPLOY_FAIL_HEALTH=1 ~/nous/deployer/deploy.sh <newer develop sha>`.
   * Use a `develop` commit newer than the one step 4 deployed, ideally one with no pending migration. Redeploying the commit that is already running proves nothing, because the rollback target would be that same commit.
   * The deploy must roll back, so that `/health` shows step 4's `git_sha`, and the commit status must read "rolled back to …".
   * Then deploy the newer commit for real.
   * If `develop` has no newer commit yet, wait for one before step 6, or run the drill later with the agent unloaded (`launchctl bootout gui/$(id -u)/com.nous-home.deployer`) so the poller cannot deploy the commit first. Reload the agent afterwards.
6. **Start the agent:** `deployment/nous-home/install.sh`.
   * Check that `launchctl print gui/$(id -u)/com.nous-home.deployer` shows the job.
   * Check that `~/nous/logs/deployer.launchd.log` has no errors after 2 minutes.
   * Specifically check that `gh` and `docker` work under launchd: the keychain token, and Docker credential helpers.
7. **End to end:** merge any small PR into `develop`. Within about 15 minutes of the green push run, it should be live, with a ✓ status.
