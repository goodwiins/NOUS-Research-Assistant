"""Behaviour tests for the nous-home deployer (deployment/nous-home/).

The scripts drive docker, gh, curl and launchctl. Stub versions of those four
commands come first on PATH. The stubs share one JSON state file that models
the image tags, the live backend and GitHub. git is real: each test gets a
throwaway origin repository with a develop branch.

``ps`` is stubbed too (GOO-1110). lib.sh's ``is_deploy_pid`` asks
``ps -ww -p <pid> -o command=`` for a lock holder's command line, and on macOS
``/bin/ps`` is setuid, which sandboxes refuse to run. The stub reads the
process's real arguments without it, so a lock held by a live deploy.sh
still reads as one and any other process does not.
"""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import runpy
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
DEPLOYER = ROOT / "deployment" / "nous-home"
BASH = "/bin/bash"
IMAGE = "nous-home/backend"
OLD_SHA = "a" * 40
# Both the fixture and deploy.sh use only the temporary repositories' config.
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

STUB_COMMON = r"""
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
"""

DOCKER_STUB = r'''
import subprocess

def resolve(images, ref):
    """An image reference -> the commit it was built from, or None.

    Like Docker's containerd image store, an image is gone once no name
    points at it, even while a container still runs it: its ID no longer
    resolves.
    """
    if ref.startswith("img-"):
        return ref[4:] if ref[4:] in images.values() else None
    return images.get(ref)

def release_head():
    release = os.path.join(os.environ["NOUS_ROOT"], "release")
    out = subprocess.run(["git", "-C", release, "rev-parse", "HEAD"],
                         capture_output=True, text=True)
    return out.stdout.strip()

def main(argv):
    record("docker", argv)
    if argv[:1] == ["--context"]:
        argv = argv[2:]
    state = load()
    if state.get("docker_down"):
        return 1
    if argv[:1] == ["info"]:
        # on_info: state files that another process writes at this moment.
        for name, value in state.get("on_info", {}).items():
            path = os.path.join(os.environ["NOUS_ROOT"], "state", name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(value + "\n")
        return 0
    images = state["images"]
    if argv[0] == "compose":
        rest = argv[1:]
        while rest and rest[0] in ("-f", "--project-directory", "--env-file"):
            rest = rest[2:]
        sub, args = rest[0], rest[1:]
        if sub == "config" and "--format" in args:
            print(json.dumps(state.get("config", {"services": {"backend": {"image": IMAGE + ":local"}}})))
            return 0
        if sub == "ps" and "--format" in args:
            if state.get("pause_during_ps"):
                open(os.path.join(os.environ["NOUS_ROOT"], "state", "paused"), "w").close()
            if state.get("fail_monitor_ps"):
                return 1
            for row in state.get("rows", [{"Service": "backend", "ID": "cid", "State": "running", "Health": "healthy"}]):
                print(json.dumps(row))
            return 0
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
                print("cid-" + args[-1])
        elif sub == "run":
            alembic = args[args.index("backend") + 1:]
            if alembic == ["heads"]:
                print("\n".join(r + " (head)" for r in state["heads"]))
            elif alembic == ["current"]:
                # alembic_noise models stray stdout lines from the
                # DB-connected command (logging, warnings, app imports).
                for line in state.get("alembic_noise", []):
                    print(line)
                print("\n".join(r + " (head)" for r in state["current"]))
            elif alembic[:1] == ["upgrade"]:
                if state.get("fail_migrate"):
                    return 1
                state["current"] = list(state["heads"])
            elif alembic[:1] == ["-m"]:
                # --entrypoint python backend -m <module>: the LangGraph setup.
                if state.get("fail_langgraph"):
                    return 1
        elif sub == "exec":
            if state.get("fail_dump"):
                return 1
            sys.stdout.write("PGDMP-fake-dump")
        elif sub == "up":
            if "--no-recreate" in args:
                state["overlay"] = json.load(sys.stdin)
            if state.get("fail_up"):
                return 1
            # up_heads: the release checkout each `up` ran with.
            state.setdefault("up_heads", []).append(release_head())
            new = images.get(IMAGE + ":local", "")
            state["live"] = "crashed" if state.get("crash_sha") == new else new
            state["running"] = True
            # A recreated container reads the env file's current settings.
            state["old_container_no_sha"] = False
        save(state)
        return 0
    if argv[:2] == ["volume", "inspect"]:
        return int(state.get("missing_volume", False))
    if argv == ["ps", "-aq"]:
        if state.get("fail_ps"):
            return 1
        if state.get("running"):
            print("cid-backend\ncid-celery-worker\ncid-celery-beat")
        return 0
    if argv[0] == "inspect":
        fmt = argv[argv.index("--format") + 1]
        if fmt == "{{.Image}}":
            # "crashed" marks the health, not an image: a crashed backend
            # still runs the image :local named when it started.
            live = state["live"]
            if live == "crashed":
                live = images.get(IMAGE + ":local", live)
            print("img-" + live)
        elif fmt.startswith("{{.State.Status}}"):
            # "status restarts health", health "none" without a healthcheck.
            # service_states: per-service overrides while the given commit
            # (service_states_sha) is live.
            service = argv[-1][len("cid-"):]
            health = "none" if service == "celery-beat" else "healthy"
            line = "running 0 " + ("unhealthy" if state["live"] == "crashed" else health)
            if state.get("service_states_sha") == state["live"]:
                line = state.get("service_states", {}).get(service, line)
            print(line)
        return 0
    if argv[0] == "tag":
        src, dst = argv[1], argv[2]
        if state.get("fail_sha_tag") and len(dst.rsplit(":", 1)[1]) == 40:
            return 1
        if state.get("fail_local_tag") and dst == IMAGE + ":local":
            return 1
        if state.get("fail_previous_tag") and dst == IMAGE + ":previous":
            return 1
        value = resolve(images, src)
        if value is None:
            return 1
        images[dst] = value
        save(state)
        return 0
    if argv[:2] == ["image", "inspect"]:
        value = resolve(images, argv[-1])
        if value is None:
            return 1
        if "--format" in argv:
            fmt = argv[argv.index("--format") + 1]
            if fmt == "{{.Id}}":
                print("img-" + value)
            elif fmt == "{{json .Config.Env}}":
                print(json.dumps(["GIT_SHA=" + value]))
            elif "Config.Env" in fmt:
                print("PATH=/usr/local/bin")
                print("GIT_SHA=" + state.get("image_git_sha", value))
        return 0
    if argv[:2] == ["image", "ls"]:
        tags = [k.split(":", 1)[1] for k in images if k.startswith(IMAGE + ":")]
        print("\n".join(reversed(tags)))
        return 0
    if argv[:2] == ["image", "rm"]:
        images.pop(argv[-1], None)
        save(state)
    if argv[:1] == ["builder"]:
        return 125  # an alias that depends on the plugin: call buildx itself
    if argv[:1] == ["buildx"]:
        # The flags of `docker buildx prune --help` that take a value, or none.
        if argv[1:2] != ["prune"]:
            return 125
        rest = argv[2:]
        while rest:
            flag = rest.pop(0)
            if flag in ("--max-used-space", "--min-free-space",
                        "--reserved-space", "--filter"):
                if not rest:
                    return 125
                rest.pop(0)
            elif flag not in ("-f", "--force", "-a", "--all", "--verbose"):
                sys.stderr.write("unknown flag: %s\n" % flag)
                return 125
        if state.get("fail_cache_prune"):
            return 1
        if state.get("hang_cache_prune"):
            # Hang with a child of its own; both ignore TERM (inherited).
            import signal, time
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            child = subprocess.Popen(["sleep", "120"])
            with open(os.environ["STUB_CALLS"] + ".hung", "w") as fh:
                fh.write("%d %d" % (os.getpid(), child.pid))
            time.sleep(120)
    return 0

sys.exit(main(sys.argv[1:]))
'''

# The deployer uses colima only to trim the VM's disk after a deploy.
# free_after_trim: the free space from then on.
COLIMA_STUB = r"""
import time
record("colima", sys.argv[1:])
state = load()
time.sleep(state.get("trim_seconds", 0))
if state.get("fail_trim"):
    sys.exit(1)
if "free_after_trim" in state:
    state["free_mb"] = state["free_after_trim"]
    save(state)
print("/var/lib/docker: 815 MiB (854630400 bytes) trimmed")
"""

# free_mb: the free space of every volume; "" makes df fail.
# full_above_sha_tags: more <sha> tags than this leave only 100 MB free.
DF_STUB = r"""
record("df", sys.argv[1:])
free = load().get("free_mb", 500000)
if free == "":
    sys.exit(1)
sha_tags = [k for k in load()["images"] if len(k.rsplit(":", 1)[1]) == 40]
if len(sha_tags) > load().get("full_above_sha_tags", 1000):
    free = 100
print("Filesystem 1024-blocks Used Available Capacity Mounted on")
print("/dev/disk 999999999 1 %d 1%% /" % (free * 1024))
"""

CURL_STUB = r"""
argv = sys.argv[1:]
record("curl", argv)
state = load()
url = argv[-1]
if state["live"] == "crashed" or (state.get("public_down") and "127.0.0.1" not in url):
    sys.exit(22)
if state.get("old_container_no_sha"):
    print(json.dumps({"status": "healthy"}))
    sys.exit(0)
print(json.dumps({"status": "healthy", "git_sha": state["live"]}))
"""

GH_STUB = r"""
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
"""

# Answers only lib.sh's question, `ps -ww -p <pid> -o command=`, like ps:
# the live pid's command line (its argv joined by spaces) and exit 0; for a
# dead pid nothing and exit 1. A zombie has no arguments left to read and
# prints "<defunct>", which no deploy pattern matches. Reads /proc on Linux
# and the KERN_PROCARGS2 sysctl on macOS: neither needs a setuid binary.
PS_STUB = r"""
import ctypes, ctypes.util, os, sys

argv = sys.argv[1:]
if argv[:2] != ["-ww", "-p"] or argv[3:] != ["-o", "command="]:
    sys.stderr.write("ps stub: unexpected arguments: %r\n" % (argv,))
    sys.exit(2)
# In its own file: whether a deploy held the lock when each question came.
lock_pid = os.path.join(os.environ["NOUS_ROOT"], "state", "lock", "pid")
with open(os.environ["STUB_CALLS"] + ".ps", "a") as fh:
    fh.write(argv[2] + (" locked" if os.path.exists(lock_pid) else " unlocked") + "\n")
try:
    pid = int(argv[2])
    os.kill(pid, 0)
except PermissionError:
    pass  # alive, another user's
except (ValueError, ProcessLookupError):
    sys.exit(1)


def linux_args(pid):
    with open("/proc/%d/cmdline" % pid, "rb") as fh:
        raw = fh.read()
    return [a.decode(errors="replace") for a in raw.split(b"\0") if a]


def darwin_args(pid):
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(1 << 18)
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return []
    raw = buf.raw[: size.value]
    argc = int.from_bytes(raw[:4], sys.byteorder)
    rest = raw[4:]
    rest = rest[rest.index(b"\0"):].lstrip(b"\0")  # skip the exec path
    return [a.decode(errors="replace") for a in rest.split(b"\0")[:argc]]


try:
    args = linux_args(pid) if sys.platform.startswith("linux") else darwin_args(pid)
except OSError:
    args = []
print(" ".join(args) if args else "<defunct>")
"""

LAUNCHCTL_STUB = r"""
# print_after_bootout: how many `print` calls still find the job after a
# bootout. bootstrap_failures: how many bootstraps fail before one works.
argv = sys.argv[1:]
record("launchctl", argv)
state = load()
# record_marker: note each bootout/bootstrap that ran with install.sh's
# state/installing marker in place.
marker = os.path.join(os.environ["NOUS_ROOT"], "state", "installing")
if state.get("record_marker") and argv[:1] in (["bootout"], ["bootstrap"]):
    if os.path.exists(marker):
        state.setdefault("marker_seen", []).append(argv[0])
if argv[:1] == ["bootout"]:
    state["print_left"] = state.get("print_after_bootout", 0)
elif argv[:1] == ["print"]:
    if state.get("print_left", 0) <= 0:
        sys.exit(113)
    state["print_left"] -= 1
elif argv[:1] == ["bootstrap"] and state.get("bootstrap_failures", 0) > 0:
    state["bootstrap_failures"] -= 1
    save(state)
    sys.stderr.write("Bootstrap failed: 5: Input/output error\n")
    sys.exit(5)
save(state)
"""


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        env={**os.environ, **GIT_ENV},
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture(scope="module")
def origin_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str, str, str]:
    # Building these three commits for every case exhausts the builder's time
    # budget. Each rig copies the entire repository so refs and files stay private.
    origin = tmp_path_factory.mktemp("origin-template")
    _git(origin, "init", "-q", "-b", "develop")
    compose = origin / "config/docker-compose/docker-compose.nous-home.yml"
    compose.parent.mkdir(parents=True)
    compose.write_text("name: nous-home\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "c1")
    c1 = _git(origin, "rev-parse", "HEAD")
    (origin / "README.md").write_text("two\n")
    compose.write_text("name: nous-home\n# c2\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "c2")
    c2 = _git(origin, "rev-parse", "HEAD")
    compose.write_text("name: nous-home\n# c3\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "c3")
    c3 = _git(origin, "rev-parse", "HEAD")
    return origin, c1, c2, c3


class Rig:
    """A fake Mac mini: stub tools, an origin repo, and a NOUS_ROOT."""

    def __init__(self, tmp: Path, origin_template: tuple[Path, str, str, str]) -> None:
        self.tmp = tmp
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        stubs = {
            "osascript": 'record("notify", [sys.argv[-1]])',
            "docker": DOCKER_STUB,
            "colima": COLIMA_STUB,
            "df": DF_STUB,
            "gh": GH_STUB,
            "curl": CURL_STUB,
            "launchctl": LAUNCHCTL_STUB,
            "ps": PS_STUB,
        }
        for name, body in stubs.items():
            path = bin_dir / name
            path.write_text("#!/usr/bin/env python3\n" + STUB_COMMON + body)
            path.chmod(0o755)
        self.calls_file = tmp / "calls.log"
        self.calls_file.touch()
        self.state_file = tmp / "stub-state.json"

        template, self.c1, self.c2, self.c3 = origin_template
        self.origin = shutil.copytree(template, tmp / "origin")

        self.root = tmp / "nous"
        self.root.mkdir()
        (self.root / ".env.nous-home").write_text(
            "POSTGRES_PASSWORD=test\nHEALTH_EXPOSE_BUILD_SHA=true\n"
        )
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
            **GIT_ENV,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp / "home"),
            "NOUS_ROOT": str(self.root),
            "NOUS_REMOTE_URL": str(self.origin),
            "NOUS_HEALTH_TIMEOUT": "1",
            "NOUS_HEALTH_INTERVAL": "0.1",
            "NOUS_LAUNCH_AGENTS_DIR": str(tmp / "LaunchAgents"),
            "NOUS_LAUNCHD_WAIT": "1",
            "NOUS_LAUNCHD_BACKUP_WAIT": "1",
            "NOUS_LAUNCHD_INTERVAL": "0.05",
            "NOUS_BOOTSTRAP_RETRY_DELAY": "0",
            "STUB_STATE": str(self.state_file),
            "STUB_CALLS": str(self.calls_file),
        }

        self.procs: list[subprocess.Popen[bytes]] = []

    def fake_deploy(self, seconds: float = 60) -> int:
        """Start a process that looks like a running deploy.sh; return its pid.

        It runs as `/bin/bash <tmp>/fake/deploy.sh`, the way poll.sh and the
        rig run the real one, and ends after `seconds`. The fixture kills it
        at teardown.
        """
        return self.fake_script("deploy.sh", seconds)

    def fake_script(self, name: str, seconds: float = 60) -> int:
        """Like fake_deploy, for the script called `name`."""
        script = self.tmp / "fake" / name
        script.parent.mkdir(exist_ok=True)
        script.write_text(f"#!/bin/bash\nsleep {seconds} &\nwait\n")
        # Its own session, so teardown can kill bash and sleep together.
        proc = subprocess.Popen([BASH, str(script)], start_new_session=True)
        self.procs.append(proc)
        return proc.pid

    def side_commit(self, branch: str = "side") -> str:
        """A commit on c1 that is not on develop, on its own origin branch."""
        tree = _git(self.origin, "rev-parse", f"{self.c1}^{{tree}}")
        sha = _git(self.origin, "commit-tree", tree, "-p", self.c1, "-m", branch)
        _git(self.origin, "update-ref", f"refs/heads/{branch}", sha)
        return sha

    def _save(self, state: dict) -> None:
        self.state_file.write_text(json.dumps(state))

    def state(self) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.state_file.read_text())
        return data

    def update(self, **changes: object) -> None:
        state = self.state()
        state.update(changes)
        self._save(state)

    def run(
        self, script: str, *args: str, **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, str(DEPLOYER / script), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=120,
        )

    def calls(self) -> list[str]:
        return self.calls_file.read_text().splitlines()

    def ps_calls(self) -> list[str]:
        """Each `ps` question: "<pid> locked" or "<pid> unlocked"."""
        path = Path(f"{self.calls_file}.ps")
        return path.read_text().splitlines() if path.exists() else []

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
def rig(tmp_path: Path, origin_template: tuple[Path, str, str, str]) -> Iterator[Rig]:
    rig = Rig(tmp_path, origin_template)
    yield rig
    for proc in rig.procs:
        # Kill the fake deploy's process group: bash and its sleep child.
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # already gone (macOS says EPERM for a zombie group)
        proc.wait(timeout=10)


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
    assert ups[0].endswith(
        "up -d --no-build --no-deps backend celery-worker celery-beat"
    )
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
    rig.update(
        rendered="services:\n  DATABASE_URL: postgresql://u@db.x.rds.AmazonAWS.com/nous"
    )
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    assert "names an AWS or DigitalOcean endpoint" in rig.log()
    assert "DATABASE_URL" not in rig.log()
    assert not any(" build " in c for c in rig.calls())
    assert rig.state()["live"] == OLD_SHA


def test_forced_health_failure_rolls_back(rig: Rig) -> None:
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_FAIL_HEALTH="1")
    metrics = rig.read_state("nous_home.prom")
    assert 'nous_home_deploys_total{result="failure"} 1' in metrics
    assert 'nous_home_auto_rollbacks_total{result="restored"} 1' in metrics
    assert (
        f"notify Deploy {rig.c2[:12]} failure, previous release restored" in rig.calls()
    )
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


@pytest.mark.parametrize(
    ("service", "state"),
    [
        ("celery-worker", "running 0 unhealthy"),
        ("celery-worker", "restarting 3 starting"),
        ("celery-beat", "running 2 none"),
        ("celery-beat", "exited 0 none"),
    ],
)
def test_broken_celery_service_rolls_back(rig: Rig, service: str, state: str) -> None:
    # The backend reports the new commit healthy, but a Celery service does not.
    rig.update(service_states_sha=rig.c2, service_states={service: state})
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    final = rig.state()
    assert final["live"] == OLD_SHA
    assert final["images"][f"{IMAGE}:local"] == OLD_SHA
    assert "rolled back to " + OLD_SHA[:12] in final["statuses"][-1]["description"]
    assert rig.read_state("deployed_sha") == ""


def test_every_app_service_is_checked(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    checked = {
        c.split()[-1] for c in rig.calls() if c.startswith("docker") and " ps -q " in c
    }
    assert {"backend", "celery-worker", "celery-beat"} <= checked


def test_running_image_survives_the_build(rig: Rig) -> None:
    # The build moves :local off the running image. Docker's containerd store
    # would delete it then, unless the deploy named it first.
    rig.update(crash_sha=rig.c2)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    state = rig.state()
    assert state["live"] == OLD_SHA
    assert state["images"][f"{IMAGE}:local"] == OLD_SHA
    assert state["images"][f"{IMAGE}:rollback"] == OLD_SHA
    assert "rolled back to " + OLD_SHA[:12] in state["statuses"][-1]["description"]


def test_dry_run_keeps_the_running_image(rig: Rig) -> None:
    result = rig.run("deploy.sh", "--dry-run", rig.c2)
    assert result.returncode == 0, rig.log()
    images = rig.state()["images"]
    assert images[f"{IMAGE}:local"] == OLD_SHA
    assert images[f"{IMAGE}:rollback"] == OLD_SHA
    assert f"{IMAGE}:pre-build" not in images


def test_dry_run_keeps_a_running_image_that_local_no_longer_names(rig: Rig) -> None:
    # An earlier build moved :local; only the running containers use OLD_SHA.
    rig.update(images={f"{IMAGE}:local": "f" * 40, f"{IMAGE}:keep": OLD_SHA})
    assert rig.run("deploy.sh", "--dry-run", rig.c2).returncode == 0, rig.log()
    images = rig.state()["images"]
    assert images[f"{IMAGE}:rollback"] == OLD_SHA
    assert images[f"{IMAGE}:local"] == "f" * 40
    assert f"{IMAGE}:pre-build" not in images


def test_gone_running_image_stops_the_deploy_before_the_build(rig: Rig) -> None:
    # The running containers' image has no name left: Docker deleted it.
    rig.update(images={f"{IMAGE}:local": "f" * 40})
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    state = rig.state()
    assert state["live"] == OLD_SHA
    assert not any(" build " in c for c in rig.calls())
    assert _ups(rig) == []
    assert "running image is gone" in state["statuses"][-1]["description"]
    assert "NOUS_ALLOW_NO_ROLLBACK=1" in rig.log()


def test_gone_running_image_deploys_when_allowed(rig: Rig) -> None:
    rig.update(images={f"{IMAGE}:local": "f" * 40})
    result = rig.run("deploy.sh", rig.c2, NOUS_ALLOW_NO_ROLLBACK="1")
    assert result.returncode == 0, rig.log()
    assert rig.state()["live"] == rig.c2
    assert rig.read_state("deployed_sha") == rig.c2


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
    assert not rig.read_state("nous_home.prom")
    assert not any(c.startswith("notify ") for c in rig.calls())
    assert "migrations pending" in rig.log()
    assert rig.read_state("deployed_sha") == ""


@pytest.mark.parametrize("args", [[], ["develop"], ["abc123"], ["--dry-run"]])
def test_rejects_anything_but_a_full_sha(rig: Rig, args: list[str]) -> None:
    assert rig.run("deploy.sh", *args).returncode == 2


def test_live_lock_makes_a_second_deploy_wait(rig: Rig) -> None:
    pid = str(rig.fake_deploy())
    rig.write_state("lock/pid", pid)
    assert rig.run("deploy.sh", rig.c2).returncode == 75
    assert rig.state()["live"] == OLD_SHA
    assert rig.read_state("lock/pid") == pid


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


def test_health_without_git_sha_only_warns(rig: Rig) -> None:
    # The running container predates HEALTH_EXPOSE_BUILD_SHA; the env file
    # has it, so the new build can be verified.
    rig.update(old_container_no_sha=True)
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert rig.state()["live"] == rig.c2
    assert "no git_sha" in rig.log()
    # The rollback target came from the running image's GIT_SHA.
    assert rig.read_state("previous_sha") == OLD_SHA


@pytest.mark.parametrize("line", ["", "HEALTH_EXPOSE_BUILD_SHA=false\n"])
def test_env_file_without_the_health_flag_fails_before_switching(
    rig: Rig, line: str
) -> None:
    (rig.root / ".env.nous-home").write_text("POSTGRES_PASSWORD=test\n" + line)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    state = rig.state()
    assert state["images"][f"{IMAGE}:local"] == OLD_SHA
    assert _ups(rig) == []
    assert state["statuses"][-1]["state"] == "failure"
    assert "HEALTH_EXPOSE_BUILD_SHA" in state["statuses"][-1]["description"]


def test_rollback_target_comes_from_image_env(rig: Rig) -> None:
    rig.update(old_container_no_sha=True)
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_FAIL_HEALTH="1")
    assert result.returncode == 1
    assert rig.state()["live"] == OLD_SHA
    desc = rig.state()["statuses"][-1]["description"]
    assert "rolled back to " + OLD_SHA[:12] in desc


def test_unknown_previous_sha_rollback_checks_container_health(rig: Rig) -> None:
    # /health and the image both lack the sha. A stale deployed_sha must not
    # be trusted: /health could never confirm it.
    rig.write_state("deployed_sha", "c" * 40)
    rig.update(old_container_no_sha=True, image_git_sha="unknown")
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_FAIL_HEALTH="1")
    assert result.returncode == 1
    assert rig.state()["live"] == OLD_SHA
    desc = rig.state()["statuses"][-1]["description"]
    assert "rolled back" in desc and "NOT VERIFIED" not in desc
    assert "container health only" in rig.log()
    assert 'nous_home_auto_rollbacks_total{result="health_only"} 1' in rig.read_state(
        "nous_home.prom"
    )
    assert "rollback healthy, commit unknown" in rig.log()


def test_unknown_previous_sha_is_not_recorded(rig: Rig) -> None:
    rig.write_state("previous_sha", "d" * 40)
    rig.update(old_container_no_sha=True, image_git_sha="unknown")
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert rig.read_state("previous_sha") == ""
    result = rig.run("deploy.sh", "--rollback")
    assert result.returncode == 0, rig.log()
    assert rig.state()["live"] == OLD_SHA


def test_unreachable_health_does_not_block_a_fix(rig: Rig) -> None:
    # A crashed backend answers nothing; that is not the missing-flag case,
    # and a deploy is how a fix for the crash arrives.
    rig.update(live="crashed")
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert rig.state()["live"] == rig.c2


def test_stray_alembic_output_is_not_a_revision(rig: Rig) -> None:
    rig.update(
        alembic_noise=[
            "INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.",
            "WARNING x",
            "loading settings",
        ]
    )
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    calls = rig.calls()
    assert not any("pg_dump" in c or "upgrade heads" in c for c in calls)
    assert "database already at head" in rig.log()


def test_prune_keeps_the_newest_sha_tags(rig: Rig) -> None:
    older = [str(n) * 40 for n in range(1, 5)]  # inserted oldest first
    images = rig.state()["images"]
    images.update({f"{IMAGE}:{sha}": sha for sha in older})
    rig.update(images=images)
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    tags = {k.split(":", 1)[1] for k in rig.state()["images"]}
    sha_tags = {t for t in tags if len(t) == 40}
    assert sha_tags == {rig.c2, older[3]}
    assert {"local", "previous"} <= tags


def test_stopped_backend_uses_local_as_previous(rig: Rig) -> None:
    rig.update(running=False)
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert rig.state()["images"][f"{IMAGE}:previous"] == OLD_SHA


STALE = "b" * 40


@pytest.mark.parametrize(
    "changes",
    [
        {"fail_build": True},
        {"current": ["rev1"], "fail_migrate": True},
        {"running": False, "current": ["rev1"], "fail_migrate": True},
    ],
)
def test_pre_switch_failure_leaves_previous_and_local(rig: Rig, changes: dict) -> None:
    images = rig.state()["images"]
    images[f"{IMAGE}:previous"] = STALE
    rig.update(images=images, **changes)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    images = rig.state()["images"]
    assert images[f"{IMAGE}:previous"] == STALE
    assert images[f"{IMAGE}:local"] == OLD_SHA


def test_dry_run_leaves_previous(rig: Rig) -> None:
    images = rig.state()["images"]
    images[f"{IMAGE}:previous"] = STALE
    rig.update(images=images)
    assert rig.run("deploy.sh", "--dry-run", rig.c2).returncode == 0, rig.log()
    images = rig.state()["images"]
    assert images[f"{IMAGE}:previous"] == STALE
    assert images[f"{IMAGE}:local"] == OLD_SHA


def test_rollback_after_a_dry_run_restores_the_right_sha(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c1).returncode == 0, rig.log()
    assert rig.run("deploy.sh", "--dry-run", rig.c2).returncode == 0, rig.log()
    result = rig.run("deploy.sh", "--rollback")
    assert result.returncode == 0, rig.log()
    assert rig.state()["live"] == OLD_SHA
    assert rig.read_state("deployed_sha") == OLD_SHA


def test_auto_rollback_uses_the_previous_commits_compose_file(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c1).returncode == 0, rig.log()
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_FAIL_HEALTH="1")
    assert result.returncode == 1
    state = rig.state()
    assert state["live"] == rig.c1
    assert state["up_heads"] == [rig.c1, rig.c2, rig.c1]


def test_manual_rollback_uses_the_previous_commits_compose_file(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c1).returncode == 0, rig.log()
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert rig.run("deploy.sh", "--rollback").returncode == 0, rig.log()
    state = rig.state()
    assert state["live"] == rig.c1
    assert state["up_heads"][-1] == rig.c1


def test_unexpected_error_restores_local_and_reports(rig: Rig) -> None:
    rig.update(fail_sha_tag=True)
    assert rig.run("deploy.sh", rig.c2).returncode != 0
    state = rig.state()
    assert state["images"][f"{IMAGE}:local"] == OLD_SHA
    assert state["statuses"][-1]["state"] == "failure"
    assert "unexpected error" in state["statuses"][-1]["description"]
    assert not (rig.root / "state" / "lock").exists()


def _backup_name(rig: Rig) -> str:
    (backup,) = (rig.root / "backups").glob("*.dump")
    return backup.name


def test_failed_migration_status_names_the_dump(rig: Rig) -> None:
    rig.update(current=["rev1"], fail_migrate=True)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    assert _backup_name(rig) in rig.state()["statuses"][-1]["description"]
    assert str(rig.root / "backups") in rig.log()


def test_rollback_after_migration_status_names_the_dump(rig: Rig) -> None:
    rig.update(current=["rev1"])
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_FAIL_HEALTH="1")
    assert result.returncode == 1
    assert _backup_name(rig) in rig.state()["statuses"][-1]["description"]


def test_rollback_after_an_auto_rollback_restores_the_older_sha(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c1).returncode == 0, rig.log()
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    result = rig.run("deploy.sh", rig.c3, NOUS_DEPLOY_FAIL_HEALTH="1")
    assert result.returncode == 1
    assert rig.state()["live"] == rig.c2
    assert rig.run("deploy.sh", "--rollback").returncode == 0, rig.log()
    state = rig.state()
    assert state["live"] == rig.c1
    assert state["up_heads"][-1] == rig.c1
    assert rig.read_state("deployed_sha") == rig.c1


def test_failed_local_restore_is_logged(rig: Rig) -> None:
    rig.update(fail_build=True, fail_local_tag=True)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    assert f"could not restore {IMAGE}:local" in rig.log()


ENV_BASE = "POSTGRES_PASSWORD=test\n"


@pytest.mark.parametrize(
    "lines",
    [
        "HEALTH_EXPOSE_BUILD_SHA=true\nHEALTH_EXPOSE_BUILD_SHA=false\n",
        "HEALTH_EXPOSE_BUILD_SHA=yes\nHEALTH_EXPOSE_BUILD_SHA=\n",
    ],
)
def test_env_flag_last_assignment_wins_when_off(rig: Rig, lines: str) -> None:
    (rig.root / ".env.nous-home").write_text(ENV_BASE + lines)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    assert "HEALTH_EXPOSE_BUILD_SHA" in rig.state()["statuses"][-1]["description"]


@pytest.mark.parametrize(
    "lines",
    [
        "HEALTH_EXPOSE_BUILD_SHA=false\nexport HEALTH_EXPOSE_BUILD_SHA=TRUE\n",
        "HEALTH_EXPOSE_BUILD_SHA=true\r\n",
        'HEALTH_EXPOSE_BUILD_SHA="Yes"  # on for deploys\n',
        "HEALTH_EXPOSE_BUILD_SHA='1'\n",
        # Compose's env-file syntax: whitespace before the name and around "=".
        "  HEALTH_EXPOSE_BUILD_SHA=true\n",
        "HEALTH_EXPOSE_BUILD_SHA = true\n",
        "\texport HEALTH_EXPOSE_BUILD_SHA =  'true'  # spaced\n",
        "HEALTH_EXPOSE_BUILD_SHA=false\n  HEALTH_EXPOSE_BUILD_SHA =true\n",
    ],
)
def test_env_flag_accepted_forms(rig: Rig, lines: str) -> None:
    (rig.root / ".env.nous-home").write_text(ENV_BASE + lines)
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()


@pytest.mark.parametrize(
    "lines",
    [
        "# HEALTH_EXPOSE_BUILD_SHA=true\n",
        "HEALTH_EXPOSE_BUILD_SHA_OLD=true\n",
        "XHEALTH_EXPOSE_BUILD_SHA=true\n",
        "HEALTH_EXPOSE_BUILD_SHA = true\n HEALTH_EXPOSE_BUILD_SHA = no\n",
    ],
)
def test_env_flag_other_names_and_comments_do_not_count(rig: Rig, lines: str) -> None:
    (rig.root / ".env.nous-home").write_text(ENV_BASE + lines)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    assert "HEALTH_EXPOSE_BUILD_SHA" in rig.state()["statuses"][-1]["description"]


@pytest.mark.parametrize("flag", ["true", "false"])
def test_env_file_secrets_never_leak(rig: Rig, flag: str) -> None:
    secret = "s3cr3t-Value-4242"
    (rig.root / ".env.nous-home").write_text(
        f"S3_SECRET_KEY={secret}\nHEALTH_EXPOSE_BUILD_SHA={flag}\n"
    )
    result = rig.run("deploy.sh", rig.c2)
    assert result.returncode == (0 if flag == "true" else 1)
    seen = (
        result.stdout + result.stderr + rig.log() + json.dumps(rig.state()["statuses"])
    )
    assert secret not in seen


# --- application database role (GOO-454) ---------------------------------

BASE_COMPOSE = ROOT / "config" / "docker-compose" / "docker-compose.nous-home.yml"
APP_ROLE_COMPOSE = (
    ROOT / "config" / "docker-compose" / "docker-compose.nous-home.app-role.yml"
)
APP_ROLE_NAME = APP_ROLE_COMPOSE.name
APP_SERVICES = ["backend", "celery-worker", "celery-beat"]
APP_DB_SECRET = "app-Pw-7731"
APP_ROLE_ENV = (
    "POSTGRES_PASSWORD=test\nHEALTH_EXPOSE_BUILD_SHA=true\n"
    f"APP_DATABASE_URL=postgresql://nous_app:{APP_DB_SECRET}@postgres:5432/nous\n"
    "APP_DB_ROLE=nous_app\n"
)
LANGGRAPH_SETUP = "-m src.services.agent.langgraph_schema"


def _commit_app_role_overlay(rig: Rig) -> str:
    """A develop commit that carries the real overlay; returns its SHA."""
    overlay = rig.origin / "config/docker-compose" / APP_ROLE_NAME
    overlay.write_text(APP_ROLE_COMPOSE.read_text())
    _git(rig.origin, "add", ".")
    _git(rig.origin, "commit", "-q", "-m", "app-role overlay")
    return _git(rig.origin, "rev-parse", "HEAD")


def _compose_calls(rig: Rig, sub: str) -> list[str]:
    return [
        c
        for c in rig.calls()
        if c.startswith("docker") and " compose " in c and f" {sub} " in f"{c} "
    ]


def test_app_role_overlay_is_not_used_without_app_database_url(rig: Rig) -> None:
    # The overlay is on develop, but the env file has not opted in: every
    # command is the one the deployer ran before the overlay existed.
    sha = _commit_app_role_overlay(rig)
    rig.update(current=["rev1"])
    result = rig.run("deploy.sh", sha)
    assert result.returncode == 0, rig.log()
    assert not any(APP_ROLE_NAME in c for c in rig.calls())
    assert not any(LANGGRAPH_SETUP in c for c in rig.calls())
    assert _ups(rig)[0].endswith(
        "up -d --no-build --no-deps backend celery-worker celery-beat"
    )
    assert "APP_DATABASE_URL" not in rig.log()


def test_app_role_switches_only_the_app_services(rig: Rig) -> None:
    sha = _commit_app_role_overlay(rig)
    (rig.root / ".env.nous-home").write_text(APP_ROLE_ENV)
    rig.update(current=["rev1"])
    result = rig.run("deploy.sh", sha)
    assert result.returncode == 0, rig.log()
    assert rig.state()["live"] == sha
    # Scan and start: base file plus overlay.
    for sub in ("config", "up"):
        calls = _compose_calls(rig, sub)
        assert calls and all(APP_ROLE_NAME in c for c in calls), sub
    # Migrations and the LangGraph setup: base file only, so the owner login.
    runs = _compose_calls(rig, "run")
    assert runs and not any(APP_ROLE_NAME in c for c in runs)
    calls = rig.calls()
    upgrade = next(i for i, c in enumerate(calls) if "upgrade heads" in c)
    setup = next(i for i, c in enumerate(calls) if LANGGRAPH_SETUP in c)
    up = next(i for i, c in enumerate(calls) if " up -d " in c)
    assert upgrade < setup < up
    # The database backup stays on the postgres container's owner login.
    assert not any(APP_ROLE_NAME in c for c in _compose_calls(rig, "exec"))
    seen = (
        result.stdout + result.stderr + rig.log() + json.dumps(rig.state()["statuses"])
    )
    assert APP_DB_SECRET not in seen


def test_app_role_runs_langgraph_setup_without_pending_migrations(rig: Rig) -> None:
    sha = _commit_app_role_overlay(rig)
    (rig.root / ".env.nous-home").write_text(APP_ROLE_ENV)
    assert rig.run("deploy.sh", sha).returncode == 0, rig.log()
    assert not any("upgrade heads" in c for c in rig.calls())
    assert len([c for c in rig.calls() if LANGGRAPH_SETUP in c]) == 1


def test_app_role_needs_app_db_role(rig: Rig) -> None:
    sha = _commit_app_role_overlay(rig)
    (rig.root / ".env.nous-home").write_text(
        APP_ROLE_ENV.replace("APP_DB_ROLE=nous_app\n", "APP_DB_ROLE=\n")
    )
    assert rig.run("deploy.sh", sha).returncode == 1
    assert not any(" build " in c for c in rig.calls())
    assert _ups(rig) == []
    assert "APP_DB_ROLE" in rig.state()["statuses"][-1]["description"]


@pytest.mark.parametrize(
    "url",
    [
        # Another login than the role the migrations grant: the owner, a typo.
        f"postgresql://postgres:{APP_DB_SECRET}@postgres:5432/nous",
        f"postgresql://nous_ap:{APP_DB_SECRET}@postgres:5432/nous",
        f"postgresql://nous_app_2:{APP_DB_SECRET}@postgres:5432/nous",
        # No user at all: libpq would pick one.
        "postgresql://postgres:5432/nous",
        f"nous_app:{APP_DB_SECRET}@postgres:5432/nous",
    ],
)
def test_app_role_url_must_log_in_as_app_db_role(rig: Rig, url: str) -> None:
    sha = _commit_app_role_overlay(rig)
    (rig.root / ".env.nous-home").write_text(
        "POSTGRES_PASSWORD=test\nHEALTH_EXPOSE_BUILD_SHA=true\n"
        f"APP_DATABASE_URL={url}\nAPP_DB_ROLE=nous_app\n"
    )
    result = rig.run("deploy.sh", sha)
    assert result.returncode == 1
    assert not any(" build " in c for c in rig.calls())
    assert _ups(rig) == []
    description = rig.state()["statuses"][-1]["description"]
    assert "user in APP_DATABASE_URL must be APP_DB_ROLE" in description
    seen = result.stdout + result.stderr + rig.log() + json.dumps(rig.state())
    assert APP_DB_SECRET not in seen


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql://nous_app:{APP_DB_SECRET}@postgres:5432/nous",
        f"postgresql+asyncpg://nous_app:{APP_DB_SECRET}@postgres:5432/nous",
        "postgresql://nous_app@postgres:5432/nous",
        f"'postgresql://nous_app:{APP_DB_SECRET}@postgres:5432/nous'",
    ],
)
def test_app_role_url_user_forms_accepted(rig: Rig, url: str) -> None:
    sha = _commit_app_role_overlay(rig)
    (rig.root / ".env.nous-home").write_text(
        "POSTGRES_PASSWORD=test\nHEALTH_EXPOSE_BUILD_SHA=true\n"
        f"APP_DATABASE_URL={url}\nAPP_DB_ROLE=nous_app\n"
    )
    assert rig.run("deploy.sh", sha).returncode == 0, rig.log()
    assert all(APP_ROLE_NAME in c for c in _compose_calls(rig, "up"))


def test_app_role_env_in_compose_spacing_is_read(rig: Rig) -> None:
    # Whitespace before the names and around "=", as Compose accepts it: the
    # deployer must see the same opt-in Compose will, not skip the overlay.
    sha = _commit_app_role_overlay(rig)
    (rig.root / ".env.nous-home").write_text(
        "POSTGRES_PASSWORD=test\nHEALTH_EXPOSE_BUILD_SHA=true\n"
        f"  APP_DATABASE_URL = postgresql://nous_app:{APP_DB_SECRET}@postgres:5432/nous\n"
        "  export APP_DB_ROLE = nous_app  # the application role\n"
    )
    result = rig.run("deploy.sh", sha)
    assert result.returncode == 0, rig.log()
    ups = _compose_calls(rig, "up")
    assert ups and all(APP_ROLE_NAME in c for c in ups)
    seen = result.stdout + result.stderr + rig.log() + json.dumps(rig.state())
    assert APP_DB_SECRET not in seen


def test_failed_langgraph_setup_leaves_the_old_containers_running(rig: Rig) -> None:
    sha = _commit_app_role_overlay(rig)
    (rig.root / ".env.nous-home").write_text(APP_ROLE_ENV)
    rig.update(current=["rev1"], fail_langgraph=True)
    assert rig.run("deploy.sh", sha).returncode == 1
    state = rig.state()
    assert state["live"] == OLD_SHA
    assert state["images"][f"{IMAGE}:local"] == OLD_SHA
    assert _ups(rig) == []
    description = state["statuses"][-1]["description"]
    assert state["statuses"][-1]["state"] == "failure"
    assert "LangGraph" in description and "backup" in description


def test_app_role_dry_run_skips_langgraph_setup(rig: Rig) -> None:
    sha = _commit_app_role_overlay(rig)
    (rig.root / ".env.nous-home").write_text(APP_ROLE_ENV)
    assert rig.run("deploy.sh", "--dry-run", sha).returncode == 0, rig.log()
    assert not any(LANGGRAPH_SETUP in c for c in rig.calls())
    assert _ups(rig) == []


def test_app_role_commit_without_overlay_runs_as_before(rig: Rig) -> None:
    # Opted in, but the commit predates the overlay (a rollback target, say):
    # it starts as it always did, on the owner login.
    (rig.root / ".env.nous-home").write_text(APP_ROLE_ENV)
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert not any(APP_ROLE_NAME in c for c in rig.calls())
    assert not any(LANGGRAPH_SETUP in c for c in rig.calls())
    assert "has no config/docker-compose/" + APP_ROLE_NAME in rig.log()


def test_app_role_overlay_covers_every_app_service() -> None:
    import yaml

    base = yaml.safe_load(BASE_COMPOSE.read_text())
    overlay = yaml.safe_load(APP_ROLE_COMPOSE.read_text())
    # Every long-running service on the backend image is in the overlay and
    # in deploy.sh's APP_SERVICES; a new one must be added to both.
    on_backend_image = [
        name
        for name, svc in base["services"].items()
        if svc.get("image") == f"{IMAGE}:local"
    ]
    assert sorted(on_backend_image) == sorted(APP_SERVICES)
    assert sorted(overlay["services"]) == sorted(APP_SERVICES)
    deploy = (DEPLOYER / "deploy.sh").read_text()
    assert f"APP_SERVICES=({' '.join(APP_SERVICES)})" in deploy
    for name in APP_SERVICES:
        env = overlay["services"][name]["environment"]
        assert env["DATABASE_URL"].startswith("${APP_DATABASE_URL:?")
        # The env file hands every container the owner login; blank it.
        assert env["POSTGRES_USER"] == "" and env["POSTGRES_PASSWORD"] == ""
        assert set(overlay["services"][name]) == {"environment"}
    # The base file, which migrations use, keeps the owner URL.
    owner_url = base["services"]["backend"]["environment"]["DATABASE_URL"]
    assert owner_url.startswith("postgresql://${POSTGRES_USER:-postgres}:")
    assert "APP_DATABASE_URL" not in BASE_COMPOSE.read_text()


# --- poll.sh -------------------------------------------------------------


def test_poll_deploys_a_new_green_commit_once(rig: Rig) -> None:
    rig.update(green=rig.c2)
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c2, rig.log()
    before = len(rig.calls())
    assert rig.run("poll.sh").returncode == 0
    # An unchanged SHA still gets a health check, but no mutating command.
    docker = [c for c in rig.calls()[before:] if c.startswith("docker")]
    assert len(docker) == 2
    assert docker[0].endswith("config --format json")
    assert docker[1].endswith("ps --all --no-trunc --format json")


def test_poll_stops_retrying_after_two_failures(rig: Rig) -> None:
    rig.update(green=rig.c2, fail_build=True)
    for _ in range(3):
        assert rig.run("poll.sh").returncode == 0
    # docker calls only: the failure status reads "image build failed".
    builds = [c for c in rig.calls() if c.startswith("docker") and " build " in c]
    assert len(builds) == 2
    assert rig.read_state(f"failures/{rig.c2}") == "2"
    # The outcome is easy to find: the exit code and the failure count.
    log = rig.log()
    assert f"{rig.c2[:12]} exited 1; failure 1/2" in log
    assert f"{rig.c2[:12]} exited 1; failure 2/2" in log
    assert "giving up on " + rig.c2[:12] in log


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
    assert "could not query GitHub" in rig.log()


def test_poll_leaves_a_running_deploy_alone(rig: Rig) -> None:
    rig.update(green=rig.c2)
    pid = str(rig.fake_deploy())
    rig.write_state("lock/pid", pid)
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == OLD_SHA
    assert not any(c.startswith(("docker", "gh")) for c in rig.calls())
    assert not (rig.root / "release").exists()
    assert rig.read_state(f"failures/{rig.c2}") == ""
    assert rig.read_state("lock/pid") == pid


def test_poll_ignores_a_corrupt_failure_count(rig: Rig) -> None:
    rig.update(green=rig.c2)
    rig.write_state(f"failures/{rig.c2}", "x[$(touch pwned)]")
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c2, rig.log()
    assert not list(rig.tmp.rglob("pwned"))


# --- install.sh ----------------------------------------------------------


def test_install_no_load_copies_scripts_without_persisting_any_agent(rig: Rig) -> None:
    result = rig.run("install.sh", "--no-load")
    assert result.returncode == 0, result.stderr
    dest = rig.root / "deployer"
    for name in ("lib.sh", "monitor.py", "deploy.sh", "poll.sh"):
        assert (dest / name).read_text() == (DEPLOYER / name).read_text()
        assert os.access(dest / name, os.X_OK)
    assert not list((rig.tmp / "LaunchAgents").glob("*.plist"))
    assert not any(c.startswith("launchctl") for c in rig.calls())


def test_install_explicit_deployer_plist(rig: Rig) -> None:
    dest = rig.root / "deployer"
    assert rig.run("install.sh", "--with-deploy").returncode == 0
    agent = rig.tmp / "LaunchAgents" / "com.nous-home.deployer.plist"
    plist = plistlib.loads(agent.read_bytes())
    assert plist["Label"] == "com.nous-home.deployer"
    assert plist["ProgramArguments"] == ["/bin/bash", str(dest / "poll.sh")]
    assert plist["StartInterval"] == 120
    # Background would throttle the docker CLI's context upload and pg_dump.
    assert plist["ProcessType"] == "Adaptive"
    env = plist["EnvironmentVariables"]
    assert "/opt/homebrew/bin" in env["PATH"]
    assert env["NOUS_ROOT"] == str(rig.root)


def test_install_loads_the_agent(rig: Rig) -> None:
    assert rig.run("install.sh", "--with-deploy").returncode == 0
    calls = rig.calls()
    bootout = next(
        i for i, c in enumerate(calls) if c.startswith("launchctl bootout gui/")
    )
    bootstrap = next(
        i for i, c in enumerate(calls) if c.startswith("launchctl bootstrap gui/")
    )
    assert bootout < bootstrap


# Mutation check for deployment/nous-home/install.sh:117. Removing the deploy
# lock check allowed both reload modes to succeed during an active deploy.
# After restoration the script diff was empty and both cases passed.
# python -m pytest --confcutdir=tests/unit/scripts -q -p no:cacheprovider --no-cov \
#   tests/unit/scripts/test_nous_home_deployer.py::test_install_refuses_to_reload_during_a_deploy
@pytest.mark.parametrize("mode", ["--with-deploy", "--with-backup"])
def test_install_refuses_to_reload_during_a_deploy(rig: Rig, mode: str) -> None:
    pid = str(rig.fake_deploy())
    rig.write_state("lock/pid", pid)
    result = rig.run("install.sh", mode)
    assert result.returncode == 75
    assert "deploy" in result.stderr and pid in result.stderr
    assert not any(c.startswith("launchctl") for c in rig.calls())
    assert not (rig.root / "deployer").exists()
    assert rig.read_state("lock/pid") == pid


def test_install_no_load_runs_during_a_deploy(rig: Rig) -> None:
    rig.write_state("lock/pid", str(rig.fake_deploy()))
    assert rig.run("install.sh", "--no-load").returncode == 0
    assert (rig.root / "deployer" / "poll.sh").exists()
    assert not any(c.startswith("launchctl") for c in rig.calls())


def test_install_force_reloads_during_a_deploy(rig: Rig) -> None:
    rig.write_state("lock/pid", str(rig.fake_deploy()))
    assert rig.run("install.sh", "--with-deploy", "--force").returncode == 0
    assert any(c.startswith("launchctl bootstrap gui/") for c in rig.calls())
    assert "--force" in rig.log()


def test_install_ignores_a_stale_lock(rig: Rig) -> None:
    rig.write_state("lock/pid", "999999")
    assert rig.run("install.sh", "--with-deploy").returncode == 0
    assert any(c.startswith("launchctl bootstrap gui/") for c in rig.calls())


def test_install_rejects_unknown_arguments(rig: Rig) -> None:
    assert rig.run("install.sh", "--bogus").returncode == 2
    assert not (rig.root / "deployer").exists()


def test_poll_and_install_never_print_env_file_contents(rig: Rig) -> None:
    secret = "s3cr3t-Value-4242"
    (rig.root / ".env.nous-home").write_text(
        f"S3_SECRET_KEY={secret}\nHEALTH_EXPOSE_BUILD_SHA=true\n"
    )
    rig.update(green=rig.c2)
    seen = ""
    for script, args in (
        ("poll.sh", ()),
        ("install.sh", ("--no-load",)),
        ("install.sh", ("--with-deploy",)),
    ):
        result = rig.run(script, *args)
        assert result.returncode == 0, result.stderr
        seen += result.stdout + result.stderr
    agent = rig.tmp / "LaunchAgents" / "com.nous-home.deployer.plist"
    seen += rig.log() + agent.read_text() + json.dumps(rig.state()["statuses"])
    assert secret not in seen


def test_poll_skips_a_candidate_that_diverged_from_develop(rig: Rig) -> None:
    rig.write_state("deployed_sha", rig.c2)  # on develop
    side = rig.side_commit()
    rig.update(green=side)
    assert rig.run("poll.sh").returncode == 0
    assert not any(c.startswith("docker") and " build " in c for c in rig.calls())
    assert (
        f"skipping {side[:12]}: not a descendant of the deployed {rig.c2[:12]}"
        in rig.log()
    )
    assert rig.read_state(f"failures/{side}") == "2"


def test_poll_deploys_develop_over_an_off_develop_commit(rig: Rig) -> None:
    # A PR-branch commit (later squash-merged) or a manual --rollback can put
    # a commit that is not on develop into deployed_sha.
    rig.write_state("deployed_sha", rig.side_commit())
    rig.update(green=rig.c3)
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c3, rig.log()


def test_poll_deploys_when_the_deployed_commit_is_unknown(rig: Rig) -> None:
    rig.write_state("deployed_sha", "e" * 40)
    rig.update(green=rig.c2)
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c2, rig.log()


def test_poll_waits_for_docker_without_spending_a_failure(rig: Rig) -> None:
    rig.update(green=rig.c2, docker_down=True)
    assert rig.run("poll.sh").returncode == 0
    state = rig.state()
    assert state["live"] == OLD_SHA
    assert state["statuses"] == []
    assert rig.read_state(f"failures/{rig.c2}") == ""
    assert "docker (colima-nous-home) unreachable; will retry next poll" in rig.log()
    assert not any(c.startswith("docker") and " build " in c for c in rig.calls())


def _launchctl(rig: Rig, verb: str) -> list[int]:
    return [i for i, c in enumerate(rig.calls()) if c.startswith(f"launchctl {verb} ")]


def test_install_waits_for_bootout_and_retries_bootstrap(rig: Rig) -> None:
    rig.update(print_after_bootout=2, bootstrap_failures=1)
    result = rig.run("install.sh", "--with-deploy", NOUS_LAUNCHD_WAIT="5")
    assert result.returncode == 0, result.stderr
    (bootout,) = _launchctl(rig, "bootout")
    prints = _launchctl(rig, "print")
    bootstraps = _launchctl(rig, "bootstrap")
    assert len(prints) == 3  # loaded, loaded, gone
    assert len(bootstraps) == 2
    assert bootout < prints[0] and prints[-1] < bootstraps[0]
    assert "retrying" in rig.log()


def test_install_bootstrap_failing_twice_exits_1(rig: Rig) -> None:
    rig.update(bootstrap_failures=2)
    result = rig.run("install.sh", "--with-deploy")
    assert result.returncode == 1
    assert "launchctl bootstrap failed" in result.stderr
    assert len(_launchctl(rig, "bootstrap")) == 2


def test_install_bootstraps_after_the_bootout_wait_runs_out(rig: Rig) -> None:
    rig.update(print_after_bootout=10_000)
    assert (
        rig.run("install.sh", "--with-deploy", NOUS_LAUNCHD_WAIT="0.2").returncode == 0
    )
    assert len(_launchctl(rig, "bootstrap")) == 1
    assert "still loaded" in rig.log()


# --- final review fixes ----------------------------------------------------


def test_redeploying_the_running_commit_keeps_the_rollback_target(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c1).returncode == 0, rig.log()
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert rig.state()["images"][f"{IMAGE}:previous"] == rig.c1
    assert rig.read_state("previous_sha") == rig.c1
    assert "already runs " + rig.c2[:12] in rig.log()
    assert rig.run("deploy.sh", "--rollback").returncode == 0, rig.log()
    assert rig.state()["live"] == rig.c1
    assert rig.read_state("deployed_sha") == rig.c1


def _interrupted_switch(rig: Rig, previous: bool, previous_sha: bool) -> None:
    """A deploy of c2 was killed after `compose up`: c2 runs, c1 is recorded."""
    images = {
        f"{IMAGE}:local": rig.c2,
        f"{IMAGE}:{rig.c2}": rig.c2,
        f"{IMAGE}:{rig.c1}": rig.c1,
    }
    if previous:
        images[f"{IMAGE}:previous"] = OLD_SHA
    rig.update(images=images, live=rig.c2)
    rig.write_state("deployed_sha", rig.c1)
    if previous_sha:
        rig.write_state("previous_sha", OLD_SHA)


def test_auto_rollback_after_an_interrupted_switch_keeps_the_old_pair(rig: Rig) -> None:
    _interrupted_switch(rig, previous=True, previous_sha=True)
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_FAIL_HEALTH="1")
    assert result.returncode == 1
    state = rig.state()
    assert state["live"] == OLD_SHA
    desc = state["statuses"][-1]["description"]
    assert "rolled back to " + OLD_SHA[:12] in desc
    assert rig.c2[:12] not in desc.split(";")[0]
    assert state["images"][f"{IMAGE}:previous"] == OLD_SHA


def test_interrupted_switch_without_previous_sha_uses_the_images_sha(
    rig: Rig,
) -> None:
    _interrupted_switch(rig, previous=True, previous_sha=False)
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_FAIL_HEALTH="1")
    assert result.returncode == 1
    assert rig.state()["live"] == OLD_SHA
    desc = rig.state()["statuses"][-1]["description"]
    assert desc.startswith("rolled back to " + OLD_SHA[:12])


def test_interrupted_switch_with_no_known_previous_sha_checks_health_only(
    rig: Rig,
) -> None:
    _interrupted_switch(rig, previous=True, previous_sha=False)
    rig.update(image_git_sha="unknown")
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_FAIL_HEALTH="1")
    assert result.returncode == 1
    assert rig.state()["live"] == OLD_SHA
    desc = rig.state()["statuses"][-1]["description"]
    assert desc.startswith("rolled back, previous commit unknown")


def test_interrupted_switch_without_previous_image_does_not_claim_a_rollback(
    rig: Rig,
) -> None:
    _interrupted_switch(rig, previous=False, previous_sha=False)
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_FAIL_HEALTH="1")
    assert result.returncode == 1
    desc = rig.state()["statuses"][-1]["description"]
    assert desc.startswith("no previous image to roll back to")


def test_lock_held_by_a_non_deploy_process_is_stale(rig: Rig) -> None:
    rig.write_state("lock/pid", str(os.getpid()))  # alive, but pytest
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert "clearing a stale lock" in rig.log()


def test_poll_and_install_ignore_a_lock_held_by_a_non_deploy_process(rig: Rig) -> None:
    rig.update(green=rig.c2)
    rig.write_state("lock/pid", str(os.getpid()))
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c2, rig.log()
    rig.write_state("lock/pid", str(os.getpid()))
    assert rig.run("install.sh", "--with-deploy").returncode == 0
    assert any(c.startswith("launchctl bootstrap gui/") for c in rig.calls())


def test_pause_stops_the_poller_without_a_rollback(rig: Rig) -> None:
    rig.update(green=rig.c2)
    result = rig.run("deploy.sh", "--pause", "restoring a backup")
    assert result.returncode == 0, rig.log()
    assert "restoring a backup" in rig.read_state("paused")
    assert not any(c.startswith("docker") for c in rig.calls())
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == OLD_SHA
    assert rig.run("deploy.sh", "--resume").returncode == 0
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c2, rig.log()


@pytest.mark.parametrize(
    "setup",
    ["missing_env", "fail_config", "fail_migrate", "fail_health"],
)
def test_statuses_never_name_a_local_path(rig: Rig, setup: str) -> None:
    extra = {}
    if setup == "missing_env":
        (rig.root / ".env.nous-home").unlink()
    elif setup == "fail_config":
        rig.update(fail_config=True)
    elif setup == "fail_migrate":
        rig.update(current=["rev1"], fail_migrate=True)
    else:
        rig.update(current=["rev1"])
        extra = {"NOUS_DEPLOY_FAIL_HEALTH": "1"}
    assert rig.run("deploy.sh", rig.c2, **extra).returncode == 1
    # Statuses are cut to 140 characters, so look for path prefixes too.
    descriptions = [s["description"] for s in rig.state()["statuses"]]
    prefixes = {str(rig.tmp)[:20], str(rig.tmp.resolve())[:20], "/Users/", "/home/"}
    for desc in descriptions:
        assert "/.env.nous-home" not in desc
        for prefix in prefixes:
            assert prefix not in desc, desc
    if setup in ("missing_env", "fail_config"):
        assert str(rig.root / ".env.nous-home") in rig.log()


@pytest.mark.parametrize(
    "on_info",
    [
        {"paused": "rolled back by hand"},
        {"failures/__C2__": "2"},
        {"installing": "install.sh is reloading the agent"},
    ],
)
def test_deploy_from_poll_rechecks_pause_and_failures_under_the_lock(
    rig: Rig, on_info: dict
) -> None:
    # Another process (deploy.sh --rollback) changes the state between
    # poll.sh's checks and deploy.sh taking the lock.
    on_info = {k.replace("__C2__", rig.c2): v for k, v in on_info.items()}
    rig.update(green=rig.c2, on_info=on_info)
    assert rig.run("poll.sh").returncode == 0
    state = rig.state()
    assert state["live"] == OLD_SHA
    assert state["statuses"] == []
    assert not any(c.startswith("docker") and " build " in c for c in rig.calls())
    assert "skipping " + rig.c2[:12] in rig.log()
    if f"failures/{rig.c2}" in on_info:
        assert rig.read_state(f"failures/{rig.c2}") == "2"
    else:
        assert rig.read_state(f"failures/{rig.c2}") == ""


def test_deploy_from_poll_runs_normally_otherwise(rig: Rig) -> None:
    assert rig.run("deploy.sh", "--from-poll", rig.c2).returncode == 0, rig.log()
    assert rig.state()["live"] == rig.c2


def test_success_prunes_dangling_images_and_failure_does_not(rig: Rig) -> None:
    rig.update(fail_build=True)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    assert not any("image prune" in c for c in rig.calls())
    rig.update(fail_build=False)
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert any(c.endswith("image prune -f") for c in rig.calls())


def test_poll_rotates_a_large_log(rig: Rig) -> None:
    log = rig.root / "logs" / "deployer.log"
    log.parent.mkdir(parents=True)
    log.write_text("old line\n" * 50)
    rig.update(gh_down=True)
    assert rig.run("poll.sh", NOUS_LOG_MAX_BYTES="100").returncode == 0
    assert (log.parent / "deployer.log.1").read_text() == "old line\n" * 50
    assert "old line" not in log.read_text()


def test_poll_never_rotates_the_log_during_a_deploy(rig: Rig) -> None:
    log = rig.root / "logs" / "deployer.log"
    log.parent.mkdir(parents=True)
    log.write_text("old line\n" * 50)
    rig.write_state("lock/pid", str(rig.fake_deploy()))
    assert rig.run("poll.sh", NOUS_LOG_MAX_BYTES="100").returncode == 0
    assert not (log.parent / "deployer.log.1").exists()
    assert log.read_text().startswith("old line\n" * 50)


def test_compose_scan_allows_words_like_records(rig: Rig) -> None:
    rig.update(rendered="labels:\n  note: keep 30 days of records. ok")
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()


# --- PR review fixes -------------------------------------------------------


def _age(path: Path, seconds: float) -> None:
    """Make a file or directory look `seconds` old."""
    old = time.time() - seconds
    os.utime(path, (old, old))


def test_a_fresh_ownerless_lock_makes_a_deploy_wait(rig: Rig) -> None:
    # Another deploy has created the lock but not yet written its pid.
    (rig.root / "state" / "lock").mkdir(parents=True)
    assert rig.run("deploy.sh", rig.c2).returncode == 75
    assert (rig.root / "state" / "lock").is_dir()
    assert rig.state()["live"] == OLD_SHA


@pytest.mark.parametrize("content", [None, "not-a-pid"])
def test_an_old_ownerless_lock_is_cleared(rig: Rig, content: str | None) -> None:
    lock = rig.root / "state" / "lock"
    lock.mkdir(parents=True)
    if content is not None:
        (lock / "pid").write_text(content + "\n")
    _age(lock, 120)
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert "clearing a stale lock" in rig.log()
    assert not lock.exists()
    assert not list((rig.root / "state").glob("lock.stale.*"))


def test_a_fresh_dead_pid_lock_is_still_cleared(rig: Rig) -> None:
    rig.write_state("lock/pid", "999999")
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()


def test_pause_waits_for_a_running_deploy_and_times_out(rig: Rig) -> None:
    rig.write_state("lock/pid", str(rig.fake_deploy()))
    result = rig.run(
        "deploy.sh",
        "--pause",
        "restore",
        NOUS_PAUSE_WAIT="0.5",
        NOUS_PAUSE_INTERVAL="0.1",
    )
    assert result.returncode == 75
    assert (rig.root / "state" / "paused").exists()
    assert "waiting for the running deploy" in rig.log()
    assert "auto-deploy stays paused" in rig.log()


def test_pause_returns_once_the_running_deploy_ends(rig: Rig) -> None:
    rig.write_state("lock/pid", str(rig.fake_deploy(seconds=1)))
    result = rig.run(
        "deploy.sh",
        "--pause",
        "restore",
        NOUS_PAUSE_WAIT="20",
        NOUS_PAUSE_INTERVAL="0.1",
    )
    assert result.returncode == 0, rig.log()
    assert (rig.root / "state" / "paused").exists()
    assert "waiting for the running deploy" in rig.log()


def test_poll_skips_while_install_reloads_the_agent(rig: Rig) -> None:
    rig.update(green=rig.c2)
    rig.write_state("installing", "install.sh pid 1")
    assert rig.run("poll.sh").returncode == 0
    assert not any(c.startswith(("gh", "docker")) for c in rig.calls())
    assert "install.sh is reloading the agent" in rig.log()


def test_poll_ignores_a_stale_install_marker(rig: Rig) -> None:
    rig.update(green=rig.c2)
    rig.write_state("installing", "install.sh pid 1")
    _age(rig.root / "state" / "installing", 3600)
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c2, rig.log()
    assert "stale install marker" in rig.log()


def test_install_removes_its_marker_on_success_and_refusal(rig: Rig) -> None:
    marker = rig.root / "state" / "installing"
    assert rig.run("install.sh", "--with-deploy").returncode == 0
    assert not marker.exists()
    rig.write_state("lock/pid", str(rig.fake_deploy()))
    assert rig.run("install.sh", "--with-deploy").returncode == 75
    assert not marker.exists()


def test_install_marks_itself_before_checking_the_lock(rig: Rig) -> None:
    # The marker must exist while launchctl runs: a poll in between skips.
    rig.update(record_marker=True)
    assert rig.run("install.sh", "--with-deploy").returncode == 0
    assert rig.state()["marker_seen"] == ["bootout", "bootstrap"]


def test_failed_manual_rollback_stays_paused(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    rig.update(fail_up=True)
    assert rig.run("deploy.sh", "--rollback").returncode == 1
    assert (rig.root / "state" / "paused").exists()
    assert rig.read_state(f"failures/{rig.c2}") == "2"
    assert "ROLLBACK FAILED" in rig.log()


def test_bookkeeping_failure_after_verification_is_not_a_failure(rig: Rig) -> None:
    rig.update(fail_previous_tag=True)
    result = rig.run("deploy.sh", rig.c2)
    assert result.returncode == 0, rig.log()
    status = rig.state()["statuses"][-1]
    assert status["state"] == "success"
    assert "rollback target may be stale" in status["description"]
    assert rig.read_state("deployed_sha") == rig.c2
    assert "WARNING" in rig.log() and "rollback target may be stale" in rig.log()


def test_rollback_trusts_the_previous_images_own_sha(rig: Rig) -> None:
    images = rig.state()["images"]
    images[f"{IMAGE}:previous"] = rig.c1
    rig.update(images=images)
    rig.write_state("previous_sha", OLD_SHA)
    result = rig.run("deploy.sh", "--rollback")
    assert result.returncode == 0, rig.log()
    assert rig.state()["live"] == rig.c1
    assert rig.read_state("deployed_sha") == rig.c1
    assert "disagree" in rig.log()


def test_poll_skips_a_green_commit_that_is_not_on_develop(rig: Rig) -> None:
    side = rig.side_commit()
    rig.update(green=side)
    assert rig.run("poll.sh").returncode == 0
    assert not any(c.startswith("docker") and " build " in c for c in rig.calls())
    assert f"skipping {side[:12]}: not on develop" in rig.log()
    assert rig.read_state(f"failures/{side}") == "2"


# --- backups: the deploy guard ---------------------------------------------
#
# Mutation-verified (docs/engineering/testing.md) with
#   pytest -q tests/unit/scripts/test_nous_home_deployer.py -k backup
# Guards (lines on 2026-12-22): refuse_during_backup in deploy.sh:101 and its
# call after acquire_lock (deploy.sh:665), the backup_pid checks in poll.sh:75
# (main), poll.sh:41 (rotate_log) and install.sh:57, and the script-name match in
# lib.sh:108 (is_script_pid).


def _backup_running(rig: Rig) -> str:
    pid = str(rig.fake_script("backup.sh"))
    rig.write_state("backing-up", pid)
    return pid


@pytest.mark.parametrize("flag", [None, "--dry-run", "--from-poll"])
def test_deploy_refuses_during_a_backup(rig: Rig, flag: str | None) -> None:
    pid = _backup_running(rig)
    args = [rig.c2] if flag is None else [flag, rig.c2]
    assert rig.run("deploy.sh", *args).returncode == 75
    assert f"a backup (pid {pid}) is running" in rig.log()
    # Nothing backup.sh depends on was touched, and no status was posted.
    assert not any(c.startswith(("docker", "gh")) for c in rig.calls())
    assert not (rig.root / "release").exists()
    # The marker is the backup's; the lock is given back.
    assert rig.read_state("backing-up") == pid
    assert not (rig.root / "state" / "lock").exists()


def test_deploy_checks_for_a_backup_only_once_it_holds_the_lock(rig: Rig) -> None:
    # backup.sh writes its marker, then checks the lock. If deploy.sh checked
    # the marker before it took the lock, both could go ahead.
    pid = _backup_running(rig)
    assert rig.run("deploy.sh", rig.c2).returncode == 75
    asked = [line for line in rig.ps_calls() if line.startswith(f"{pid} ")]
    assert asked == [f"{pid} locked"]


@pytest.mark.parametrize("holder", ["dead", "other process", "deploy.sh", "garbage"])
def test_a_stale_backup_marker_blocks_nothing(rig: Rig, holder: str) -> None:
    value = {
        "dead": lambda: "999999",
        "other process": lambda: str(os.getpid()),
        "deploy.sh": lambda: str(rig.fake_deploy()),
        "garbage": lambda: "not a pid",
    }[holder]()
    rig.write_state("backing-up", value)
    rig.update(green=rig.c2)
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c2, rig.log()
    assert rig.run("install.sh", "--with-deploy").returncode == 0


def test_rollback_is_not_blocked_by_a_backup(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    _backup_running(rig)
    assert rig.run("deploy.sh", "--rollback").returncode == 0, rig.log()
    assert rig.state()["live"] == OLD_SHA


def test_poll_skips_while_a_backup_runs(rig: Rig) -> None:
    rig.update(green=rig.c2)
    pid = _backup_running(rig)
    assert rig.run("poll.sh").returncode == 0
    assert f"a backup (pid {pid}) is running; skipping this poll" in rig.log()
    assert not any(c.startswith(("docker", "gh")) for c in rig.calls())
    assert not (rig.root / "release").exists()
    assert rig.read_state(f"failures/{rig.c2}") == ""


def test_a_backup_that_starts_during_a_poll_costs_no_failure(rig: Rig) -> None:
    # The marker appears after poll.sh looked and before deploy.sh runs.
    pid = str(rig.fake_script("backup.sh"))
    rig.update(green=rig.c2, on_info={"backing-up": pid})
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == OLD_SHA
    assert rig.read_state(f"failures/{rig.c2}") == ""
    assert "a deploy or a backup is running; will try" in rig.log()
    (rig.root / "state" / "backing-up").unlink()
    rig.update(on_info={})
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c2, rig.log()


@pytest.mark.parametrize("script", ["poll.sh", "deploy.sh"])
def test_a_deploy_runs_while_a_backup_only_pushes(rig: Rig, script: str) -> None:
    # Mutation check: deploy.sh or poll.sh also asking backup_push_pid.
    rig.write_state("backup-pushing", str(rig.fake_script("backup.sh")))
    rig.update(green=rig.c2)
    args = [rig.c2] if script == "deploy.sh" else []
    assert rig.run(script, *args).returncode == 0, rig.log()
    assert rig.state()["live"] == rig.c2, rig.log()


def test_poll_never_rotates_the_log_during_a_backup(rig: Rig) -> None:
    log = rig.root / "logs" / "deployer.log"
    log.parent.mkdir(parents=True)
    log.write_text("old line\n" * 50)
    _backup_running(rig)
    assert rig.run("poll.sh", NOUS_LOG_MAX_BYTES="100").returncode == 0
    assert not (log.parent / "deployer.log.1").exists()


# --- backups: install.sh ---------------------------------------------------

BACKUP_LABEL = "com.nous-home.backup"
RECOVERY_LABEL = "com.nous-home.backup-recovery"
DEPLOY_LABEL = "com.nous-home.deployer"


def _agents(rig: Rig, verb: str) -> list[str]:
    """The agents that install.sh passed to `launchctl <verb>`, in order."""
    lines = [c for c in rig.calls() if c.startswith(f"launchctl {verb} ")]
    return [line.rsplit("/", 1)[1].removesuffix(".plist") for line in lines]


@pytest.mark.parametrize(
    "args", [[], ["--force"], ["--no-load", "--with-deploy"], ["--no-load", "--force"]]
)
def test_install_requires_an_explicit_mode(rig: Rig, args: list[str]) -> None:
    assert rig.run("install.sh", *args).returncode == 2
    assert not (rig.root / "deployer").exists()
    assert not rig.calls()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--with-deploy"], [DEPLOY_LABEL]),
        (["--with-backup"], [RECOVERY_LABEL, BACKUP_LABEL]),
        (
            ["--with-backup", "--with-deploy"],
            [RECOVERY_LABEL, BACKUP_LABEL, DEPLOY_LABEL],
        ),
        (["--no-load"], []),
    ],
)
def test_install_persists_and_reloads_only_selected_agents(
    rig: Rig, args: list[str], expected: list[str]
) -> None:
    result = rig.run("install.sh", *args)
    assert result.returncode == 0, result.stderr
    assert _agents(rig, "bootout") == _agents(rig, "bootstrap") == expected
    agents = rig.tmp / "LaunchAgents"
    assert {p.stem for p in agents.glob("*.plist")} == set(expected)


@pytest.mark.parametrize(
    ("mode", "untouched"),
    [
        ("--with-backup", DEPLOY_LABEL),
        ("--with-deploy", BACKUP_LABEL),
        ("--no-load", DEPLOY_LABEL),
    ],
)
def test_install_preserves_unselected_plists(
    rig: Rig, mode: str, untouched: str
) -> None:
    agent = rig.tmp / "LaunchAgents" / f"{untouched}.plist"
    agent.parent.mkdir(exist_ok=True)
    agent.write_text("existing")
    assert rig.run("install.sh", mode).returncode == 0
    assert agent.read_text() == "existing"
    assert not any(untouched in c for c in rig.calls())


def test_backup_only_does_not_install_the_deployer(rig: Rig) -> None:
    assert rig.run("install.sh", "--with-backup").returncode == 0
    for name in ("deploy.sh", "poll.sh", "monitor.py"):
        assert not (rig.root / "deployer" / name).exists()
    for name in ("backup.sh", "restore-check.sh", "recover-neo4j.sh"):
        installed = rig.root / "deployer" / name
        assert installed.read_text() == (DEPLOYER / name).read_text()
        assert os.access(installed, os.X_OK)
    assert (rig.tmp / "LaunchAgents" / f"{BACKUP_LABEL}.plist").exists()


def test_install_requires_recovery_before_scheduling_dumps(rig: Rig) -> None:
    rig.update(bootstrap_failures=2)
    assert rig.run("install.sh", "--with-backup").returncode == 1
    assert _agents(rig, "bootstrap") == [RECOVERY_LABEL, RECOVERY_LABEL]
    agents = rig.tmp / "LaunchAgents"
    assert not (agents / f"{BACKUP_LABEL}.plist").exists()
    assert not (agents / f"{DEPLOY_LABEL}.plist").exists()


def test_install_with_backup_reuses_the_bootstrap_retry(rig: Rig) -> None:
    rig.update(print_after_bootout=1, bootstrap_failures=1)
    result = rig.run("install.sh", "--with-backup")
    assert result.returncode == 0, result.stderr
    assert _agents(rig, "bootstrap") == [
        RECOVERY_LABEL,
        RECOVERY_LABEL,
        BACKUP_LABEL,
    ]


def test_install_no_load_and_with_backup_contradict(rig: Rig) -> None:
    assert rig.run("install.sh", "--no-load", "--with-backup").returncode == 2
    assert not (rig.root / "deployer").exists()


@pytest.mark.parametrize("wait", ["0.1", "5"])
def test_install_waits_longer_for_the_backup_agent(rig: Rig, wait: str) -> None:
    # launchd gives a killed backup.sh the plist's ExitTimeOut, not 10 s.
    rig.update(print_after_bootout=6)
    result = rig.run(
        "install.sh",
        "--with-backup",
        "--with-deploy",
        NOUS_LAUNCHD_WAIT="0.1",
        NOUS_LAUNCHD_BACKUP_WAIT=wait,
    )
    assert result.returncode == 0, result.stderr
    gave_up = f"{BACKUP_LABEL} still loaded" in rig.log()
    assert gave_up == (wait == "0.1")
    assert "com.nous-home.deployer still loaded" in rig.log()


# Mutation check for deployment/nous-home/install.sh:124. Removing the first
# refuse_during_backup call broke the early refusal in all four cases.
# After restoration the script diff was empty and all four cases passed.
# python -m pytest --confcutdir=tests/unit/scripts -q -p no:cacheprovider --no-cov \
#   tests/unit/scripts/test_nous_home_deployer.py::test_install_refuses_to_reload_during_a_backup
@pytest.mark.parametrize("marker", ["backing-up", "backup-pushing"])
@pytest.mark.parametrize("args", [["--with-deploy"], ["--with-backup"]])
def test_install_refuses_to_reload_during_a_backup(
    rig: Rig, args: list[str], marker: str
) -> None:
    pid = str(rig.fake_script("backup.sh"))
    rig.write_state(marker, pid)
    result = rig.run("install.sh", *args)
    assert result.returncode == 75
    assert f"a backup (pid {pid}) is running" in result.stderr
    assert not any(c.startswith("launchctl") for c in rig.calls())
    assert not (rig.root / "deployer").exists()
    assert not (rig.root / "state" / "installing").exists()


def test_install_no_load_runs_during_a_backup(rig: Rig) -> None:
    _backup_running(rig)
    assert rig.run("install.sh", "--no-load").returncode == 0
    assert (rig.root / "deployer" / "backup.sh").exists()
    assert not any(c.startswith("launchctl") for c in rig.calls())


def test_install_force_reloads_during_a_backup(rig: Rig) -> None:
    pid = _backup_running(rig)
    assert rig.run("install.sh", "--with-backup", "--force").returncode == 0
    assert BACKUP_LABEL in _agents(rig, "bootstrap")
    assert f"--force: reloading while backup pid {pid} runs" in rig.log()


def test_backup_agent_plist(rig: Rig) -> None:
    assert rig.run("install.sh", "--with-backup", "--with-deploy").returncode == 0
    agents = rig.tmp / "LaunchAgents"
    backup = plistlib.loads((agents / f"{BACKUP_LABEL}.plist").read_bytes())
    deployer = plistlib.loads((agents / "com.nous-home.deployer.plist").read_bytes())
    log = str(rig.root / "logs" / "backup.launchd.log")
    assert backup.pop("Label") == BACKUP_LABEL
    assert backup.pop("ProgramArguments") == [
        "/bin/bash",
        str(rig.root / "deployer" / "backup.sh"),
    ]
    assert backup.pop("StartCalendarInterval") == {"Hour": 4, "Minute": 30}
    assert backup.pop("RunAtLoad") is False
    assert backup.pop("ExitTimeOut") == 180
    assert backup.pop("StandardOutPath") == log
    assert backup.pop("StandardErrorPath") == log
    # Everything else is as in the deployer's plist.
    assert backup == {key: deployer[key] for key in backup}
    assert set(backup) == {
        "ProcessType",
        "LimitLoadToSessionType",
        "EnvironmentVariables",
    }


def test_backup_recovery_agent_is_independent_of_deploy(rig: Rig) -> None:
    assert rig.run("install.sh", "--with-backup").returncode == 0
    agent = rig.tmp / "LaunchAgents" / f"{RECOVERY_LABEL}.plist"
    recovery = plistlib.loads(agent.read_bytes())
    assert recovery["Label"] == RECOVERY_LABEL
    assert recovery["ProgramArguments"] == [
        "/bin/bash",
        str(rig.root / "deployer" / "recover-neo4j.sh"),
    ]
    # Mutation check for deployment/nous-home/com.nous-home.backup-recovery.plist:17.
    # RunAtLoad=true failed this case. With false restored, it passed.
    # python -m pytest --confcutdir=tests/unit/scripts -q -p no:cacheprovider --no-cov \
    #   tests/unit/scripts/test_nous_home_deployer.py::test_backup_recovery_agent_is_independent_of_deploy
    # An immediate run can claim the backup marker before install.sh has
    # loaded the nightly agent. Only the periodic timer should trigger it.
    assert recovery["RunAtLoad"] is False
    assert recovery["StartInterval"] == 120
    assert recovery["EnvironmentVariables"]["NOUS_ROOT"] == str(rig.root)
    assert recovery["ExitTimeOut"] == 180


# --- disk space ------------------------------------------------------------


def _snapshot(rig: Rig) -> dict[str, Any]:
    """What a deploy may change: tags, containers, statuses, migrations."""
    keys = ("images", "live", "running", "current", "statuses", "up_heads")
    state = rig.state()
    return {key: state.get(key) for key in keys}


PRUNE = "docker --context colima-nous-home buildx prune -f --max-used-space 10gb"
TRIM = "colima ssh -p nous-home -- sudo -n fstrim -v /var/lib/docker"


def _reclaims(rig: Rig) -> list[str]:
    return [c for c in rig.calls() if c.startswith("colima ") or " buildx prune " in c]


@pytest.mark.parametrize(
    ("args", "code"), [((), 75), (("--dry-run",), 75), (("--from-poll",), 0)]
)
def test_low_disk_stops_before_anything_changes(
    rig: Rig, args: tuple[str, ...], code: int
) -> None:
    # The clean-up runs once and helps, but not enough.
    before = _snapshot(rig)
    rig.update(free_mb=100, free_after_trim=15359)
    assert rig.run("deploy.sh", *args, rig.c2).returncode == code, rig.log()
    assert _snapshot(rig) == before  # no tag, no status, no container
    docker = "docker --context colima-nous-home"
    assert [c for c in rig.calls() if c.startswith(("docker", "colima"))] == [
        f"{docker} ps -aq",
        f"{docker} inspect --format {{{{.Image}}}} "
        "cid-backend cid-celery-worker cid-celery-beat",
        f"{docker} image ls {IMAGE} --format {{{{.Tag}}}}",
        f"{docker} image prune -f",
        PRUNE,
        TRIM,
    ]
    assert "only 100 MB free" in rig.log()
    assert "15359 MB free after the clean-up" in rig.log()
    assert f"NOT DEPLOYING {rig.c2[:12]}: only 15359 MB free" in rig.log()
    assert not (rig.root / "state" / "lock").exists()
    # One more MB is enough.
    rig.update(free_mb=15360)
    assert rig.run("deploy.sh", *args, rig.c2).returncode == 0, rig.log()
    assert any(" build " in c for c in rig.calls())


@pytest.mark.parametrize("args", [(), ("--dry-run",), ("--from-poll",)])
def test_low_disk_deploys_once_the_clean_up_made_room(
    rig: Rig, args: tuple[str, ...]
) -> None:
    rig.update(free_mb=100, free_after_trim=15360)
    assert rig.run("deploy.sh", *args, rig.c2).returncode == 0, rig.log()
    calls = rig.calls()
    build = next(i for i, c in enumerate(calls) if " build " in c)
    assert calls.index(PRUNE) < calls.index(TRIM) < build
    assert "only 100 MB free" in rig.log()
    assert "15360 MB free after the clean-up" in rig.log()
    assert "NOT DEPLOYING" not in rig.log()
    if args != ("--dry-run",):
        assert rig.state()["live"] == rig.c2


def _old_builds(rig: Rig, **names: str) -> list[str]:
    """Four old <sha> images, oldest first, next to the given names."""
    older = [str(n) * 40 for n in range(1, 5)]
    images = {f"{IMAGE}:{name}": sha for name, sha in names.items()}
    images.update({f"{IMAGE}:{sha}": sha for sha in older})
    rig.update(images=images)
    return older


def test_low_disk_recovers_space_held_by_old_images(rig: Rig) -> None:
    older = _old_builds(rig, local=OLD_SHA, previous="1" * 40, rollback="2" * 40)
    rig.update(full_above_sha_tags=2)
    assert rig.run("deploy.sh", "--dry-run", rig.c2).returncode == 0, rig.log()
    assert "only 100 MB free" in rig.log()
    assert "500000 MB free after the clean-up" in rig.log()
    images = rig.state()["images"]
    assert f"{IMAGE}:{older[0]}" not in images
    assert f"{IMAGE}:{older[1]}" not in images
    # The names that a rollback needs survive, the old tags' images included.
    assert images[f"{IMAGE}:local"] == OLD_SHA
    assert images[f"{IMAGE}:previous"] == older[0]
    assert images[f"{IMAGE}:rollback"] == OLD_SHA  # the dry run named it again


def test_low_disk_keeps_a_live_image_that_only_its_sha_names(rig: Rig) -> None:
    # After a --rollback that moved :local but failed to start the old image.
    older = _old_builds(rig, local="9" * 40, previous="9" * 40, rollback="9" * 40)
    rig.update(live=older[0], full_above_sha_tags=3)
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    images = rig.state()["images"]
    assert f"{IMAGE}:{older[1]}" not in images
    assert images[f"{IMAGE}:previous"] == older[0]  # still there to roll back to


def test_low_disk_removes_no_image_if_the_containers_are_unknown(rig: Rig) -> None:
    _old_builds(rig, local=OLD_SHA)
    rig.update(fail_ps=True, full_above_sha_tags=2)
    before = _snapshot(rig)
    assert rig.run("deploy.sh", rig.c2).returncode == 75, rig.log()
    assert _snapshot(rig) == before
    assert "WARNING: could not prune old images" in rig.log()


@pytest.mark.parametrize(
    "trouble",
    [
        {"fail_cache_prune": True, "fail_trim": True},
        {"trim_seconds": 60},
        {"docker_down": True},
    ],
    ids=["fails", "hangs", "docker down"],
)
def test_low_disk_with_a_broken_clean_up_refuses_cleanly(
    rig: Rig, trouble: dict[str, object]
) -> None:
    before = _snapshot(rig)
    rig.update(free_mb=100, **trouble)
    result = rig.run("deploy.sh", rig.c2, NOUS_RECLAIM_TIMEOUT="2")
    assert result.returncode == 75, rig.log()
    assert _snapshot(rig) == before
    assert "WARNING: could not" in rig.log()
    assert "NOT DEPLOYING" in rig.log()
    assert "FAILED" not in rig.log()
    assert not (rig.root / "state" / "lock").exists()


def test_low_disk_never_spends_the_failure_budget(rig: Rig) -> None:
    rig.update(green=rig.c2, free_mb=100)
    for _ in range(3):
        assert rig.run("poll.sh").returncode == 0
    assert rig.log().count("NOT DEPLOYING") == 3
    assert rig.read_state(f"failures/{rig.c2}") == ""
    assert rig.state()["statuses"] == []
    # The same commit deploys once there is room.
    rig.update(free_mb=500000)
    assert rig.run("poll.sh").returncode == 0
    assert rig.read_state("deployed_sha") == rig.c2, rig.log()


@pytest.mark.parametrize(
    ("free", "limit"), [("", "15360"), (500000, "15 GB")], ids=["df fails", "bad knob"]
)
def test_disk_check_that_cannot_run_stops_the_deploy(
    rig: Rig, free: object, limit: str
) -> None:
    rig.update(free_mb=free)
    result = rig.run("deploy.sh", rig.c2, NOUS_DEPLOY_MIN_FREE_MB=limit)
    assert result.returncode == 75
    assert "NOT DEPLOYING" in rig.log()
    assert rig.state()["statuses"] == []
    assert _reclaims(rig) == []  # no reading says that space is short


def test_disk_check_reads_the_volume_of_the_vm_disk(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    colima_home = rig.tmp / "colima home"
    colima_home.mkdir()
    env = {"COLIMA_HOME": str(colima_home)}
    assert rig.run("deploy.sh", rig.c3, **env).returncode == 0, rig.log()
    checks = [c for c in rig.calls() if c.startswith("df ")]
    # Without a Colima directory: the home volume.
    assert checks == [f"df -Pk {rig.env['HOME']}", f"df -Pk {colima_home}"]


def test_low_disk_does_not_block_rollback_pause_or_resume(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    rig.update(free_mb=0)
    assert rig.run("deploy.sh", "--rollback").returncode == 0, rig.log()
    assert rig.state()["live"] == OLD_SHA
    assert rig.run("deploy.sh", "--resume").returncode == 0
    assert rig.run("deploy.sh", "--pause").returncode == 0
    assert "NOT DEPLOYING" not in rig.log()


def test_verified_deploy_prunes_the_cache_and_then_trims(rig: Rig) -> None:
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    assert _reclaims(rig) == [PRUNE, TRIM]
    calls = rig.calls()
    # Only once the new version is live and old images are pruned.
    assert calls.index(_reclaims(rig)[0]) > next(
        i for i, c in enumerate(calls) if c.endswith("image prune -f")
    )
    assert "815 MiB (854630400 bytes) trimmed" in rig.log()
    assert "WARNING" not in rig.log()


def test_build_cache_budget_is_a_setting(rig: Rig) -> None:
    result = rig.run("deploy.sh", rig.c2, NOUS_BUILD_CACHE_KEEP="3gb")
    assert result.returncode == 0, rig.log()
    assert _reclaims(rig)[0].endswith("--max-used-space 3gb")


def test_dry_run_and_failed_deploy_reclaim_nothing(rig: Rig) -> None:
    assert rig.run("deploy.sh", "--dry-run", rig.c2).returncode == 0, rig.log()
    rig.update(crash_sha=rig.c2)
    assert rig.run("deploy.sh", rig.c2).returncode == 1
    assert _reclaims(rig) == []


def test_failed_reclaim_only_warns(rig: Rig) -> None:
    rig.update(fail_cache_prune=True, fail_trim=True)
    assert rig.run("deploy.sh", rig.c2).returncode == 0, rig.log()
    state = rig.state()
    assert state["live"] == rig.c2
    assert rig.read_state("deployed_sha") == rig.c2
    assert [s["state"] for s in state["statuses"]] == ["pending", "success"]
    assert "WARNING: could not prune the build cache (exit 1)" in rig.log()
    assert "WARNING: could not trim the VM disk (exit 1)" in rig.log()


def test_hung_trim_is_stopped(rig: Rig) -> None:
    rig.update(trim_seconds=60)
    started = time.monotonic()
    # 2 s, not less: the same limit covers the stubbed cache prune.
    result = rig.run("deploy.sh", rig.c2, NOUS_RECLAIM_TIMEOUT="2")
    assert result.returncode == 0, rig.log()
    assert time.monotonic() - started < 50
    assert "WARNING: could not trim the VM disk (exit 124)" in rig.log()
    assert not (rig.root / "state" / "lock").exists()


def _alive(pid: int) -> bool:
    """Whether the process still runs; a zombie waiting for init does not."""
    try:
        os.kill(pid, 0)
        if sys.platform == "darwin":
            return True
        stat_line = Path(f"/proc/{pid}/stat").read_text()
    except (ProcessLookupError, FileNotFoundError):
        return False
    return stat_line.rsplit(")", 1)[1].split()[0] != "Z"


def test_hung_cache_prune_is_killed_with_its_children(rig: Rig) -> None:
    rig.update(hang_cache_prune=True)
    # Long enough for the stub to start its child on a slow machine.
    result = rig.run("deploy.sh", rig.c2, NOUS_RECLAIM_TIMEOUT="10")
    pids = [int(p) for p in Path(f"{rig.calls_file}.hung").read_text().split()]
    assert len(pids) == 2
    try:
        deadline = time.monotonic() + 5
        while any(_alive(p) for p in pids) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert [p for p in pids if _alive(p)] == []
    finally:
        for pid in pids:
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)
    assert result.returncode == 0, rig.log()
    assert "WARNING: could not prune the build cache (exit 124)" in rig.log()
    assert TRIM in rig.calls()  # the trim still ran
    assert rig.read_state("deployed_sha") == rig.c2
    assert [s["state"] for s in rig.state()["statuses"]] == ["pending", "success"]


@pytest.mark.parametrize("limit", ["300s", "5m", "08", "abc", "-1", "1.5"])
def test_bad_reclaim_timeout_only_warns(rig: Rig, limit: str) -> None:
    result = rig.run("deploy.sh", rig.c2, NOUS_RECLAIM_TIMEOUT=limit)
    assert result.returncode == 0, rig.log()
    assert _reclaims(rig) == []
    assert f"the time limit '{limit}' is not a whole number of seconds" in rig.log()
    assert "WARNING: could not prune the build cache (exit 2)" in rig.log()
    assert "WARNING: could not trim the VM disk (exit 2)" in rig.log()
    # The success status is not replaced by one about a bookkeeping error.
    statuses = rig.state()["statuses"]
    assert [s["state"] for s in statuses] == ["pending", "success"]
    assert "bookkeeping" not in statuses[-1]["description"]


@pytest.mark.parametrize(
    ("context", "profile"),
    [("colima", "default"), ("colima-other", "other"), ("desktop-linux", None)],
)
def test_trim_uses_the_colima_profile_of_the_context(
    rig: Rig, context: str, profile: str | None
) -> None:
    result = rig.run("deploy.sh", rig.c2, NOUS_DOCKER_CONTEXT=context)
    assert result.returncode == 0, rig.log()
    trims = [c for c in rig.calls() if c.startswith("colima ")]
    if profile is None:
        assert trims == []
        assert "desktop-linux is not a Colima context" in rig.log()
    else:
        assert [c.split()[1:4] for c in trims] == [["ssh", "-p", profile]]
    assert "WARNING" not in rig.log()


def test_two_sha_images_are_kept_by_default(rig: Rig) -> None:
    for sha in (rig.c1, rig.c2, rig.c3):
        assert rig.run("deploy.sh", sha).returncode == 0, rig.log()
    images = rig.state()["images"]
    assert {t for t in images if len(t.rsplit(":", 1)[1]) == 40} == {
        f"{IMAGE}:{rig.c2}",
        f"{IMAGE}:{rig.c3}",
    }
    # Still a full rollback pair.
    assert images[f"{IMAGE}:local"] == rig.c3
    assert images[f"{IMAGE}:previous"] == rig.c2
    assert rig.run("deploy.sh", "--rollback").returncode == 0, rig.log()
    assert rig.state()["live"] == rig.c2


# --- Recovery under the existing deploy lock ---------------------------------


def _record_release(rig: Rig, sha: str) -> None:
    digest = hashlib.sha256((rig.root / ".env.nous-home").read_bytes()).hexdigest()
    rig.write_state("verified_release", f"{sha} {digest}")


def _live_stack(rig: Rig) -> None:
    _git(rig.tmp, "clone", str(rig.origin), str(rig.root / "release"))
    _git(rig.root / "release", "switch", "--detach", rig.c2)
    rig.write_state("deployed_sha", rig.c2)
    _record_release(rig, rig.c2)
    rig.update(live=rig.c2, images={f"{IMAGE}:local": rig.c2}, green=rig.c2)


def _backend_row(health: str, state: str = "running") -> dict[str, str]:
    return {"Service": "backend", "ID": "cid", "State": state, "Health": health}


# Mutation checks: monitor.py:196,214,216,249 (confirmation, cooldown, late pause, alert),
# deploy.sh:323-324 (backup, pause and install checks after taking the lock).
# python -m pytest --confcutdir=tests/unit/scripts -q \
#   tests/unit/scripts/test_nous_home_deployer.py -k recovery
def test_recovery_cooldown_and_confirmation(rig: Rig) -> None:
    _live_stack(rig)
    rig.update(gh_down=True, rows=[_backend_row("unhealthy")])
    for _ in range(2):
        assert rig.run("poll.sh").returncode == 0
    assert sum(c.endswith(" restart cid") for c in rig.calls()) == 1
    assert rig.calls().count("notify backend restart requested") == 1
    assert 'nous_home_service_healthy{service="backend"} 0' in rig.read_state(
        "nous_home.prom"
    )
    rig.update(rows=[_backend_row("healthy")])
    for _ in range(2):
        assert rig.run("poll.sh").returncode == 0
    assert rig.calls().count("notify backend healthy again") == 1
    assert 'nous_home_service_healthy{service="backend"} 1' in rig.read_state(
        "nous_home.prom"
    )
    assert not rig.state()["statuses"]


def test_recovery_uses_verified_release_with_role_overlay(rig: Rig) -> None:
    sha = _commit_app_role_overlay(rig)
    _live_stack(rig)
    rig.write_state("deployed_sha", sha)
    (rig.root / ".env.nous-home").write_text(APP_ROLE_ENV)
    _record_release(rig, sha)
    rig.update(rows=[], images={f"{IMAGE}:local": sha}, green=sha)
    assert rig.run("poll.sh").returncode == 0
    assert len(_ups(rig)) == 1, rig.log()
    assert APP_ROLE_NAME in _ups(rig)[0]
    assert _ups(rig)[0].endswith(
        "up -d --no-deps --no-build --pull never --no-recreate backend"
    )
    assert rig.state()["up_heads"] == [sha]
    assert APP_DB_SECRET not in rig.log() + rig.read_state("nous_home.prom")
    assert not rig.state()["statuses"]


@pytest.mark.parametrize(
    "reason",
    ["wrong_sha", "ps_error", "starting", "stopped", "paused", "installing", "backup"],
)
def test_recovery_skips_unsafe_repairs(rig: Rig, reason: str) -> None:
    _live_stack(rig)
    rig.update(rows=[])
    if reason == "wrong_sha":
        rig.update(images={f"{IMAGE}:local": rig.c3})
    elif reason == "ps_error":
        rig.update(fail_monitor_ps=True)
    elif reason == "starting":
        rig.update(rows=[_backend_row("starting")])
    elif reason == "stopped":
        rig.update(rows=[_backend_row("", "exited")])
    elif reason == "backup":
        rig.write_state("backing-up", str(rig.fake_script("backup.sh")))
    else:
        rig.write_state(reason, "maintenance")
    result = rig.run("deploy.sh", "--recover")
    assert result.returncode == {"backup": 75, "ps_error": 1}.get(reason, 0)
    if reason in ("paused", "installing", "backup"):
        assert not any(c.startswith("docker") for c in rig.calls())
    assert not _ups(rig)
    assert not any(" restart " in c for c in rig.calls() if c.startswith("docker"))
    assert not rig.state()["statuses"]


def test_recovery_failure_does_not_block_green_fix(rig: Rig) -> None:
    _live_stack(rig)
    rig.update(fail_monitor_ps=True, green=rig.c3)
    assert rig.run("poll.sh").returncode == 0
    assert rig.state()["live"] == rig.c3
    assert rig.read_state(f"failures/{rig.c3}") == ""
    assert 'nous_home_deploys_total{result="success"} 1' in rig.read_state(
        "nous_home.prom"
    )
    assert f"notify Deploy {rig.c3[:12]} success" in rig.calls()


def test_recovery_honors_pause_during_inspection(rig: Rig) -> None:
    _live_stack(rig)
    rig.update(rows=[_backend_row("unhealthy")], pause_during_ps=True)
    assert rig.run("poll.sh").returncode == 0
    assert not any(c.endswith(" restart cid") for c in rig.calls())


@pytest.mark.parametrize("missing", [True, False])
def test_recovery_requires_existing_volume(rig: Rig, missing: bool) -> None:
    _live_stack(rig)
    rig.update(
        rows=[],
        config={
            "services": {
                "minio-init": {},
                "redis": {"volumes": [{"type": "volume", "source": "redis_data"}]},
            },
            "volumes": {"redis_data": {"name": "nous-home_redis_data"}},
        },
        missing_volume=missing,
    )
    assert rig.run("poll.sh").returncode == 0
    assert any(c.endswith(" volume inspect nous-home_redis_data") for c in rig.calls())
    if missing:
        assert not _ups(rig)
        assert "notify redis recreate failed" in rig.calls()
    else:
        assert len(_ups(rig)) == 1
        assert " -f - up " in _ups(rig)[0] and _ups(rig)[0].endswith(" redis")


def test_recovery_skips_one_off_container(rig: Rig) -> None:
    _live_stack(rig)
    one_off = {**_backend_row("unhealthy"), "Labels": "com.docker.compose.oneoff=True"}
    rig.update(rows=[one_off])
    assert rig.run("poll.sh").returncode == 0
    assert len(_ups(rig)) == 1
    assert not any(c.endswith(" restart cid") for c in rig.calls())


def test_recovery_check_failure_notified_once(rig: Rig) -> None:
    _live_stack(rig)
    rig.update(fail_monitor_ps=True)
    for _ in range(2):
        assert rig.run("poll.sh").returncode == 0
    assert rig.calls().count("notify Could not check Compose services") == 1
    assert "nous_home_check_last_success 0" in rig.read_state("nous_home.prom")
    rig.update(fail_monitor_ps=False)
    assert rig.run("poll.sh").returncode == 0
    assert "notify Compose checks resumed" in rig.calls()


def test_reporting_failure_preserves_release(rig: Rig) -> None:
    rig.write_state("nous_home.prom", "invalid")
    assert rig.run("deploy.sh", rig.c2).returncode == 0
    assert rig.read_state("deployed_sha") == rig.c2
    assert "WARNING: deploy reporting failed" in rig.log()
    assert not (rig.root / "state" / "lock").exists()


def test_recovery_protects_store_volumes_even_for_app_repairs(rig: Rig) -> None:
    _live_stack(rig)
    rig.update(
        rows=[],
        config={
            "services": {
                "postgres": {
                    "volumes": [{"type": "volume", "source": "postgres_data"}]
                },
                "backend": {"image": f"{IMAGE}:local", "depends_on": {"postgres": {}}},
            },
            "volumes": {"postgres_data": {"name": "nous-home_postgres_data"}},
        },
        missing_volume=True,
    )
    assert rig.run("poll.sh").returncode == 0
    assert len(_ups(rig)) == 1 and _ups(rig)[0].endswith(" backend")
    assert rig.state()["overlay"]["volumes"] == {
        "postgres_data": {"name": "nous-home_postgres_data", "external": True}
    }


def test_recovery_blocks_staged_configuration(rig: Rig) -> None:
    sha = _commit_app_role_overlay(rig)
    _live_stack(rig)
    rig.write_state("deployed_sha", sha)
    _record_release(rig, sha)
    (rig.root / ".env.nous-home").write_text(APP_ROLE_ENV)
    rig.update(rows=[], images={f"{IMAGE}:local": sha}, green=sha)
    assert rig.run("poll.sh").returncode == 0
    assert not _ups(rig)
    assert "notify backend recreate failed" in rig.calls()


def test_recovery_reports_dirty_clone_then_resumes(rig: Rig) -> None:
    _live_stack(rig)
    assert rig.run("poll.sh").returncode == 0
    tracked = rig.root / "release" / "README.md"
    original = tracked.read_text()
    tracked.write_text("do not overwrite")
    before = len(rig.calls())
    for _ in range(2):
        assert rig.run("poll.sh").returncode == 0
    assert not any(c.startswith("docker") for c in rig.calls()[before:])
    assert rig.calls().count("notify Could not check Compose services") == 1
    assert "nous_home_check_last_success 0" in rig.read_state("nous_home.prom")
    tracked.write_text(original)
    assert rig.run("poll.sh").returncode == 0
    assert "notify Compose checks resumed" in rig.calls()


@pytest.mark.parametrize("owned", [True, False])
def test_recovery_resumes_only_its_own_created_container(rig: Rig, owned: bool) -> None:
    _live_stack(rig)
    row = _backend_row("", "created")
    if owned:
        row["Labels"] = f"io.goodwiinz.recovered={rig.c2}"
    rig.update(rows=[row])
    assert rig.run("poll.sh").returncode == 0
    assert len(_ups(rig)) == int(owned)


@pytest.mark.parametrize("confirmed", [True, False])
def test_recovery_repairs_stale_deployment_record_only_after_confirmation(
    rig: Rig, confirmed: bool
) -> None:
    _live_stack(rig)
    rig.write_state("deployed_sha", rig.c1)
    rig.update(live=rig.c2 if confirmed else rig.c1)
    assert rig.run("deploy.sh", "--recover").returncode == (0 if confirmed else 1)
    assert rig.read_state("deployed_sha") == (rig.c2 if confirmed else rig.c1)
    assert _git(rig.root / "release", "rev-parse", "HEAD") == rig.c2


def test_recovery_times_attempts_and_completion_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers = runpy.run_path(str(DEPLOYER / "monitor.py"))
    recover = helpers["recover"]
    metrics = helpers["Metrics"](tmp_path)
    rows = [
        _backend_row("unhealthy"),
        {**_backend_row("unhealthy"), "Service": "celery-worker", "ID": "worker"},
    ]
    now = 1000

    def docker(cmd: list[str]) -> str:
        nonlocal now
        if "config" in cmd:
            return json.dumps({"services": {"backend": {}, "celery-worker": {}}})
        if "ps" in cmd:
            return "\n".join(map(json.dumps, rows))
        assert "restart" in cmd
        now += 30
        return ""

    monkeypatch.setitem(recover.__globals__, "run", docker)
    monkeypatch.setitem(recover.__globals__, "notify", lambda _: None)
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: now)
        recover(metrics, OLD_SHA, IMAGE, "fixture")
    prefix = "nous_home_repair_last_timestamp_seconds"
    assert metrics.values[prefix + '{service="backend"}'] == 1000
    assert metrics.values[prefix + '{service="celery-worker"}'] == 1030
    assert metrics.values["nous_home_check_last_timestamp_seconds"] == 1060
