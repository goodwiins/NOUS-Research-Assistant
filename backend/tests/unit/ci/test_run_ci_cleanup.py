"""run-ci.sh arms its Docker cleanup only once CI setup begins (GOO-1088).

These run a copy of the real ``run-ci.sh``, ``scripts/ci/utils.sh`` and
``scripts/ci/detect-changes.sh`` with a stub ``scripts/ci/stages.sh`` in a
throwaway git repository. The child ``PATH`` holds only logging
``docker``/``docker-compose`` fakes and links to a few host tools, and both
names are checked to resolve to the fakes before the script starts. Help and usage errors must never reach the cleanup's
``compose down -v``/``stop``/``rm``; a run that reaches setup still does.
Nothing here calls real Docker.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[4]
RUN_CI = REPO_ROOT / "run-ci.sh"
SOURCED = ("scripts/ci/utils.sh", "scripts/ci/detect-changes.sh")

ALL_STAGES = (
    "lint-backend",
    "lint-frontend",
    "unit-tests",
    "security-scan",
    "frontend-tests",
    "resilience-tests",
    "integration-tests",
    "api-contract-tests",
    "e2e-tests",
)
USAGE = "Usage: ./run-ci.sh [OPTIONS] [STAGE...]"
CLEANING = "Cleaning up..."
PROBE = "docker compose version"
CLEANUP_CALLS = (
    "docker compose -p rag_local_ci -f docker-compose.ci.yml down -v --remove-orphans",
    "docker stop backend-local-ci frontend-local-ci",
    "docker rm backend-local-ci frontend-local-ci",
)
# Bash reads these at startup, so an inherited one could put another docker
# ahead of the fakes (BASH_ENV changing PATH, an exported docker function).
SHELL_HOOKS = ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "CDPATH")
# The host programs run-ci.sh and the helpers it sources run on these paths.
# The child PATH holds links to these and the fakes, never a host PATH entry,
# so no host docker can be found.
HOST_TOOLS = ("git", "date", "grep", "head", "tail", "cat", "awk")


def _clean_env(**extra: str) -> dict[str, str]:
    """os.environ without Bash startup hooks, exported functions or GIT_*."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in SHELL_HOOKS and not key.startswith(("BASH_FUNC_", "GIT_"))
    }
    env.update(extra)
    return env


def _bash_ok(candidate: str) -> bool:
    try:
        result = subprocess.run(
            [candidate, "-c", 'echo "${BASH_VERSINFO[0]} ${BASH_VERSINFO[1]}"'],
            env=_clean_env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except OSError:
        return False
    parts = result.stdout.split()
    if result.returncode != 0 or len(parts) != 2:
        return False
    return (int(parts[0]), int(parts[1])) >= (4, 3)


def _find_bash() -> str | None:
    """RUN_CI_BASH, then bash on PATH, then the usual Homebrew locations."""
    candidates = [
        os.environ.get("RUN_CI_BASH"),
        shutil.which("bash"),
        "/opt/homebrew/bin/bash",
        "/usr/local/bin/bash",
    ]
    for candidate in candidates:
        found = shutil.which(candidate) if candidate else None
        if found and _bash_ok(os.path.abspath(found)):
            return os.path.abspath(found)
    return None


BASH = _find_bash()

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")
needs_bash = pytest.mark.skipif(
    BASH is None,
    reason="run-ci.sh needs Bash >= 4.3; set RUN_CI_BASH to one",
)


@dataclass
class Run:
    returncode: int
    output: str
    docker: list[str]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_clean_env(),
        check=True,
        capture_output=True,
    )


def _stub_stages(fail: bool) -> str:
    status = 1 if fail else 0
    lines = ["#!/usr/bin/env bash"]
    for stage in ALL_STAGES:
        func = "stage_" + stage.replace("-", "_")
        lines.append(f'{func}() {{ echo "stub {func}"; return {status}; }}')
    return "\n".join(lines) + "\n"


def _checkout(root: Path, *, fail: bool = False, git: bool = True) -> Path:
    (root / "scripts" / "ci").mkdir(parents=True)
    shutil.copy2(RUN_CI, root / "run-ci.sh")
    for rel in SOURCED:
        shutil.copy2(REPO_ROOT / rel, root / rel)
    (root / "scripts" / "ci" / "stages.sh").write_text(
        _stub_stages(fail), encoding="utf-8"
    )
    if git:
        _git(root, "init", "-q")
    return root


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _checkout(tmp_path.resolve() / "checkout")


def _fakes(tmp_path: Path) -> Path:
    assert BASH is not None
    bin_dir = tmp_path / "fakes"
    bin_dir.mkdir(exist_ok=True)
    for tool in ("docker", "docker-compose"):
        fake = bin_dir / tool
        fake.write_text(
            f"#!{BASH}\n"
            f'printf "%s\\n" "{tool} $*" >> "$FAKE_DOCKER_LOG"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
    return bin_dir


def _host_tools(tmp_path: Path) -> Path:
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    for tool in HOST_TOOLS:
        found = shutil.which(tool)
        link = tools / tool
        if found and not link.is_symlink():
            link.symlink_to(found)
    return tools


def _child_path(tmp_path: Path) -> tuple[Path, str]:
    fakes = _fakes(tmp_path)
    return fakes, f"{fakes}{os.pathsep}{_host_tools(tmp_path)}"


def _assert_fakes_resolve(env: dict[str, str], fakes: Path) -> None:
    """Abort before run-ci.sh starts unless both names resolve to the fakes."""
    assert BASH is not None
    probe = subprocess.run(
        [BASH, "-c", "command -v docker; command -v docker-compose"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    expected = [str(fakes / "docker"), str(fakes / "docker-compose")]
    if probe.stdout.splitlines() != expected:
        pytest.fail(
            f"aborted before run-ci.sh: docker resolves to {probe.stdout.split()},"
            f" not the fakes {expected}",
            pytrace=False,
        )


def run_ci(
    cwd: Path, tmp_path: Path, *args: str, env: dict[str, str] | None = None
) -> Run:
    assert BASH is not None
    log = tmp_path / "docker.log"
    fakes, path = _child_path(tmp_path)
    child_env = _clean_env(
        PATH=path,
        FAKE_DOCKER_LOG=str(log),
        NO_COLOR="1",
        **(env or {}),
    )
    _assert_fakes_resolve(child_env, fakes)
    result = subprocess.run(
        [BASH, "run-ci.sh", *args],
        cwd=cwd,
        env=child_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    docker = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return Run(result.returncode, result.stdout + result.stderr, docker)


def _assert_help(run: Run) -> None:
    assert run.returncode == 0, run.output
    assert USAGE in run.output
    for stage in ALL_STAGES:
        assert stage in run.output
    assert "EXIT CODES:" in run.output
    assert CLEANING not in run.output
    assert run.docker == []


def _assert_no_cleanup(run: Run) -> None:
    assert run.returncode == 2, run.output
    assert CLEANING not in run.output
    for call in run.docker:
        assert "down" not in call.split(), run.docker
        assert not call.startswith(("docker stop", "docker rm")), run.docker
    assert all(call == PROBE for call in run.docker), run.docker


def _assert_cleanup(run: Run) -> None:
    assert CLEANING in run.output
    for call in CLEANUP_CALLS:
        assert call in run.docker, run.docker


def test_the_only_trap_is_armed_between_parse_args_and_cleanup_stale() -> None:
    """Pins the signal list too: no test sends INT or TERM for real."""
    lines = [line.strip() for line in RUN_CI.read_text(encoding="utf-8").splitlines()]
    traps = [i for i, line in enumerate(lines) if line.startswith("trap ")]
    assert [lines[i] for i in traps] == ["trap cleanup EXIT INT TERM"]
    main = lines.index("main() {")
    parse = lines.index('parse_args "$@"', main)
    stale = lines.index("cleanup_stale", main)
    assert parse < traps[0] < stale


@needs_bash
@needs_git
def test_help_calls_no_docker(repo: Path, tmp_path: Path) -> None:
    _assert_help(run_ci(repo, tmp_path, "--help"))


@needs_bash
@needs_git
def test_short_help_calls_no_docker_and_matches_help(
    repo: Path, tmp_path: Path
) -> None:
    short = run_ci(repo, tmp_path, "-h")
    _assert_help(short)
    assert short.output == run_ci(repo, tmp_path, "--help").output


@needs_bash
@needs_git
def test_an_unknown_option_exits_2_without_cleanup(repo: Path, tmp_path: Path) -> None:
    run = run_ci(repo, tmp_path, "--bogus")

    assert "ERROR: Unknown option '--bogus'" in run.output
    _assert_no_cleanup(run)


@needs_bash
@needs_git
def test_combined_modes_exit_2_without_cleanup(repo: Path, tmp_path: Path) -> None:
    run = run_ci(repo, tmp_path, "--quick", "--backend")

    assert "Cannot combine" in run.output
    _assert_no_cleanup(run)


@needs_bash
@needs_git
def test_outside_a_git_repo_exits_2_without_docker(tmp_path: Path) -> None:
    base = tmp_path.resolve()
    folder = _checkout(base / "not-a-repo", git=False)
    ceiling = os.pathsep.join(sorted({str(base), str(tmp_path)}))

    run = run_ci(folder, tmp_path, env={"GIT_CEILING_DIRECTORIES": ceiling})

    assert run.returncode == 2, run.output
    assert "ERROR: Not inside a git repository" in run.output
    assert run.docker == []


@needs_bash
@needs_git
def test_a_passing_run_still_cleans_up(repo: Path, tmp_path: Path) -> None:
    run = run_ci(repo, tmp_path, "lint-backend")

    assert run.returncode == 0, run.output
    assert "stub stage_lint_backend" in run.output
    _assert_cleanup(run)


@needs_bash
@needs_git
def test_a_failing_run_still_cleans_up(tmp_path: Path) -> None:
    root = _checkout(tmp_path.resolve() / "checkout", fail=True)

    run = run_ci(root, tmp_path, "lint-backend")

    assert run.returncode == 1, run.output
    assert "stub stage_lint_backend" in run.output
    _assert_cleanup(run)


@needs_bash
@needs_git
def test_inherited_bash_hooks_cannot_bypass_the_fakes(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A BASH_ENV that prepends PATH, or an exported docker function, would
    beat the fakes; the child must start without them."""
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    hit = tmp_path / "decoy.log"
    (decoy / "docker").write_text(
        f'#!{BASH}\necho "decoy $*" >> "{hit}"\nexit 0\n',
        encoding="utf-8",
    )
    (decoy / "docker").chmod(0o755)
    bash_env = tmp_path / "bash_env.sh"
    bash_env.write_text(f'export PATH="{decoy}:$PATH"\n', encoding="utf-8")
    monkeypatch.setenv("BASH_ENV", str(bash_env))
    monkeypatch.setenv("BASH_FUNC_docker%%", f'() {{ echo "func $*" >> "{hit}"; }}')

    run = run_ci(repo, tmp_path, "lint-backend")

    assert run.returncode == 0, run.output
    assert not hit.exists(), hit.read_text(encoding="utf-8")
    _assert_cleanup(run)


@needs_bash
def test_the_child_path_holds_only_the_fakes_and_host_tools(tmp_path: Path) -> None:
    fakes, path = _child_path(tmp_path)
    tools = tmp_path / "tools"

    assert path.split(os.pathsep) == [str(fakes), str(tools)]
    assert sorted(p.name for p in fakes.iterdir()) == ["docker", "docker-compose"]
    assert {p.name for p in tools.iterdir()} <= set(HOST_TOOLS)


@needs_bash
@needs_git
def test_a_colon_in_the_fakes_path_aborts_before_run_ci_starts(
    repo: Path, tmp_path: Path
) -> None:
    """PATH would split the fakes folder in two, so docker would not resolve
    to a fake; the run must stop before run-ci.sh starts."""
    split = tmp_path / "ci:smoke"
    split.mkdir()

    with pytest.raises(pytest.fail.Exception, match="aborted before run-ci.sh"):
        run_ci(repo, split, "lint-backend")

    assert not (split / "docker.log").exists()
