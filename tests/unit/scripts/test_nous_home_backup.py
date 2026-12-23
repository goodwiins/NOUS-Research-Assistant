"""Behaviour tests for deployment/nous-home/backup.sh.

Stub versions of docker, restic, launchctl and ps come first on PATH. The
docker stub models the three stores and whether Neo4j is up, and like the real
one it refuses to dump a running Neo4j. Everything else (python3, shasum, df,
find) is real. The ps stub is the one the deployer tests use.

Mutation checks (docs/engineering/testing.md). Each of these edits made the
named tests fail, and they passed again once it was undone:

- on_exit does not call start_neo4j:
  test_neo4j_is_started_again_after_a_signal,
  test_a_signal_during_the_stop_finishes_it_before_the_start
- dump_neo4j returns before start_neo4j, and on_exit does not call it:
  test_a_failed_neo4j_dump_starts_neo4j_again
- start_neo4j does not finish a stop that is under way:
  test_a_signal_during_the_stop_finishes_it_before_the_start
- remove_helper does not remove the container:
  test_neo4j_is_started_again_after_a_signal
- is_snapshot_name accepts every name, or is not anchored at the end; or both
  symlink checks are gone:
  test_pruning_only_touches_exact_snapshot_directories
- no --keep-within, or only one tag in restic_forget: test_offbox_push
- either NO_PRUNE test is gone: test_no_prune_keeps_everything
- main calls fail when copy_objects fails, keeps a bad neo4j.dump, or does not
  set rc=4: test_an_object_failure_keeps_the_other_stores,
  test_a_failed_neo4j_dump_starts_neo4j_again
- prune_snapshots counts all snapshots, or all incomplete ones, as one kind:
  test_full_and_incomplete_snapshots_are_pruned_apart
- push_offbox always uses the tag nous-home, or adds no lacks-* tag:
  test_an_incomplete_snapshot_is_pushed_under_its_own_tag
- stop_child always waits 2 s, hand_over keeps the first marker, take_marker
  ignores the push marker, or run_restic's sed dies of the signal:
  test_a_push_blocks_backups_only_and_restic_may_clean_up
- poll.sh looks for the pause first, recover_neo4j does not remove a leftover
  dump, or start_neo4j waits for health in a --start-neo4j run:
  test_poll_starts_neo4j_after_a_killed_backup
- a --start-neo4j run takes no marker:
  test_recovery_stays_out_of_a_running_backup_or_deploy
- remove_leftover_dumps does not compare the name:
  test_recovery_removes_only_our_own_dump_container
- take_marker does not wait for a deploy, or drops its marker while it waits:
  test_a_backup_waits_for_a_running_deploy,
  test_a_waiting_backup_holds_its_marker_until_a_signal
- a --start-neo4j run waits for a deploy:
  test_recovery_stays_out_of_a_running_backup_or_deploy
- dump_neo4j returns 1 when start_neo4j or the second count fails, or does not
  set NEO4J_ALERT: test_a_good_dump_survives_trouble_with_the_restart
- main ignores a failed recovery: test_skip_neo4j_reports_a_failed_recovery
- claim_marker does not compare the marker with the stale pid, or
  take_marker moves the marker aside to look at it:
  test_two_backups_never_clear_the_same_stale_marker
- write_state (lib.sh) joins its steps with newlines instead of &&:
  test_neo4j_is_not_stopped_without_its_recovery_file
- hand_over ignores a failed write: test_no_push_without_its_marker

Focused command, with a name from the list:
  pytest -q tests/unit/scripts/test_nous_home_backup.py -k <test name>
Guards, as backup.sh lines on 2026-12-22 (the function names outlive them):
stop_child 98, remove_helper 114, on_exit 132, claim_marker 166,
take_marker 186, wait_for_deploy 213, hand_over 229, is_snapshot_name 240,
prune_snapshots 274, start_neo4j 437, remove_leftover_dumps 473, recover_neo4j
489, dump_neo4j 524, run_restic 675, restic_forget 703, push_offbox 717, main
759. Others: lib.sh:81 (write_state), poll.sh:53 (the Neo4j recovery).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from test_nous_home_deployer import BASH, DEPLOYER, PS_STUB, STUB_COMMON

pytestmark = pytest.mark.unit

SHA = "a" * 40
LIVE_SECRET = "live-stack-secret"
OFFBOX_SECRET = "offbox-secret"
STAMP = re.compile(r"\d{8}T\d{6}Z")
DUMP_LABEL = "com.nous-home.backup-dump=nous-home"

HANG = r"""
import time

def hang(name):
    # Tell the test that this step has begun, then wait to be killed.
    with open(os.path.join(os.environ["NOUS_ROOT"], "hanging-" + name), "w") as fh:
        fh.write(str(os.getpid()))
    time.sleep(60)
"""

DOCKER_STUB = HANG + r"""
def step(state, name):
    # hang: the step to hang in. fail: steps that exit 1.
    if state.get("hang") == name:
        hang(name)
    return name in state.get("fail", [])

def compose(state, argv):
    while argv and argv[0] in ("-f", "--project-directory", "--env-file"):
        argv = argv[2:]
    sub, args = argv[0], argv[1:]
    if sub == "ps":
        if args[-1] == "neo4j" and "-a" not in args and state["neo4j"] != "running healthy":
            return 0
        print("cid-" + args[-1])
    elif sub == "exec" and "neo4j" in args:
        if not state["neo4j"].startswith("running"):
            return 1
        if not state["neo4j_counts"]:
            return 1
        nodes, relationships = state["neo4j_counts"].pop(0)
        print("nodes, count(r)\n%d, %d" % (nodes, relationships))
    elif sub == "exec" and "pg_dump" in args[-1]:
        sys.stdout.write("PGDMP-fake")
        sys.stdout.flush()
        if step(state, "pg_dump"):
            return 1
    elif sub == "exec":
        assert any("psql" in a for a in args) and "SELECT" in args[-1]
        documents = state["documents"].pop(0)
        rows = {"documents": documents, "chat_messages": 5, "organizations": 1}
        print(json.dumps({"alembic": ["rev2"], "public_tables": 185, "rows": rows}))
    elif sub == "run":
        assert "minio-init" in args and "--rm" in args and "--no-deps" in args
        target = args[args.index("-v") + 1].rsplit(":", 1)[0]
        listing = json.dumps([[k, len(v)] for k, v in state["objects"].items()] or None)
        print(listing)
        if step(state, "objects"):
            return 1
        for key, body in state["objects"].items():
            if key.endswith("/") or key in state.get("lost_objects", []):
                continue
            path = os.path.join(target, key)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(body)
        print(listing)
    elif sub == "stop":
        assert args[-1] == "neo4j"
        # stopping: like the daemon, finish the stop even if the client dies.
        state["stopping"] = True
        save(state)
        if state.pop("hang_stop", False):
            save(state)
            hang("stop")
        state["neo4j"], state["stopping"] = "exited", False
        if step(state, "stop"):
            save(state)
            return 1
    elif sub == "start":
        assert args == ["neo4j"]
        if step(state, "start"):
            return 1
        start(state)
    else:
        raise AssertionError("unexpected compose " + sub)
    save(state)
    return 0

def start(state):
    # A start while a stop is under way returns 0 and does nothing. The
    # container still reads as running, and goes down a moment later.
    if state.get("stopping"):
        state["lost_start"] = True
    # Neo4j cannot open its store while a dump container still holds it.
    elif any(n.startswith("nous-home-backup-neo4j-") for n in state["containers"]):
        state["neo4j"] = "exited"
    else:
        state["neo4j"] = state.get("after_start", "running healthy")
    save(state)

def main(argv):
    record("docker", argv)
    assert argv[0] == "--context"
    argv = argv[2:]
    state = load()
    if argv[0] == "compose":
        return compose(state, argv[1:])
    if argv[0] == "ps":
        if step(state, "docker_ps"):
            return 1
        wanted = argv[argv.index("--filter") + 1]
        if wanted == "id=cid-neo4j" and state["neo4j"] != "gone":
            print(state["neo4j"].split()[0])
        for name, label in state["containers"].items():
            if wanted == "label=" + label:
                print(name)
        return 0
    if argv[0] == "inspect":
        fmt = argv[argv.index("--format") + 1]
        if ".State.Status" in fmt:
            print(state["neo4j"])
        elif "com.docker.compose.project" in fmt:
            print("nous-home")
        elif ".Mounts" in fmt:
            print("nous-home_neo4j_data")
        elif fmt == "{{.Image}}":
            print("sha256:neo4j")
        return 0
    if argv[0] == "run":
        if state["neo4j"].startswith("running") or state.get("stopping"):
            sys.stderr.write("The database is in use\n")
            return 1
        name = argv[argv.index("--name") + 1]
        state["containers"][name] = argv[argv.index("--label") + 1]
        save(state)
        sys.stdout.write("DZV1-fake")
        sys.stdout.flush()
        sys.stderr.write("Files: 1/2\n")
        sys.stderr.write("dump started on the local volume\n")
        sys.stderr.flush()
        failed = step(state, "neo4j_dump")
        if failed:
            sys.stderr.write("dump stream interrupted\n")
        del state["containers"][name]  # --rm
        save(state)
        return 1 if failed else 0
    if argv[0] == "start":
        if step(state, "docker_start"):
            return 1
        start(state)
        return 0
    if argv[:2] == ["rm", "-f"]:
        state["containers"].pop(argv[2], None)
        save(state)
        return 0
    raise AssertionError("unexpected docker " + argv[0])

sys.exit(main(sys.argv[1:]))
"""

RESTIC_STUB = HANG + r"""
import signal

argv = sys.argv[1:]
record("restic", argv)
state = load()
state["restic_env"] = {k: os.environ.get(k) for k in ("RESTIC_REPOSITORY", "AWS_SECRET_ACCESS_KEY")}
save(state)
if argv[0] == state.get("restic_hang"):
    def stop(signum, frame):
        # Like restic: report, then take a while to remove the lock.
        sys.stderr.write("signal received, cleaning up\n")
        sys.stderr.flush()
        time.sleep(3)
        sys.stderr.write("cleaned up\n")
        sys.stderr.flush()
        open(os.path.join(os.environ["NOUS_ROOT"], "restic-unlocked"), "w").close()
        sys.exit(130)
    signal.signal(signal.SIGTERM, stop)
    hang("restic")
if argv[0] in state.get("restic_fail", []):
    sys.stderr.write("Fatal: https://user:%s@backup.example refused\n" % os.environ["AWS_SECRET_ACCESS_KEY"])
    sys.exit(1)
"""


class Rig:
    """A fake Mac mini with a live stack, as seen by backup.sh."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        stubs = {
            "docker": DOCKER_STUB,
            "restic": RESTIC_STUB,
            "launchctl": 'record("launchctl", sys.argv[1:])\n',
            "ps": PS_STUB,
        }
        for name, body in stubs.items():
            path = bin_dir / name
            path.write_text("#!/usr/bin/env python3\n" + STUB_COMMON + body)
            path.chmod(0o755)
        self.calls_file = tmp / "calls.log"
        self.calls_file.touch()
        self.state_file = tmp / "stub-state.json"
        self.root = tmp / "nous"
        (self.root / "state").mkdir(parents=True)
        (self.root / "state" / "deployed_sha").write_text(SHA + "\n")
        self.live_env = self.root / ".env.nous-home"
        self.live_env.write_text(f"NEO4J_PASSWORD={LIVE_SECRET}\n")
        self.nightly = self.root / "backups" / "nightly"
        self.save(
            {
                "neo4j": "running healthy",
                "containers": {},
                "neo4j_counts": [[7, 3], [8, 3]],
                "documents": [10, 11],
                "objects": {
                    "org 1/it's.pdf": "hello",
                    "org1/SHA256SUMS": "not ours",
                    "folder/": "",
                },
            }
        )
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp),
            "NOUS_ROOT": str(self.root),
            "NOUS_HEALTH_TIMEOUT": "1",
            "NOUS_HEALTH_INTERVAL": "0.1",
            "NOUS_BACKUP_MIN_FREE_MB": "1",
            "NOUS_BACKUP_BUSY_WAIT": "0",
            "NOUS_BACKUP_DEPLOY_WAIT": "0",
            "STUB_STATE": str(self.state_file),
            "STUB_CALLS": str(self.calls_file),
        }
        self.procs: list[subprocess.Popen[bytes]] = []

    def save(self, state: dict[str, Any]) -> None:
        self.state_file.write_text(json.dumps(state))

    def state(self) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.state_file.read_text())
        return data

    def update(self, **changes: object) -> None:
        self.save({**self.state(), **changes})

    def run(
        self, *args: str, script: str = "backup.sh", **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, str(DEPLOYER / script), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def start_and_hang(self, step: str) -> subprocess.Popen[bytes]:
        """Start backup.sh and return once `step` hangs or is in the log."""
        proc = subprocess.Popen(
            [BASH, str(DEPLOYER / "backup.sh")],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.procs.append(proc)
        deadline = time.monotonic() + 20
        while not (self.hanging(step) or f" {step} " in self.log()):
            assert proc.poll() is None, self.log()
            assert time.monotonic() < deadline, self.log()
            time.sleep(0.05)
        return proc

    def hanging(self, step: str) -> int:
        """The pid of the stub that hangs in `step`, or 0."""
        path = self.root / f"hanging-{step}"
        return int(path.read_text() or 0) if path.exists() else 0

    def signal_during(self, step: str, sig: signal.Signals) -> int:
        """Start backup.sh, signal it once `step` hangs, return its exit code."""
        proc = self.start_and_hang(step)
        proc.send_signal(sig)
        return proc.wait(timeout=20)

    def fake_script(self, name: str, seconds: float = 60) -> int:
        """A live process that looks like a running deploy.sh or backup.sh."""
        script = self.tmp / "fake" / name
        script.parent.mkdir(exist_ok=True)
        script.write_text(f"#!/bin/bash\nsleep {seconds} &\nwait\n")
        proc = subprocess.Popen([BASH, str(script)], start_new_session=True)
        self.procs.append(proc)
        return proc.pid

    def old_snapshot(self, name: str, full: bool = True) -> Path:
        path = self.nightly / name
        path.mkdir(parents=True)
        (path / "postgres.dump").write_text("x")
        if full:
            (path / "neo4j.dump").write_text("x")
            (path / "objects").mkdir()
        return path

    def stopped_neo4j(self) -> Path:
        """Neo4j as a killed backup.sh leaves it. Returns the state file."""
        path = self.root / "state" / "backup-stopped-neo4j"
        path.write_text("cid-neo4j\n")
        self.update(neo4j="exited")
        return path

    def offbox(self, extra: str = "", mode: int = 0o600) -> None:
        password = self.root / "restic-password"
        password.write_text("pw\n")
        path = self.root / ".env.backup"
        path.write_text(
            "RESTIC_REPOSITORY=s3:backup.example/nous\n"
            f"RESTIC_PASSWORD_FILE={password}\n"
            f"AWS_SECRET_ACCESS_KEY={OFFBOX_SECRET}\n{extra}"
        )
        path.chmod(mode)

    def calls(self, prefix: str = "") -> list[str]:
        lines = self.calls_file.read_text().splitlines()
        return [line for line in lines if line.startswith(prefix)]

    def index(self, text: str) -> int:
        """The position of the first recorded call that contains `text`."""
        return next(i for i, c in enumerate(self.calls()) if text in c)

    def log(self) -> str:
        path = self.root / "logs" / "deployer.log"
        return path.read_text() if path.exists() else ""

    def names(self) -> list[str]:
        if not self.nightly.exists():
            return []
        return sorted(p.name for p in self.nightly.iterdir())

    def snapshot(self) -> Path:
        """The only entry in the nightly directory, which must be complete."""
        (name,) = self.names()
        assert STAMP.fullmatch(name)
        return self.nightly / name

    def state_file_text(self, name: str) -> str:
        path = self.root / "state" / name
        return path.read_text().strip() if path.exists() else ""


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    rig = Rig(tmp_path)
    yield rig
    for proc in rig.procs:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # already gone (macOS says EPERM for a zombie group)
        proc.wait(timeout=10)


def _assert_neo4j_up_and_clean(rig: Rig) -> None:
    assert rig.state()["neo4j"] == "running healthy", rig.log()
    assert "lost_start" not in rig.state(), "Neo4j goes down after the start"
    assert not (rig.root / "state" / "backup-stopped-neo4j").exists()
    assert not (rig.root / "state" / "backing-up").exists()
    assert not any(" up " in c for c in rig.calls("docker"))


def _assert_incomplete(rig: Rig, *missing: str) -> dict[str, Any]:
    """The one snapshot lacks exactly the `missing` stores and says so."""
    snapshot = rig.snapshot()
    manifest: dict[str, Any] = json.loads((snapshot / "manifest.json").read_text())
    assert (snapshot / "postgres.dump").exists()
    assert manifest["postgres"]["public_tables"] == 185
    for store, name in (("objects", "objects"), ("neo4j", "neo4j.dump")):
        assert (manifest[store] is None) == (store in missing)
        assert (snapshot / name).exists() == (store not in missing)
    sums = (snapshot / "SHA256SUMS").read_text()
    assert ("neo4j.dump" in sums) == ("neo4j" not in missing)
    assert ("./objects/" in sums) == ("objects" not in missing)
    assert rig.state_file_text("last_backup") == ""
    assert rig.state_file_text("last_incomplete_backup") == snapshot.name
    return manifest


# --- a whole snapshot ------------------------------------------------------


def test_full_snapshot(rig: Rig) -> None:
    result = rig.run()
    assert result.returncode == 0, rig.log()
    snapshot = rig.snapshot()
    stamp = snapshot.name

    manifest = json.loads((snapshot / "manifest.json").read_text())
    created = manifest.pop("created_at")
    assert re.sub("[-:]", "", created) == stamp
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", created)
    assert manifest == {
        "version": 1,
        "git_sha": SHA,
        "postgres": {
            "alembic": ["rev2"],
            "public_tables": 185,
            "rows": {
                "documents": [10, 11],
                "chat_messages": [5, 5],
                "organizations": [1, 1],
            },
        },
        "neo4j": {"nodes": [7, 8], "relationships": [3, 3]},
        "objects": {"count": 2, "bytes": 13},
    }
    assert (snapshot / "postgres.dump").read_text() == "PGDMP-fake"
    assert (snapshot / "neo4j.dump").read_text() == "DZV1-fake"

    files = {
        str(p.relative_to(snapshot)): p for p in snapshot.rglob("*") if p.is_file()
    }
    sums = {}
    for line in (snapshot / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        sums[os.path.normpath(name)] = digest
    assert sums == {
        name: hashlib.sha256(path.read_bytes()).hexdigest()
        for name, path in files.items()
        if name != "SHA256SUMS"
    }
    assert set(sums) == {
        "postgres.dump",
        "neo4j.dump",
        "manifest.json",
        "objects/org 1/it's.pdf",
        "objects/org1/SHA256SUMS",
    }
    for path in [snapshot, *snapshot.rglob("*")]:
        expected = 0o700 if path.is_dir() else 0o600
        assert stat.S_IMODE(path.stat().st_mode) == expected, path

    assert rig.state_file_text("last_backup") == stamp
    assert rig.state_file_text("last_incomplete_backup") == ""
    assert "2 files, 13 bytes" in rig.log()
    _assert_neo4j_up_and_clean(rig)
    assert rig.calls("launchctl") == []


def test_neo4j_goes_down_last_and_only_around_its_dump(rig: Rig) -> None:
    assert rig.run().returncode == 0, rig.log()
    order = [
        rig.index(text)
        for text in (
            "pg_dump",
            "minio-init",
            " stop -t 120 neo4j",
            "database dump neo4j",
            " start neo4j",
        )
    ]
    assert order == sorted(order)
    dump = rig.calls()[order[3]]
    assert "--user neo4j:neo4j" in dump
    assert "--network none" in dump
    assert "-v nous-home_neo4j_data:/data" in dump


def test_skip_neo4j_never_touches_it(rig: Rig) -> None:
    assert rig.run("--skip-neo4j").returncode == 0, rig.log()
    _assert_incomplete(rig, "neo4j")
    assert "INCOMPLETE" not in rig.log()
    assert not any("neo4j" in c.split() for c in rig.calls("docker"))
    assert rig.calls("docker --context colima-nous-home run") == []


def test_an_empty_bucket_is_a_valid_backup(rig: Rig) -> None:
    rig.update(objects={})
    assert rig.run().returncode == 0, rig.log()
    manifest = json.loads((rig.snapshot() / "manifest.json").read_text())
    assert manifest["objects"] == {"count": 0, "bytes": 0}


def test_usage(rig: Rig) -> None:
    assert rig.run("--nope").returncode == 2
    assert rig.run("--skip-neo4j", "extra").returncode == 2
    assert rig.run("--start-neo4j", "--no-prune").returncode == 2
    assert rig.calls() == []


# --- failures and signals --------------------------------------------------


def test_a_failed_neo4j_dump_starts_neo4j_again(rig: Rig) -> None:
    rig.update(fail=["neo4j_dump"])
    assert rig.run().returncode == 4
    _assert_neo4j_up_and_clean(rig)
    _assert_incomplete(rig, "neo4j")
    assert rig.log().count("dump started on the local volume") == 1
    assert "dump stream interrupted" in rig.log()
    assert "Files: 1/2" not in rig.log()
    assert "the Neo4j dump failed" in rig.log()
    assert "INCOMPLETE; missing: neo4j\n" in rig.log()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_neo4j_is_started_again_after_a_signal(rig: Rig, sig: signal.Signals) -> None:
    rig.update(hang="neo4j_dump")
    assert rig.signal_during("neo4j_dump", sig) == 1
    assert rig.log().count("dump started on the local volume") == 1
    assert "Files: 1/2" not in rig.log()
    _assert_neo4j_up_and_clean(rig)
    assert rig.names() == []
    # The dump container must be gone before Neo4j can open its store.
    assert rig.index(" rm -f nous-home-backup-neo4j-") < rig.index(" start neo4j")


def test_a_signal_during_the_stop_finishes_it_before_the_start(rig: Rig) -> None:
    rig.update(hang_stop=True)
    assert rig.signal_during("stop", signal.SIGTERM) == 1
    _assert_neo4j_up_and_clean(rig)


def test_a_failed_stop_still_starts_neo4j(rig: Rig) -> None:
    rig.update(fail=["stop"])
    assert rig.run().returncode == 4
    _assert_neo4j_up_and_clean(rig)
    _assert_incomplete(rig, "neo4j")


def test_neo4j_is_not_stopped_without_its_recovery_file(rig: Rig) -> None:
    # A full disk, for example. With an empty file, nothing could start Neo4j
    # again after a crash.
    path = rig.root / "state" / "backup-stopped-neo4j"
    (path.parent / f"{path.name}.tmp").mkdir()
    # mv would move that directory into place without an error.
    assert rig.run().returncode == 4, rig.log()
    _assert_incomplete(rig, "neo4j")
    assert not path.exists()
    assert not any(" stop -t " in c for c in rig.calls("docker"))
    assert rig.state()["neo4j"] == "running healthy"


def test_docker_start_is_the_fallback_for_compose_start(rig: Rig) -> None:
    rig.update(fail=["start"])
    assert rig.run().returncode == 0, rig.log()
    _assert_neo4j_up_and_clean(rig)
    assert any(c.endswith(" start cid-neo4j") for c in rig.calls())


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"after_start": "running unhealthy"}, "Neo4j was started but is not healthy"),
        ({"fail": ["start", "docker_start"]}, "Neo4j is still down"),
        ({"neo4j_counts": [[7, 3]]}, "Neo4j is up again but does not answer a query"),
    ],
)
def test_a_good_dump_survives_trouble_with_the_restart(
    rig: Rig, changes: dict[str, Any], message: str
) -> None:
    rig.offbox()
    rig.update(**changes)
    assert rig.run().returncode == 4, rig.log()
    snapshot = rig.snapshot()
    assert (snapshot / "neo4j.dump").read_text() == "DZV1-fake"
    manifest = json.loads((snapshot / "manifest.json").read_text())
    assert manifest["neo4j"] == {"nodes": [7, None], "relationships": [3, None]}
    assert f"CRITICAL: {message}" in rig.log()
    assert "CRITICAL: Neo4j needs attention" in rig.log()
    assert "INCOMPLETE" not in rig.log()
    # It is a full snapshot in every other way.
    assert rig.state_file_text("last_backup") == snapshot.name
    assert rig.state_file_text("last_offbox_backup") == snapshot.name
    assert " --tag nous-home " in rig.calls("restic backup")[0]


def test_a_bad_dump_and_a_failed_restart_are_both_reported(rig: Rig) -> None:
    rig.update(fail=["neo4j_dump", "start", "docker_start"])
    assert rig.run().returncode == 4
    _assert_incomplete(rig, "neo4j")
    assert "INCOMPLETE; missing: neo4j\n" in rig.log()
    assert "CRITICAL: Neo4j needs attention" in rig.log()


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"fail": ["start", "docker_start"]}, 4),
        ({"after_start": "running unhealthy"}, 4),
        ({}, 0),
    ],
)
def test_skip_neo4j_reports_a_failed_recovery(
    rig: Rig, changes: dict[str, Any], code: int
) -> None:
    rig.stopped_neo4j()
    rig.update(**changes)
    assert rig.run("--skip-neo4j").returncode == code, rig.log()
    _assert_incomplete(rig, "neo4j")
    assert ("CRITICAL: Neo4j needs attention" in rig.log()) == (code == 4)


def test_neo4j_that_stays_down_is_started_by_the_next_run(rig: Rig) -> None:
    rig.update(fail=["start", "docker_start"])
    assert rig.run().returncode == 4
    assert "CRITICAL: Neo4j is still down" in rig.log()
    assert (rig.root / "state" / "backup-stopped-neo4j").exists()
    rig.update(fail=[], documents=[10, 10])
    assert rig.run("--skip-neo4j").returncode == 0, rig.log()
    _assert_neo4j_up_and_clean(rig)


def test_neo4j_that_was_already_down_is_left_alone(rig: Rig) -> None:
    rig.update(neo4j="exited")
    assert rig.run().returncode == 4
    assert rig.state()["neo4j"] == "exited"
    assert not any(" start" in c or " stop" in c for c in rig.calls())
    _assert_incomplete(rig, "neo4j")
    assert "the neo4j service is not running" in rig.log()


def test_a_postgres_failure_leaves_no_snapshot(rig: Rig) -> None:
    rig.update(fail=["pg_dump"])
    assert rig.run().returncode == 1
    assert not any(" stop " in c for c in rig.calls())
    assert rig.names() == []


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"fail": ["objects"]}, "could not copy the objects"),
        ({"lost_objects": ["org 1/it's.pdf"]}, "1 of 2 objects are missing"),
    ],
)
def test_an_object_failure_keeps_the_other_stores(
    rig: Rig, changes: dict[str, Any], message: str
) -> None:
    rig.update(**changes)
    assert rig.run().returncode == 4
    manifest = _assert_incomplete(rig, "objects")
    assert manifest["neo4j"] == {"nodes": [7, 8], "relationships": [3, 3]}
    assert message in rig.log()
    assert "INCOMPLETE; missing: objects\n" in rig.log()
    _assert_neo4j_up_and_clean(rig)


def test_only_postgres_survives_when_both_others_fail(rig: Rig) -> None:
    rig.update(fail=["objects", "neo4j_dump"])
    assert rig.run().returncode == 4
    _assert_incomplete(rig, "objects", "neo4j")
    assert "INCOMPLETE; missing: objects, neo4j\n" in rig.log()


def test_a_signal_during_pg_dump_cleans_up(rig: Rig) -> None:
    rig.update(hang="pg_dump")
    assert rig.signal_during("pg_dump", signal.SIGTERM) == 1
    assert not any(" stop " in c for c in rig.calls())
    assert rig.names() == []
    assert not (rig.root / "state" / "backing-up").exists()


@pytest.mark.parametrize(
    ("step", "code"), [("pg_dump", 1), ("objects", 4), ("neo4j_dump", 4)]
)
def test_a_command_that_takes_too_long_is_stopped(
    rig: Rig, step: str, code: int
) -> None:
    rig.update(hang=step)
    assert rig.run(NOUS_BACKUP_STEP_LIMIT="3").returncode == code, rig.log()
    assert "a command ran longer than 3s; stopping it" in rig.log()
    with pytest.raises(ProcessLookupError):
        os.kill(rig.hanging(step), 0)
    _assert_neo4j_up_and_clean(rig)
    assert rig.state()["containers"] == {}
    if code == 1:
        assert rig.names() == []
    else:
        _assert_incomplete(rig, "neo4j" if step == "neo4j_dump" else step)


# --- Neo4j left down by a killed backup ------------------------------------


@pytest.mark.parametrize("paused", [True, False])
def test_poll_starts_neo4j_after_a_killed_backup(rig: Rig, paused: bool) -> None:
    rig.update(hang="neo4j_dump")
    proc = rig.start_and_hang("neo4j_dump")
    os.killpg(proc.pid, signal.SIGKILL)  # as in a power cut: no trap runs
    proc.wait(timeout=10)
    os.kill(rig.hanging("neo4j_dump"), signal.SIGKILL)
    assert rig.state()["neo4j"] == "exited"
    name = f"nous-home-backup-neo4j-{proc.pid}"
    assert rig.state()["containers"] == {name: DUMP_LABEL}
    if paused:
        (rig.root / "state" / "paused").touch()
    # Not healthy yet: poll.sh must not wait for that.
    rig.update(hang="", after_start="running starting")
    started = time.monotonic()
    rig.run(script="poll.sh", NOUS_HEALTH_TIMEOUT="50")
    assert time.monotonic() - started < 20
    state = rig.state()
    assert state["neo4j"] == "running starting", rig.log()
    assert state["containers"] == {}
    assert not (rig.root / "state" / "backup-stopped-neo4j").exists()
    assert not (rig.root / "state" / "backing-up").exists()
    # No snapshot. The killed run's partial directory waits for the next one.
    assert all(n.endswith(".partial") for n in rig.names())


@pytest.mark.parametrize(
    "container",
    [
        {"nous-home-backup-neo4j-1x": DUMP_LABEL},
        {"nous-home-backup-neo4j-copy-1": DUMP_LABEL},
        {"other-backup-neo4j-1": DUMP_LABEL},
        {"nous-home-backup-neo4j-1": "com.nous-home.backup-dump=other"},
    ],
)
def test_recovery_removes_only_our_own_dump_container(
    rig: Rig, container: dict[str, str]
) -> None:
    rig.stopped_neo4j()
    rig.update(containers=container)
    rig.run("--start-neo4j")
    assert rig.state()["containers"] == container
    assert not any(" rm " in c for c in rig.calls())


# Mutation check for deployment/nous-home/recover-neo4j.sh:12.
# python -m pytest --confcutdir=tests/unit/scripts -q -p no:cacheprovider --no-cov \
#   tests/unit/scripts/test_nous_home_backup.py::test_recovery_stays_out_of_a_running_backup_or_deploy
# Removing backup_pid alone made the recovery agent run into a live backup.
# Removing deploy_lock_pid alone made it run into a live deploy. Each mutation
# failed only its matching case. After each restore git diff was empty for the
# script and all four cases passed.
@pytest.mark.parametrize("script", ["backup.sh", "deploy.sh"])
@pytest.mark.parametrize("agent", ["poll.sh", "recover-neo4j.sh"])
def test_recovery_stays_out_of_a_running_backup_or_deploy(
    rig: Rig, script: str, agent: str
) -> None:
    rig.stopped_neo4j()
    (rig.root / "state" / "paused").touch()
    marker = rig.root / "state" / "backing-up"
    if script == "deploy.sh":
        marker = rig.root / "state" / "lock" / "pid"
        marker.parent.mkdir()
    marker.write_text(f"{rig.fake_script(script)}\n")
    assert rig.run(script=agent).returncode == 0
    assert rig.log() == ""
    # A job may also start just after either agent has checked. Recovery
    # must still return immediately when it reaches the inner guard.
    started = time.monotonic()
    waits = {"NOUS_BACKUP_BUSY_WAIT": "30", "NOUS_BACKUP_DEPLOY_WAIT": "30"}
    assert rig.run("--start-neo4j", **waits).returncode == 75
    assert time.monotonic() - started < 15
    assert rig.calls() == []


def test_recovery_runs_while_another_backup_only_pushes(rig: Rig) -> None:
    rig.stopped_neo4j()
    pid = rig.fake_script("backup.sh")
    (rig.root / "state" / "backup-pushing").write_text(f"{pid}\n")
    assert rig.run("--start-neo4j").returncode == 0, rig.log()
    _assert_neo4j_up_and_clean(rig)
    assert rig.state_file_text("backup-pushing") == str(pid)


def test_poll_retries_when_neo4j_cannot_be_started(rig: Rig) -> None:
    marker = rig.stopped_neo4j()
    (rig.root / "state" / "paused").touch()
    for tries, step in enumerate(("docker_ps", "start"), start=1):
        rig.update(fail=[step, "docker_start"])
        assert rig.run(script="poll.sh").returncode == 0
        assert rig.log().count("will retry next poll") == tries
        assert marker.exists()
    rig.update(fail=[])
    assert rig.run(script="poll.sh").returncode == 0
    _assert_neo4j_up_and_clean(rig)


def test_recovery_with_neo4j_up_or_replaced(rig: Rig) -> None:
    marker = rig.stopped_neo4j()
    rig.update(neo4j="running healthy")
    # The killed run's stop may still be under way: look again later.
    assert rig.run("--start-neo4j").returncode == 0
    assert marker.exists()
    long_ago = time.time() - 1000
    os.utime(marker, (long_ago, long_ago))
    assert rig.run("--start-neo4j").returncode == 0
    assert not marker.exists()
    marker = rig.stopped_neo4j()
    rig.update(neo4j="gone")
    assert rig.run("--start-neo4j").returncode == 0
    assert not marker.exists()
    assert not any(" start " in c for c in rig.calls())


# --- busy, disk, pruning ---------------------------------------------------


@pytest.mark.parametrize("marker", ["backing-up", "backup-pushing", "lock/pid"])
def test_busy(rig: Rig, marker: str) -> None:
    pid = rig.fake_script("deploy.sh" if marker == "lock/pid" else "backup.sh")
    state = rig.root / "state"
    (state / "lock").mkdir()
    (state / marker).write_text(f"{pid}\n")
    assert rig.run().returncode == 75, rig.log()
    assert rig.calls() == []
    # Another backup's marker stays; this run's own one does not.
    left = {p.name for p in state.iterdir()} - {"lock", "deployed_sha"}
    assert left == {marker} - {"lock/pid"}
    assert rig.state_file_text(marker) == str(pid)


def _deploy_running(rig: Rig, seconds: float) -> None:
    lock = rig.root / "state" / "lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{rig.fake_script('deploy.sh', seconds)}\n")


def test_a_backup_waits_for_a_running_deploy(rig: Rig) -> None:
    _deploy_running(rig, seconds=3)
    assert rig.run(NOUS_BACKUP_DEPLOY_WAIT="40").returncode == 0, rig.log()
    assert rig.log().count("waiting for the running deploy") == 1
    _assert_neo4j_up_and_clean(rig)
    rig.snapshot()


def test_a_backup_gives_up_on_a_long_deploy(rig: Rig) -> None:
    _deploy_running(rig, seconds=60)
    assert rig.run(NOUS_BACKUP_DEPLOY_WAIT="2").returncode == 75
    assert "waiting for the running deploy" in rig.log()
    assert "still runs after 2s; not backing up" in rig.log()
    assert not (rig.root / "state" / "backing-up").exists()
    assert rig.calls() == []


def test_a_waiting_backup_holds_its_marker_until_a_signal(rig: Rig) -> None:
    _deploy_running(rig, seconds=60)
    rig.env["NOUS_BACKUP_DEPLOY_WAIT"] = "50"
    proc = rig.start_and_hang("waiting for the running deploy")
    # The marker keeps the next deploy out.
    assert rig.state_file_text("backing-up") == str(proc.pid)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=10) == 1
    assert "stopped by SIGTERM" in rig.log()
    assert not (rig.root / "state" / "backing-up").exists()
    assert rig.calls() == []


def test_a_short_recovery_run_does_not_cost_the_backup(rig: Rig) -> None:
    pid = rig.fake_script("backup.sh", seconds=1)
    (rig.root / "state" / "backing-up").write_text(f"{pid}\n")
    assert rig.run(NOUS_BACKUP_BUSY_WAIT="15").returncode == 0, rig.log()
    rig.snapshot()


def test_backup_claims_marker_without_hard_links(rig: Rig) -> None:
    # The builder permits ordinary writes in its scratch directory but no hard links.
    link = rig.tmp / "bin" / "ln"
    link.write_text("#!/bin/sh\nexit 1\n")
    link.chmod(0o755)
    rig.stopped_neo4j()
    assert rig.run("--start-neo4j").returncode == 0, rig.log()
    _assert_neo4j_up_and_clean(rig)


def test_unreadable_marker_is_a_failure_not_contention(rig: Rig) -> None:
    state = rig.root / "state"
    marker = state / "backing-up"
    marker.mkdir()
    assert rig.run().returncode == 1, rig.log()
    assert "could not claim the backup marker" in rig.log()
    assert marker.is_dir()
    assert {p.name for p in state.iterdir()} == {"backing-up", "deployed_sha"}
    assert rig.calls() == []


# Removing the comparison at backup.sh:193 lets each contender replace a live pid.
# pytest -q --confcutdir=tests/unit/scripts tests/unit/scripts/test_nous_home_backup.py \
#   -k 'test_two_backups or test_busy'
def test_two_backups_never_clear_the_same_stale_marker(rig: Rig) -> None:
    # While this run asks about the stale pid, another backup clears the
    # marker and writes its own. This run must leave that one in place all the
    # time: a deploy that looks while it is away would go ahead.
    live = rig.fake_script("backup.sh")
    marker = rig.root / "state" / "backing-up"
    marker.write_text("99999999\n")
    ps = rig.tmp / "bin" / "ps"
    real = ps.rename(rig.tmp / "bin" / "ps.real")
    ps.write_text(
        "#!/bin/bash\n"
        f'if [[ "$3" == 99999999 ]]; then echo {live} >"{marker}"; exit 1; fi\n'
        f'exec "{real}" "$@"\n'
    )
    ps.chmod(0o755)
    move = rig.tmp / "bin" / "mv"
    move.write_text(
        "#!/bin/bash\n"
        '/bin/mv "$@" || exit\n'
        f'[[ -e "{marker}" ]] || touch "{rig.tmp}/marker-was-away"\n'
    )
    move.chmod(0o755)
    assert rig.run().returncode == 75, rig.log()
    assert not (rig.tmp / "marker-was-away").exists()
    assert rig.state_file_text("backing-up") == str(live)
    assert rig.calls() == []
    names = {p.name for p in marker.parent.iterdir()}
    assert names == {"backing-up", "deployed_sha"}


def test_a_stale_marker_is_cleared(rig: Rig) -> None:
    # This test's own pid is alive, but it is not a backup.sh.
    (rig.root / "state" / "backing-up").write_text(f"{os.getpid()}\n")
    assert rig.run().returncode == 0, rig.log()
    assert "cleared a stale backup marker" in rig.log()
    assert not (rig.root / "state" / "backing-up").exists()


def test_low_disk_space_fails_before_any_dump(rig: Rig) -> None:
    assert rig.run(NOUS_BACKUP_MIN_FREE_MB="999999999").returncode == 1
    assert "MB free; a backup needs 999999999 MB" in rig.log()
    assert rig.calls("docker") == []


@pytest.mark.parametrize(("free", "code"), [(12, 1), (13, 0)])
def test_the_space_check_adds_the_size_of_the_last_full_snapshot(
    rig: Rig, free: int, code: int
) -> None:
    full = rig.old_snapshot("20200101T000000Z")
    (full / "neo4j.dump").write_bytes(os.urandom(8 << 20))
    rig.old_snapshot("20200102T000000Z", full=False)  # newer, but small
    df = rig.tmp / "bin" / "df"
    df.write_text(f"#!/bin/bash\necho header\necho disk 0 0 {free * 1024} 0% /\n")
    df.chmod(0o755)
    assert rig.run(NOUS_BACKUP_MIN_FREE_MB="5").returncode == code, rig.log()
    assert ("a backup needs 13 MB" in rig.log()) == (code == 1)


def test_pruning_only_touches_exact_snapshot_directories(rig: Rig) -> None:
    old = [f"2020010{day}T000000Z" for day in range(1, 5)]
    for name in old:
        rig.old_snapshot(name)
    partial = "20200101T000000Z.partial"
    keep = [
        "2020",
        "20200101T000000Z-copy",
        "20200101T000000Z.partial.bak",
        "manual.partial",
        "notes",
    ]
    for name in [partial, *keep]:
        rig.old_snapshot(name)  # as full as the real ones
    (rig.nightly / "20200109T000000Z").write_text("a file, not a directory")
    outside = rig.old_snapshot("../../../outside")
    (rig.nightly / "20190101T000000Z").symlink_to(outside)
    pre = rig.root / "backups" / "pre-aaaaaaaaaaaa-20200101T000000Z.dump"
    pre.write_text("deploy.sh's")

    assert rig.run(NOUS_BACKUP_KEEP="3").returncode == 0, rig.log()
    new = rig.state_file_text("last_backup")
    assert set(rig.names()) == {
        new,
        *old[2:],
        *keep,
        "20200109T000000Z",
        "20190101T000000Z",
    }
    assert (outside / "neo4j.dump").exists()
    assert pre.exists()


@pytest.mark.parametrize("skip", [False, True])
def test_full_and_incomplete_snapshots_are_pruned_apart(rig: Rig, skip: bool) -> None:
    full = [f"2020010{day}T000000Z" for day in range(1, 5)]
    bare = [f"2021010{day}T000000Z" for day in range(1, 5)]
    no_neo4j = [f"2022010{day}T000000Z" for day in range(1, 5)]
    # The only one with Neo4j and no objects: newer ones of other kinds must
    # not push it out.
    no_objects = "20190101T000000Z"
    for name in full:
        rig.old_snapshot(name)
    for name in [*bare, *no_neo4j, no_objects]:
        rig.old_snapshot(name, full=False)
    for name in no_neo4j:
        (rig.nightly / name / "objects").mkdir()
    (rig.nightly / no_objects / "neo4j.dump").write_text("x")
    args = ["--skip-neo4j"] if skip else []
    assert rig.run(*args, NOUS_BACKUP_KEEP="3").returncode == 0, rig.log()
    new = rig.state_file_text("last_incomplete_backup" if skip else "last_backup")
    kept = (full[1:], no_neo4j[2:]) if skip else (full[2:], no_neo4j[1:])
    assert rig.names() == [no_objects, *kept[0], *bare[1:], *kept[1], new]


@pytest.mark.parametrize(
    "args", [["--no-prune", "--skip-neo4j"], ["--skip-neo4j", "--no-prune"]]
)
def test_no_prune_keeps_everything(rig: Rig, args: list[str]) -> None:
    rig.offbox()
    old = [f"2020010{day}T000000Z" for day in range(1, 5)]
    for name in old:
        rig.old_snapshot(name, full=False)
    assert rig.run(*args, NOUS_BACKUP_KEEP="1").returncode == 0, rig.log()
    assert rig.names() == [*old, rig.state_file_text("last_incomplete_backup")]
    assert [c.split()[1] for c in rig.calls("restic")] == ["unlock", "backup"]
    assert not any("database dump" in c for c in rig.calls())


def test_a_failed_backup_prunes_no_complete_snapshot(rig: Rig) -> None:
    old = [f"2020010{day}T000000Z" for day in range(1, 5)]
    for name in old:
        (rig.nightly / name).mkdir(parents=True)
    rig.update(fail=["pg_dump"])
    assert rig.run(NOUS_BACKUP_KEEP="1").returncode == 1
    assert rig.names() == old


@pytest.mark.parametrize("keep", ["0", "", "x", "-1", "08"])
def test_a_bad_keep_setting_is_refused(rig: Rig, keep: str) -> None:
    (rig.nightly / "20200101T000000Z").mkdir(parents=True)
    result = rig.run(NOUS_BACKUP_KEEP=keep)
    # lib.sh turns an empty value into its default.
    assert result.returncode == (0 if keep == "" else 1), rig.log()
    assert "20200101T000000Z" in rig.names()


# --- the off-box copy ------------------------------------------------------


def test_without_an_env_file_there_is_a_warning(rig: Rig) -> None:
    assert rig.run().returncode == 0
    assert "WARNING: no off-box copy" in rig.log()
    assert rig.calls("restic") == []
    assert rig.state_file_text("last_offbox_backup") == ""


def test_offbox_push(rig: Rig) -> None:
    rig.offbox()
    assert rig.run().returncode == 0, rig.log()
    snapshot = rig.snapshot()
    keep = "--keep-within 3d --keep-daily 7 --keep-weekly 4 --keep-monthly 6"
    assert rig.calls("restic") == [
        "restic unlock --quiet",
        f"restic backup --quiet --tag nous-home --host nous-home {snapshot}",
        "restic forget --quiet --tag nous-home --host nous-home"
        f" --group-by host,tags {keep} --prune",
        "restic forget --quiet --tag nous-home-incomplete --host nous-home"
        f" --group-by host,tags {keep} --prune",
    ]
    assert rig.state()["restic_env"] == {
        "RESTIC_REPOSITORY": "s3:backup.example/nous",
        "AWS_SECRET_ACCESS_KEY": OFFBOX_SECRET,
    }
    assert rig.state_file_text("last_offbox_backup") == snapshot.name


@pytest.mark.parametrize("skip", [True, False])
def test_an_incomplete_snapshot_is_pushed_under_its_own_tag(
    rig: Rig, skip: bool
) -> None:
    rig.offbox()
    if skip:
        assert rig.run("--skip-neo4j").returncode == 0, rig.log()
    else:
        rig.update(fail=["neo4j_dump"])
        assert rig.run().returncode == 4, rig.log()
    _assert_incomplete(rig, "neo4j")
    (backup,) = rig.calls("restic backup")
    # forget groups by the set of tags, so what a snapshot lacks is one.
    assert " --tag nous-home-incomplete --tag lacks-neo4j --host " in backup
    assert len(rig.calls("restic forget")) == 2
    assert rig.state_file_text("last_offbox_backup") == ""


def test_a_snapshot_of_postgres_alone_has_a_tag_for_each_missing_store(
    rig: Rig,
) -> None:
    rig.offbox()
    rig.update(fail=["objects", "neo4j_dump"])
    assert rig.run().returncode == 4, rig.log()
    (backup,) = rig.calls("restic backup")
    tags = "nous-home-incomplete --tag lacks-neo4j --tag lacks-objects"
    assert f" --tag {tags} --host " in backup


def test_an_incomplete_snapshot_that_is_not_pushed_either(rig: Rig) -> None:
    rig.offbox()
    rig.update(fail=["objects"], restic_fail=["backup"])
    assert rig.run().returncode == 3
    _assert_incomplete(rig, "objects")
    assert "INCOMPLETE; missing: objects" in rig.log()
    assert "the off-box push failed" in rig.log()


def test_no_push_without_its_marker(rig: Rig) -> None:
    rig.offbox()
    (rig.root / "state" / "backup-pushing.tmp").mkdir()
    assert rig.run().returncode == 3, rig.log()
    assert rig.calls("restic") == []
    assert rig.state_file_text("last_backup") == rig.snapshot().name
    assert not (rig.root / "state" / "backing-up").exists()


def test_a_snapshot_is_pushed_even_if_its_state_file_fails(rig: Rig) -> None:
    rig.offbox()
    (rig.root / "state" / "last_backup.tmp").mkdir()
    assert rig.run().returncode == 4, rig.log()
    assert "could not write last_backup" in rig.log()
    assert rig.state_file_text("last_offbox_backup") == rig.snapshot().name


def test_a_failed_unlock_does_not_stop_the_push(rig: Rig) -> None:
    rig.offbox()
    rig.update(restic_fail=["unlock"])
    assert rig.run().returncode == 0, rig.log()
    assert rig.state_file_text("last_offbox_backup") == rig.snapshot().name


def test_a_push_blocks_backups_only_and_restic_may_clean_up(rig: Rig) -> None:
    rig.offbox()
    rig.update(restic_hang="backup")
    proc = rig.start_and_hang("restic")
    state = rig.root / "state"
    assert rig.state_file_text("backup-pushing") == str(proc.pid)
    assert not (state / "backing-up").exists()  # what deploy.sh and poll.sh read
    snapshot = rig.snapshot()
    assert rig.run().returncode == 75
    assert f"another backup (pid {proc.pid}) is still pushing" in rig.log()

    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=20) == 3
    # restic had the time to remove its lock, and could still write its errors.
    assert (rig.root / "restic-unlocked").exists()
    assert "cleaned up" in rig.log()
    assert not (state / "backup-pushing").exists()
    assert rig.names() == [snapshot.name]


def test_a_push_that_takes_too_long_is_stopped(rig: Rig) -> None:
    rig.offbox()
    rig.update(restic_hang="backup")
    assert rig.run(NOUS_BACKUP_PUSH_LIMIT="2").returncode == 3, rig.log()
    assert "a command ran longer than 2s" in rig.log()
    assert (rig.root / "restic-unlocked").exists()
    rig.snapshot()


@pytest.mark.parametrize("step", ["backup", "forget"])
def test_a_restic_failure_keeps_the_local_snapshot(rig: Rig, step: str) -> None:
    rig.offbox()
    rig.update(restic_fail=[step])
    assert rig.run().returncode == 3, rig.log()
    snapshot = rig.snapshot()
    assert (snapshot / "SHA256SUMS").exists()
    # The snapshot is off-box already when only the pruning failed.
    pushed = rig.state_file_text("last_offbox_backup")
    assert pushed == (snapshot.name if step == "forget" else "")
    assert "://***@backup.example refused" in rig.log()
    assert OFFBOX_SECRET not in rig.log()


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o400, 0o700])
def test_an_env_file_that_is_not_mode_600_is_refused(rig: Rig, mode: int) -> None:
    rig.offbox(mode=mode)
    assert rig.run().returncode == 3, rig.log()
    assert f"mode 600 (it is {mode:o})" in rig.log()
    assert rig.calls("restic") == []
    rig.snapshot()


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("RESTIC_REPOSITORY=\n", "RESTIC_REPOSITORY is not set"),
        ("RESTIC_PASSWORD_FILE=\n", "RESTIC_PASSWORD_FILE is not set"),
        ("RESTIC_PASSWORD_FILE=/nonexistent\n", "does not name a readable"),
        (f"{OFFBOX_SECRET} x y\n", "not valid shell syntax"),
    ],
)
def test_bad_offbox_settings_have_a_clear_error(
    rig: Rig, extra: str, message: str
) -> None:
    rig.offbox(extra)
    assert rig.run().returncode == 3, rig.log()
    assert message in rig.log()
    assert OFFBOX_SECRET not in rig.log()
    assert rig.calls("restic") == []


def test_the_live_env_file_goes_only_to_restic(rig: Rig) -> None:
    rig.offbox("NOUS_BACKUP_INCLUDE_ENV=true\n")
    assert rig.run().returncode == 0, rig.log()
    assert rig.calls("restic backup")[0].endswith(
        f"{rig.snapshot()} {rig.root / '.env.nous-home'}"
    )
    assert not list(rig.snapshot().rglob(".env*"))


def test_no_secret_in_calls_log_output_or_snapshot(rig: Rig) -> None:
    rig.offbox("NOUS_BACKUP_INCLUDE_ENV=true\n")
    result = rig.run()
    assert result.returncode == 0, rig.log()
    text = "\n".join([*rig.calls(), rig.log(), result.stdout, result.stderr])
    text += "".join(p.read_text() for p in rig.snapshot().rglob("*") if p.is_file())
    assert LIVE_SECRET not in text
    assert OFFBOX_SECRET not in text


def test_backup_recovery_agent_does_not_poll_or_take_a_snapshot(rig: Rig) -> None:
    assert rig.run(script="recover-neo4j.sh").returncode == 0
    assert rig.calls() == []
    rig.stopped_neo4j()
    assert rig.run(script="recover-neo4j.sh").returncode == 0, rig.log()
    _assert_neo4j_up_and_clean(rig)
    assert not any(call.startswith(("gh ", "git ")) for call in rig.calls())
    assert not rig.names()
