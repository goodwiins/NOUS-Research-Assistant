"""Behaviour tests for deployment/nous-home/restore-check.sh.

Stub ``docker`` and ``restic`` commands come first on PATH. The docker stub
keeps its containers and networks in one JSON file, and a "dump" is a JSON
document with the data that the restored database would hold, so the script's
restores and queries run end to end without a daemon.

Mutation checks (docs/engineering/testing.md). Each of these edits to
restore-check.sh makes the named test fail; restore the line afterwards:

- check_range, ``$4 <= $3`` or ``$4 >= $2`` replaced by ``1``:
  ``test_count_outside_the_range_fails``
- on_exit, the ``drop_container "$POSTGRES"`` line removed:
  ``test_sigterm_stops_the_restore_and_cleans_up``
- on_exit, the ``drop_network`` line removed:
  ``test_failed_restore_cleans_up`` and the SIGTERM test
- run_child without ``&`` and ``wait``: the SIGTERM test
- on_exit without the ``NAMES_FREE`` test and drop_container without the
  owner test: ``test_refuses_a_name_that_is_taken``
- drop_container without the owner test:
  ``test_leaves_a_container_without_its_label``
- on_exit records the result before it cleans up:
  ``test_a_failed_cleanup_is_recorded_as_a_failure``
- restore_postgres without create_policy_roles:
  ``test_policy_roles_are_created_first``

Run: pytest -q tests/unit/scripts/test_nous_home_restore_check.py
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "deployment" / "nous-home" / "restore-check.sh"
INIT_SQL = "config/docker-compose/nous-home-postgres-init.sql"
BASH = "/bin/bash"
NAME = "20261221T093000Z"

DOCKER_STUB = r"""#!/usr/bin/env python3
import json, os, re, sys, time

PATH, PID = os.environ["STUB_STATE"], os.environ["STUB_PID"]
LABEL = "com.nous-home.restore-check"
argv = sys.argv[1:]
with open(os.environ["STUB_CALLS"], "a") as fh:
    fh.write(json.dumps(argv) + "\n")
with open(PATH) as fh:
    state = json.load(fh)
containers, networks = state["containers"], state["networks"]


def done(code=0, out=None):
    with open(PATH, "w") as fh:
        json.dump(state, fh)
    if out is not None:
        print(out)
    sys.exit(code)


def die(message):
    sys.stderr.write(message + "\n")
    sys.exit(1)


def option(name):
    return argv[argv.index(name) + 1]


assert argv[:2] == ["--context", "colima-nous-home"], argv
argv = argv[2:]
if state.get("down"):
    die("Cannot connect to the Docker daemon")
if argv[:2] == ["ps", "-a"]:
    done(out="\n".join(n.replace("@PID@", PID) for n in containers))
if argv[:2] == ["network", "ls"]:
    done(out="\n".join(n.replace("@PID@", PID) for n in networks))
if argv[:2] == ["network", "create"]:
    networks[argv[-1]] = option("--label").partition("=")[2]
    done(out="net-id")
if argv[:2] == ["network", "inspect"]:
    done(out=networks[argv[-1]])
if argv[:2] == ["network", "rm"]:
    if any(c["network"] == argv[-1] for c in containers.values()):
        die("network has active endpoints")
    del networks[argv[-1]]
    done()
if argv[:2] == ["container", "inspect"]:
    container = containers.get(argv[-1]) or die("No such container")
    if "State.Running" in option("--format"):
        done(out=str(container["running"]).lower())
    done(out=container["label"])
if argv[0] == "run":
    name = option("--name")
    if state.get("race"):
        # Someone else takes the name between the check and this run.
        containers[name] = {"label": "", "network": "other", "running": True}
        with open(PATH, "w") as fh:
            json.dump(state, fh)
        die("Conflict. The container name is already in use")
    containers[name] = {
        "label": option("--label").partition("=")[2],
        "network": option("--network"),
        "running": not state.get("dies"),
        "data": None,
    }
    done(out="cid")
if argv[0] == "rm":
    if argv[-1].endswith(state.get("stuck", "none")):
        die("cannot remove container")
    del containers[argv[-1]]
    done()
if argv[0] == "exec":
    args = argv[1:]
    stdin = "-i" in args[:1]
    args = args[1:] if stdin else args
    user = args[1] if args[0] == "-u" else "root"
    args = args[2:] if args[0] == "-u" else args
    container, command = containers[args[0]], args[1:]
    if not container["running"]:
        die("container is not running")
    if command[0] == "pg_isready" or command == ["cypher-shell", "RETURN 1"]:
        sys.exit(0)
    if command[0] == "touch":
        sys.exit(0)
    text = sys.stdin.read() if stdin else ""
    if command[0] == "psql" and "-c" not in command:
        # The init SQL lists its roles in an array.
        roles = re.findall(r"'(anon|authenticated|service_role)'", text)
        roles += re.findall(r'CREATE ROLE "([^"]+)"', text)
        container.setdefault("roles", []).extend(roles)
        done()
    if "--section=post-data" in command:
        # Only the policies of a dump's SQL matter here.
        print(json.loads(text).get("policies", "") if text.startswith("{") else "")
        done()
    if command[0] in ("pg_restore", "neo4j-admin"):
        if state.get("hang"):
            open(os.environ["STUB_STATE"] + ".hanging", "w").close()
            time.sleep(60)
        if command[0] == "pg_restore":
            needed = ["authenticated", *state.get("policy_roles", [])]
            for role in needed:
                if role not in container.get("roles", []):
                    die('pg_restore: error: role "%s" does not exist' % role)
        if command[0] == "neo4j-admin" and user != "neo4j":
            die("loaded as the wrong user")
        try:
            container["data"] = json.loads(text)
        except ValueError:
            die("pg_restore: error: bad archive\nCONTEXT:  COPY secret-row")
        done()
    data, query = container["data"], command[-1]
    if command[0] == "cypher-shell":
        kind = "relationships" if "-[r]->" in query else "nodes"
        done(out="count\n%d" % data[kind])
    if "alembic_version" in query:
        done(out="\n".join(data["alembic"]))
    if "pg_tables" in query:
        done(out=data["tables"])
    done(out=data["rows"][query.split('"')[1]])
die("docker stub: unexpected %r" % argv)
"""

# Restores under the original absolute path, like restic does.
RESTIC_STUB = r"""#!/usr/bin/env python3
import json, os, shutil, sys

argv = sys.argv[1:]
with open(os.environ["STUB_CALLS"], "a") as fh:
    fh.write(json.dumps(["restic", os.environ.get("RESTIC_REPOSITORY")] + argv) + "\n")
source = os.environ["STUB_OFFBOX"]
if not source:
    sys.exit("Fatal: unable to open rest:https://user:hunter2@host/")
target = argv[argv.index("--target") + 1]
shutil.copytree(source, target + source)
"""


class Rig:
    """A NOUS_ROOT with one good snapshot, and stub tools."""

    def __init__(self, tmp: Path) -> None:
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        for name, body in (("docker", DOCKER_STUB), ("restic", RESTIC_STUB)):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.root = tmp / "nous"
        self.nightly = self.root / "backups" / "nightly"
        self.nightly.mkdir(parents=True)
        self.init_sql = self.root / "release" / INIT_SQL
        self.init_sql.parent.mkdir(parents=True)
        self.init_sql.write_text((ROOT / INIT_SQL).read_text())
        self.work = tmp / "tmp"
        self.work.mkdir()
        self.calls_file = tmp / "calls"
        self.calls_file.touch()
        self.state_file = tmp / "state.json"
        # The live stack: nothing may ever happen to it.
        self.live: dict[str, dict[str, Any]] = {
            "containers": {
                "nous-home-postgres-1": {
                    "label": "",
                    "network": "nous-home_default",
                    "running": True,
                }
            },
            "networks": {"nous-home_default": ""},
        }
        self.set_docker()
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp),
            "TMPDIR": str(self.work),
            "NOUS_ROOT": str(self.root),
            "NOUS_RESTORE_START_TIMEOUT": "2",
            "STUB_STATE": str(self.state_file),
            "STUB_CALLS": str(self.calls_file),
            "STUB_OFFBOX": "",
        }
        self.procs: list[subprocess.Popen[str]] = []
        self.snapshot = self.make_snapshot(NAME)

    def set_docker(self, **extra: Any) -> None:
        self.state_file.write_text(json.dumps({**self.live, **extra}))

    def docker(self) -> dict[str, Any]:
        state: dict[str, Any] = json.loads(self.state_file.read_text())
        return {key: state[key] for key in ("containers", "networks")}

    def make_snapshot(self, name: str, documents: int = 10) -> Path:
        path = self.nightly / name
        (path / "objects" / "a b").mkdir(parents=True)
        (path / "objects" / "one.pdf").write_text("hello")
        (path / "objects" / "a b" / "two.txt").write_text("world!!")
        rows = {"documents": documents, "chat_messages": 172, "organizations": 2}
        postgres = {"alembic": ["rev_b", "rev_a"], "tables": 185, "rows": rows}
        (path / "postgres.dump").write_text(json.dumps(postgres))
        (path / "neo4j.dump").write_text(json.dumps({"nodes": 7, "relationships": 3}))
        manifest = {
            "version": 1,
            "created_at": "2026-12-21T09:30:00Z",
            "git_sha": "",
            "postgres": {
                "alembic": ["rev_a", "rev_b"],
                "public_tables": 185,
                "rows": {
                    "documents": [10, 10],
                    "chat_messages": [173, 172],
                    "organizations": [2, 2],
                },
            },
            "neo4j": {"nodes": [7, 7], "relationships": [3, 3]},
            "objects": {"count": 2, "bytes": 12},
        }
        (path / "manifest.json").write_text(json.dumps(manifest))
        self.checksum(path)
        return path

    def edit_manifest(self, *keys: str, value: object) -> None:
        path = self.snapshot / "manifest.json"
        manifest = json.loads(path.read_text())
        parent = manifest
        for key in keys[:-1]:
            parent = parent[key]
        parent[keys[-1]] = value
        path.write_text(json.dumps(manifest))
        self.checksum(self.snapshot)

    def checksum(self, path: Path) -> None:
        sums = path / "SHA256SUMS"
        sums.unlink(missing_ok=True)
        files = sorted(p for p in path.rglob("*") if p.is_file())
        sums.write_text(
            "".join(
                f"{hashlib.sha256(p.read_bytes()).hexdigest()}  ./{p.relative_to(path)}\n"
                for p in files
            )
        )

    def start(self, *args: str, **env: str) -> subprocess.Popen[str]:
        # exec keeps the pid, so the stub knows the names the script will use.
        proc = subprocess.Popen(
            [
                BASH,
                "-c",
                'export STUB_PID=$$; exec "$@"',
                "-",
                BASH,
                str(SCRIPT),
                *args,
            ],
            env={**self.env, **env},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        self.procs.append(proc)
        return proc

    def run(self, *args: str, **env: str) -> tuple[int, str]:
        proc = self.start(*args, **env)
        out, _ = proc.communicate(timeout=60)
        return proc.returncode, out

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    def docker_verbs(self) -> list[str]:
        return [call[2] for call in self.calls() if call[0] == "--context"]

    def last_check(self) -> str:
        path = self.root / "state" / "last_restore_check"
        return path.read_text().strip() if path.exists() else ""

    def assert_clean(self) -> None:
        assert self.docker() == self.live
        assert list(self.work.iterdir()) == []


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    rig = Rig(tmp_path)
    yield rig
    for proc in rig.procs:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=10)


def verdict(out: str, check: str) -> str:
    """The PASS, FAIL or SKIPPED word of one check's line."""
    lines = [line for line in out.splitlines() if line[8:].startswith(check + "  ")]
    assert len(lines) == 1, out
    return lines[0].split()[0]


# --- the checks -----------------------------------------------------------


def test_good_snapshot_passes_and_leaves_nothing_behind(rig: Rig) -> None:
    code, out = rig.run()
    assert code == 0, out
    assert "FAIL" not in out and "SKIPPED" not in out
    assert out.count("PASS ") == 12
    assert "expected 172 to 173, actual 172" in out
    assert rig.last_check().endswith(f"Z local {NAME} passed")
    rig.assert_clean()


def test_containers_are_isolated(rig: Rig) -> None:
    code, out = rig.run()
    assert code == 0, out
    assert "compose" not in rig.docker_verbs()
    runs = [call for call in rig.calls() if call[2] == "run"]
    assert len(runs) == 2
    for call in runs:
        assert call[call.index("--memory") + 1] == "1g"
        assert not {"-v", "--volume", "--mount", "-p", "--publish", "-P"} & set(call)
        assert not {"--volumes-from", "--privileged"} & set(call)
    creates = [call for call in rig.calls() if call[2:4] == ["network", "create"]]
    assert len(creates) == 1 and "--internal" in creates[0]
    removals = [call for call in rig.calls() if call[2] == "rm"]
    assert len(removals) == 2
    for call in removals:
        assert "-v" in call and call[-1].startswith("nous-restore-check-")


def test_checksum_mismatch_fails_but_every_check_still_runs(rig: Rig) -> None:
    (rig.snapshot / "objects" / "one.pdf").write_text("jello")
    code, out = rig.run()
    assert code == 1
    assert verdict(out, "checksums") == "FAIL"
    assert "'objects/one.pdf': checksum mismatch" in out
    assert verdict(out, "neo4j nodes") == "PASS"
    assert verdict(out, "objects bytes") == "PASS"
    assert rig.last_check().endswith("failed")


@pytest.mark.parametrize("change", ["extra", "missing"])
def test_files_must_match_the_checksum_list(rig: Rig, change: str) -> None:
    if change == "extra":
        (rig.snapshot / "objects" / "extra\x1b[2J").write_text("x")
    else:
        (rig.snapshot / "objects" / "one.pdf").unlink()
    code, out = rig.run()
    assert code == 1
    assert verdict(out, "checksums") == "FAIL"
    assert verdict(out, "objects count") == "FAIL"
    assert "\x1b" not in out  # an object key cannot reach the terminal raw


def test_corrupt_postgres_dump_fails(rig: Rig) -> None:
    (rig.snapshot / "postgres.dump").write_text("not a dump")
    rig.checksum(rig.snapshot)
    code, out = rig.run()
    assert code == 1
    assert verdict(out, "checksums") == "PASS"
    assert verdict(out, "postgres restore") == "FAIL"
    assert "bad archive" in out
    assert "secret-row" not in out  # CONTEXT lines quote real rows
    assert verdict(out, "postgres rows documents") == "FAIL"
    assert verdict(out, "neo4j restore") == "PASS"
    rig.assert_clean()


def test_corrupt_neo4j_dump_fails(rig: Rig) -> None:
    (rig.snapshot / "neo4j.dump").write_text("not a dump")
    rig.checksum(rig.snapshot)
    code, out = rig.run()
    assert code == 1
    assert verdict(out, "neo4j restore") == "FAIL"
    assert verdict(out, "neo4j nodes") == "FAIL"
    assert verdict(out, "postgres restore") == "PASS"
    rig.assert_clean()


@pytest.mark.parametrize("pair", [[11, 12], [12, 11], [8, 9], [0, 0]])
def test_count_outside_the_range_fails(rig: Rig, pair: list[int]) -> None:
    rig.edit_manifest("postgres", "rows", "documents", value=pair)
    code, out = rig.run()
    assert code == 1
    assert verdict(out, "postgres rows documents") == "FAIL"
    assert out.count("FAIL ") == 1


@pytest.mark.parametrize(
    ("keys", "value", "check"),
    [
        (("postgres", "alembic"), ["rev_a"], "postgres alembic"),
        (("postgres", "public_tables"), 184, "postgres public tables"),
        (("neo4j", "nodes"), [8, 8], "neo4j nodes"),
        (("neo4j", "relationships"), [4, 4], "neo4j relationships"),
        (("objects", "count"), 3, "objects count"),
        (("objects", "bytes"), 13, "objects bytes"),
    ],
)
def test_every_other_difference_fails(
    rig: Rig, keys: tuple[str, ...], value: object, check: str
) -> None:
    rig.edit_manifest(*keys, value=value)
    code, out = rig.run()
    assert code == 1
    assert verdict(out, check) == "FAIL"
    assert out.count("FAIL ") == 1


def test_neo4j_null_is_skipped_not_passed(rig: Rig) -> None:
    (rig.snapshot / "neo4j.dump").unlink()
    rig.edit_manifest("neo4j", value=None)
    code, out = rig.run()
    assert code == 0, out
    assert verdict(out, "neo4j") == "SKIPPED"
    assert "neo4j nodes" not in out
    assert rig.last_check().endswith("passed, neo4j SKIPPED")
    assert rig.docker_verbs().count("run") == 1


def test_objects_null_is_skipped_not_passed(rig: Rig) -> None:
    shutil.rmtree(rig.snapshot / "objects")
    rig.edit_manifest("objects", value=None)
    code, out = rig.run()
    assert code == 0, out
    assert verdict(out, "objects") == "SKIPPED"
    assert "objects count" not in out
    assert rig.last_check().endswith("passed, objects SKIPPED")


def test_a_snapshot_of_postgres_alone_passes(rig: Rig) -> None:
    shutil.rmtree(rig.snapshot / "objects")
    (rig.snapshot / "neo4j.dump").unlink()
    rig.edit_manifest("objects", value=None)
    rig.edit_manifest("neo4j", value=None)
    code, out = rig.run()
    assert code == 0, out
    assert rig.last_check().endswith("passed, neo4j SKIPPED, objects SKIPPED")


@pytest.mark.parametrize(
    ("keys", "value"),
    [
        (("version",), 2),
        (("neo4j",), {}),
        (("postgres", "rows"), {}),
        (("postgres", "rows", 'x"; DROP TABLE documents; --'), [1, 1]),
        (("postgres", "rows", "documents"), ["$(touch pwned)", 1]),
        (("postgres", "alembic"), []),
        (("objects", "count"), True),
        (("objects",), {}),
    ],
)
def test_malformed_manifest_fails_before_docker(
    rig: Rig, keys: tuple[str, ...], value: object
) -> None:
    rig.edit_manifest(*keys, value=value)
    code, out = rig.run()
    assert code == 1
    assert verdict(out, "manifest") == "FAIL"
    assert rig.docker_verbs() == []


# --- isolation and cleanup ------------------------------------------------


@pytest.mark.parametrize("taken", ["postgres", "neo4j", "net"])
def test_refuses_a_name_that_is_taken(rig: Rig, taken: str) -> None:
    kind = "networks" if taken == "net" else "containers"
    entry = "" if taken == "net" else {"label": "", "network": "other", "running": True}
    rig.live[kind][f"nous-restore-check-@PID@-{taken}"] = entry
    rig.set_docker()
    code, out = rig.run()
    assert code == 1
    assert "refusing to run" in out
    assert not {"run", "rm", "exec"} & set(rig.docker_verbs())
    rig.assert_clean()  # the taken name is still there


def test_leaves_a_container_without_its_label(rig: Rig) -> None:
    rig.set_docker(race=True)
    code, out = rig.run()
    assert code == 1
    assert "left alone" in out
    assert "rm" not in rig.docker_verbs()
    assert len(rig.docker()["containers"]) == 3


def test_a_failed_cleanup_is_recorded_as_a_failure(rig: Rig) -> None:
    rig.set_docker(stuck="-neo4j")
    code, out = rig.run()
    assert code == 1
    assert "FAIL " not in out
    assert rig.last_check().endswith(f"local {NAME} failed, cleanup incomplete")
    assert f"{NAME}: failed, cleanup incomplete (0 failed)" in out


def test_a_run_that_stops_early_replaces_the_last_result(rig: Rig) -> None:
    assert rig.run()[0] == 0
    assert rig.last_check().endswith("passed")
    rig.set_docker(down=True)
    assert rig.run()[0] == 1
    assert rig.last_check().endswith(f"local {NAME} failed, not every check ran")


def test_policy_roles_are_created_first(rig: Rig) -> None:
    dump = rig.snapshot / "postgres.dump"
    data = json.loads(dump.read_text())
    data["policies"] = (
        "CREATE POLICY app ON public.documents TO nous_app USING (true) WITH CHECK (true);\n"
        'CREATE POLICY "a TO b" ON public."Odd" AS RESTRICTIVE FOR SELECT'
        ' TO authenticated, "Mixed-Case" USING (true);\n'
        "CREATE POLICY everyone ON public.documents FOR ALL USING (true);\n"
        'CREATE POLICY evil ON public.documents TO "x$r$; DROP" USING (true);\n'
    )
    dump.write_text(json.dumps(data))
    rig.checksum(rig.snapshot)
    rig.set_docker(policy_roles=["nous_app", "Mixed-Case"])
    code, out = rig.run()
    assert code == 0, out
    assert rig.last_check().endswith("passed")
    # A role that cannot be created is named by the failed restore.
    rig.set_docker(policy_roles=["DROP"])
    code, out = rig.run()
    assert code == 1
    assert 'role "DROP" does not exist' in out


@pytest.mark.parametrize(
    ("low", "restored", "code"), [(5, 7, 0), (9, 7, 0), (0, 7, 0), (7, 0, 1)]
)
def test_an_unknown_second_neo4j_count(
    rig: Rig, low: int, restored: int, code: int
) -> None:
    dump = {"nodes": restored, "relationships": 3}
    (rig.snapshot / "neo4j.dump").write_text(json.dumps(dump))
    rig.edit_manifest("neo4j", "nodes", value=[low, None])
    result, out = rig.run()
    assert result == code, out
    assert f"expected about {low} (not counted after the dump)" in out


def test_failed_restore_cleans_up(rig: Rig) -> None:
    rig.set_docker(dies=True)
    code, out = rig.run()
    assert code == 1
    assert "the container stopped" in out
    rig.assert_clean()


def test_sigterm_stops_the_restore_and_cleans_up(rig: Rig) -> None:
    rig.set_docker(hang=True)
    proc = rig.start()
    hanging = Path(f"{rig.state_file}.hanging")
    deadline = time.monotonic() + 20
    while not hanging.exists():
        assert proc.poll() is None and time.monotonic() < deadline
        time.sleep(0.05)
    assert len(rig.docker()["containers"]) == 2
    os.kill(proc.pid, signal.SIGTERM)  # the script only, not its children
    out, _ = proc.communicate(timeout=20)  # the stub would hang for 60 s
    assert proc.returncode == 143, out
    assert "stopped before every check ran" in out
    assert rig.last_check().endswith("failed, not every check ran")
    rig.assert_clean()


# --- choosing the snapshot ------------------------------------------------


def test_picks_the_newest_complete_snapshot(rig: Rig) -> None:
    rig.make_snapshot("20261220T093000Z", documents=1)
    rig.make_snapshot("20261222T093000Z.partial", documents=1)
    rig.make_snapshot("zz-notes", documents=1)
    code, out = rig.run()
    assert code == 0, out
    assert f"checking the local snapshot {NAME}\n" in out


def test_a_named_snapshot_is_used(rig: Rig) -> None:
    older = rig.make_snapshot("20261220T093000Z")
    code, out = rig.run(str(older))
    assert code == 0, out
    assert "checking the local snapshot 20261220T093000Z\n" in out


def test_no_or_unfinished_snapshot_fails(rig: Rig) -> None:
    partial = rig.snapshot.rename(rig.nightly / f"{NAME}.partial")
    code, out = rig.run()
    assert code == 1 and "no complete snapshot" in out
    code, out = rig.run(str(partial))
    assert code == 1 and "unfinished" in out
    assert rig.docker_verbs() == []


def test_missing_init_sql_fails_clearly(rig: Rig) -> None:
    moved = rig.init_sql.rename(rig.root / "elsewhere.sql")
    code, out = rig.run()
    assert code == 1
    assert f"init SQL is missing: {rig.init_sql}" in out
    assert rig.docker_verbs() == []
    code, out = rig.run(NOUS_RESTORE_INIT_SQL=str(moved))
    assert code == 0, out


def test_docker_down_fails(rig: Rig) -> None:
    rig.set_docker(down=True)
    code, out = rig.run()
    assert code == 1
    assert "docker is not reachable" in out


@pytest.mark.parametrize("args", [("--nope",), ("",), ("a", "b"), ("--offbox", "x")])
def test_usage(rig: Rig, args: tuple[str, ...]) -> None:
    code, out = rig.run(*args)
    assert code == 2
    assert out.startswith("usage:")


# --- --offbox -------------------------------------------------------------


def write_backup_env(rig: Rig, mode: int = 0o600) -> None:
    path = rig.root / ".env.backup"
    path.write_text("RESTIC_REPOSITORY=s3:example/bucket\nPOSTGRES_IMAGE=leaked\n")
    path.chmod(mode)


def test_offbox_restores_the_latest_push(rig: Rig, tmp_path: Path) -> None:
    write_backup_env(rig)
    away = tmp_path / "away" / NAME
    away.parent.mkdir()
    # Objects may carry any name, including the names of a snapshot's files.
    (rig.snapshot / "objects" / NAME).mkdir()
    (rig.snapshot / "objects" / NAME / "SHA256SUMS").write_text("")
    rig.edit_manifest("objects", "count", value=3)
    rig.snapshot.rename(away)
    code, out = rig.run("--offbox", STUB_OFFBOX=str(away))
    assert code == 0, out
    restic = [call for call in rig.calls() if call[0] == "restic"]
    assert len(restic) == 1
    assert restic[0][1:4] == ["s3:example/bucket", "restore", "latest"]
    assert "--host nous-home --tag nous-home" in " ".join(restic[0])
    # Nothing but the snapshot, so never the pushed env file, wherever it was.
    pattern = restic[0][restic[0].index("--include") + 1]
    assert fnmatch.fnmatchcase(NAME, pattern)
    assert not fnmatch.fnmatchcase(".env.nous-home", pattern)
    assert not any("leaked" in call for call in rig.calls())
    assert rig.last_check().endswith(f"offbox {NAME} passed")
    rig.assert_clean()


@pytest.mark.parametrize("mode", [None, 0o644, 0o400])
def test_offbox_needs_a_private_settings_file(rig: Rig, mode: int | None) -> None:
    if mode is not None:
        write_backup_env(rig, mode)
    code, out = rig.run("--offbox")
    assert code == 1
    assert ("is missing" if mode is None else "mode 600") in out
    assert rig.calls() == []


def test_offbox_restic_failure_hides_the_login(rig: Rig) -> None:
    write_backup_env(rig)
    code, out = rig.run("--offbox")
    assert code == 1
    assert "restic could not restore" in out
    assert "hunter2" not in out
    assert rig.docker_verbs() == []
    rig.assert_clean()
