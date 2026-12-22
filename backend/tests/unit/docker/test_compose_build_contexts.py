"""Static contract: every Compose build block names a Dockerfile it can build,
and the frontend allowlist sends only what that Dockerfile copies."""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]  # CI lint gate installs no types-PyYAML

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPOSE_DIR = REPO_ROOT / "config/docker-compose"
COMPOSE_FILE = COMPOSE_DIR / "docker-compose.yml"
BUILD_SERVICES = ("frontend", "backend", "celery-worker", "celery-beat")
# A file inside each folder COPY source that the build needs.
FOLDER_SAMPLES = {
    "frontend": "frontend/package.json",
    "packages/chat-runtime": "packages/chat-runtime/package.json",
}
EXCLUDED_SAMPLES = (
    ".worktrees/x/package.json",
    ".claude/worktrees/x/package.json",
    "backend/.venv/bin/python",
    "tmp_backup/x",
    "backend/src/main.py",
    "frontend/node_modules/x/index.js",
    "frontend/.next/cache/x",
    "frontend/.env.local",
)
# Trees the root .dockerignore drops wholesale; walking them adds nothing.
WALK_SKIP = {"node_modules", ".next", ".git", "dist"}

Rule = tuple[bool, re.Pattern[str]]


@pytest.fixture(autouse=True)
def _reset_compiled_graph_cache_unit() -> Iterator[None]:
    """Override the unit-wide reset: these tests only read repository files,
    and its import of the agent stack downloads a tiktoken encoding."""
    yield


def _build(service: str) -> dict[str, Any]:
    assert COMPOSE_FILE.is_file(), f"{COMPOSE_FILE} is missing"
    compose = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    services = compose.get("services") or {}
    assert service in services, f"{COMPOSE_FILE} has no {service} service"
    build = services[service].get("build")
    assert isinstance(build, dict), f"{service}: no build block"
    assert "context" in build, f"{service}: build block has no context"
    assert "dockerfile" in build, f"{service}: build block has no dockerfile"
    return build


def _context_dir(build: dict[str, Any]) -> str:
    # Compose resolves contexts against the file's folder without following
    # the frontend/backend symlinks there, so normpath rather than resolve.
    return os.path.normpath(os.path.join(COMPOSE_DIR, build["context"]))


def _frontend_paths() -> tuple[str, str]:
    """The frontend context and its Dockerfile, asserted to be a file."""
    build = _build("frontend")
    context = _context_dir(build)
    dockerfile = os.path.join(context, build["dockerfile"])
    assert os.path.isfile(dockerfile), f"frontend: {dockerfile} is not a file"
    return context, dockerfile


def _copy_sources(dockerfile: str) -> list[str]:
    """Context paths the Dockerfile's COPY/ADD lines read (not --from stages)."""
    text = Path(dockerfile).read_text(encoding="utf-8").replace("\\\n", " ")
    sources: list[str] = []
    for line in text.splitlines():
        words = line.split()
        if not words or words[0].upper() not in ("COPY", "ADD"):
            continue
        args = words[1:]
        if any(arg.startswith("--from=") for arg in args):
            continue
        # The last argument is the destination; flags precede the sources.
        sources += [arg for arg in args[:-1] if not arg.startswith("--")]
    return sources


def _regex(pattern: str) -> re.Pattern[str]:
    """Compile a .dockerignore pattern as Docker's patternmatcher does."""
    regex = ""
    index = 0
    while index < len(pattern):
        if pattern.startswith("**", index):
            index += 2
            if pattern.startswith("/", index):
                index += 1
            # "**" matches any number of path segments, including none.
            regex += ".*" if index == len(pattern) else "(?:.*/)?"
            continue
        char = pattern[index]
        if char == "*":
            regex += "[^/]*"
        elif char == "?":
            regex += "[^/]"
        else:
            regex += re.escape(char)
        index += 1
    return re.compile(regex)


def _rules(text: str) -> list[Rule]:
    """Parse .dockerignore text into ordered (re-include, pattern) rules."""
    rules: list[Rule] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        include = line.startswith("!")
        if include:
            line = line[1:].strip()
        line = posixpath.normpath(line)
        if len(line) > 1 and line.startswith("/"):
            line = line[1:]
        rules.append((include, _regex(line)))
    return rules


def _excluded(rules: list[Rule], path: str) -> bool:
    """Apply the rules in order: the last match wins, and a rule that matches
    a folder covers everything under it."""
    parts = path.strip("/").split("/")
    candidates = ["/".join(parts[: count + 1]) for count in range(len(parts))]
    excluded = False
    for include, regex in rules:
        if any(regex.fullmatch(candidate) for candidate in candidates):
            excluded = not include
    return excluded


def _read_rules(path: str) -> list[Rule]:
    assert os.path.isfile(path), f"{path} is missing"
    return _rules(Path(path).read_text(encoding="utf-8"))


def _allowlist(dockerfile: str) -> str:
    # BuildKit reads <Dockerfile>.dockerignore instead of the root .dockerignore.
    return f"{dockerfile}.dockerignore"


def test_default_compose_entrypoint_uses_the_canonical_directory() -> None:
    # Default Compose discovery prefers compose.yaml over docker-compose.yml.
    # A symlink alone resolves relative paths from the wrong directory.
    alias = REPO_ROOT / "docker-compose.yml"
    assert alias.is_symlink() and alias.resolve() == COMPOSE_FILE
    entry = REPO_ROOT / "compose.yaml"
    assert yaml.safe_load(entry.read_text(encoding="utf-8")) == {
        "include": [COMPOSE_FILE.relative_to(REPO_ROOT).as_posix()]
    }


@pytest.mark.parametrize("service", BUILD_SERVICES)
def test_build_dockerfile_exists_with_target_stage(service: str) -> None:
    build = _build(service)
    context = _context_dir(build)
    dockerfile = os.path.join(context, build["dockerfile"])

    assert Path(context) == REPO_ROOT, f"{service}: build context must be the repo root"
    assert os.path.isfile(dockerfile), f"{service}: {dockerfile} is not a file"

    target = build.get("target")
    if target:
        text = Path(dockerfile).read_text(encoding="utf-8")
        pattern = rf"^FROM\s+(?:--\S+\s+)*\S+\s+AS\s+{re.escape(target)}\s*(?:#.*)?$"
        assert re.search(
            pattern, text, re.MULTILINE | re.IGNORECASE
        ), f"{service}: no 'FROM ... AS {target}' stage in {dockerfile}"


def test_frontend_context_holds_workspace_files() -> None:
    context = _context_dir(_build("frontend"))

    for name in ("pnpm-lock.yaml", "pnpm-workspace.yaml"):
        assert os.path.isfile(
            os.path.join(context, name)
        ), f"frontend context {context} has no {name}"


def test_allowlist_re_includes_only_copy_sources() -> None:
    _, dockerfile = _frontend_paths()
    ignore = _allowlist(dockerfile)
    assert os.path.isfile(ignore), f"{ignore} is missing"
    lines = [
        line.strip()
        for line in Path(ignore).read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    assert lines[0] == "**", f"{ignore} must start by excluding everything"
    included = sorted(line[1:] for line in lines if line.startswith("!"))
    assert included == sorted(
        _copy_sources(dockerfile)
    ), f"{ignore} re-includes {included}, not the COPY sources of {dockerfile}"


def test_allowlist_includes_every_copy_source() -> None:
    context, dockerfile = _frontend_paths()
    rules = _read_rules(_allowlist(dockerfile))
    sources = _copy_sources(dockerfile)

    assert sources, f"no COPY sources found in {dockerfile}"
    for source in sources:
        assert not _excluded(rules, source), f"allowlist excludes COPY source {source}"
        folder = source.rstrip("/")
        if os.path.isdir(os.path.join(context, folder)):
            assert folder in FOLDER_SAMPLES, f"no sample file listed for {source}"
            sample = FOLDER_SAMPLES[folder]
            assert not _excluded(rules, sample), f"allowlist excludes {sample}"


@pytest.mark.parametrize("path", EXCLUDED_SAMPLES)
def test_allowlist_excludes_unrelated_trees(path: str) -> None:
    _, dockerfile = _frontend_paths()
    rules = _read_rules(_allowlist(dockerfile))

    assert _excluded(rules, path), f"allowlist sends {path}"


def test_later_rule_overrides_allowlist() -> None:
    _, dockerfile = _frontend_paths()
    rules = _read_rules(_allowlist(dockerfile))

    assert not _excluded(rules, "pnpm-lock.yaml"), "allowlist excludes pnpm-lock.yaml"
    assert _excluded(
        rules + _rules("pnpm-lock.yaml"), "pnpm-lock.yaml"
    ), "a later pnpm-lock.yaml rule leaves pnpm-lock.yaml included"


def test_allowlist_matches_root_dockerignore_inside_copy_trees() -> None:
    context, dockerfile = _frontend_paths()
    allowlist = _read_rules(_allowlist(dockerfile))
    root = _read_rules(os.path.join(context, ".dockerignore"))
    folders = [
        source.rstrip("/")
        for source in _copy_sources(dockerfile)
        if os.path.isdir(os.path.join(context, source))
    ]

    assert folders, f"no folder COPY sources found in {dockerfile}"
    checked = 0
    differing: list[str] = []
    for folder in folders:
        for dirpath, dirnames, filenames in os.walk(os.path.join(context, folder)):
            dirnames[:] = [name for name in dirnames if name not in WALK_SKIP]
            for name in filenames:
                path = os.path.relpath(os.path.join(dirpath, name), context)
                path = path.replace(os.sep, "/")
                checked += 1
                if _excluded(allowlist, path) != _excluded(root, path):
                    differing.append(path)

    assert checked, f"no files found under {folders}"
    assert not differing, f"allowlist and root .dockerignore differ on {differing}"
