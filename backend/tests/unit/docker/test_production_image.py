"""Static contract for the production image's stages and system packages."""

from __future__ import annotations

import re
from pathlib import Path

import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[4]
DOCKERFILE = REPO_ROOT / "backend/docker/Dockerfile.prod"
DEPENDABOT = REPO_ROOT / ".github/dependabot.yml"

PINNED_BASE = re.compile(r"^python:3\.11-slim@sha256:[0-9a-f]{64}$")
RUNTIME_PACKAGES = {
    "curl",
    "procps",
    "tesseract-ocr",
    "tesseract-ocr-eng",
    "libglib2.0-0",
    "libsm6",
    "libxext6",
    "libxrender1",
    "libgomp1",
    "libgl1",
    "libmagic1",
    # psycopg 3 (pure Python) loads the system libpq at import time.
    "libpq5",
    "libpango-1.0-0",
    "libpangoft2-1.0-0",
    "libharfbuzz-subset0",
    "fonts-dejavu-core",
}
BUILD_PACKAGES = {
    "build-essential",
    "gcc",
    "g++",
    "make",
    "git",
    "wget",
    "netcat-openbsd",
}


def _instructions(text: str) -> list[str]:
    """Join continuation lines and drop comments and blank lines."""
    instructions: list[str] = []
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not current and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        instructions.append(current + line)
        current = ""
    if current:
        instructions.append(current)
    return instructions


def _stages(text: str) -> dict[str, tuple[str, list[str]]]:
    """Map each stage name to (FROM image, instructions in that stage)."""
    stages: dict[str, tuple[str, list[str]]] = {}
    body: list[str] | None = None
    for instruction in _instructions(text):
        match = re.match(r"FROM\s+(\S+)\s+AS\s+(\S+)$", instruction, re.IGNORECASE)
        if match:
            body = []
            stages[match.group(2)] = (match.group(1), body)
        elif instruction.upper().startswith("FROM "):
            raise AssertionError(f"unnamed stage: {instruction}")
        elif body is not None:
            body.append(instruction)
    return stages


def _chain(stages: dict[str, tuple[str, list[str]]], name: str) -> list[str]:
    """Stage names from ``name`` back to the stage built on the external image."""
    chain = [name]
    while stages[chain[-1]][0] in stages:
        chain.append(stages[chain[-1]][0])
    return chain


def _apt_packages(instructions: list[str]) -> set[str]:
    packages: set[str] = set()
    for instruction in instructions:
        if not instruction.startswith("RUN "):
            continue
        for command in re.split(r"&&|;", instruction):
            words = command.split()
            if "apt-get" not in words or "install" not in words:
                continue
            args = words[words.index("install") + 1 :]
            packages.update(word for word in args if not word.startswith("-"))
    return packages


def _load() -> dict[str, tuple[str, list[str]]]:
    return _stages(DOCKERFILE.read_text(encoding="utf-8"))


def test_python_base_is_pinned_by_digest_once() -> None:
    stages = _load()
    external = [image for image, _ in stages.values() if image not in stages]

    assert len(external) == 1, external
    assert PINNED_BASE.match(external[0]), external[0]
    names = list(stages)
    for index, (image, _) in enumerate(stages.values()):
        if image in stages:
            assert image in names[:index], f"{names[index]} uses later stage {image}"


def test_runtime_chain_installs_runtime_packages() -> None:
    stages = _load()
    installed = set().union(
        *(_apt_packages(stages[name][1]) for name in _chain(stages, "production"))
    )

    assert RUNTIME_PACKAGES <= installed, sorted(RUNTIME_PACKAGES - installed)


def test_build_tools_are_installed_in_dependencies_stage() -> None:
    assert "build-essential" in _apt_packages(_load()["dependencies"][1])


def test_runtime_chain_has_no_build_tools() -> None:
    stages = _load()
    for name in _chain(stages, "production"):
        installed = _apt_packages(stages[name][1])
        forbidden = {
            package
            for package in installed
            if package in BUILD_PACKAGES or package.endswith("-dev")
        }
        assert not forbidden, f"stage {name} installs {sorted(forbidden)}"


def test_dependabot_keeps_python_base_on_its_minor() -> None:
    config = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))
    entries = [
        entry
        for entry in config["updates"]
        if entry["package-ecosystem"] == "docker"
        and entry["directory"] == "/backend/docker"
    ]

    assert len(entries) == 1, entries
    rules = [
        rule
        for rule in entries[0].get("ignore", [])
        if rule["dependency-name"] == "python"
    ]
    assert len(rules) == 1, entries[0].get("ignore")
    assert "versions" not in rules[0], rules[0]
    assert set(rules[0].get("update-types", [])) == {
        "version-update:semver-major",
        "version-update:semver-minor",
    }, rules[0]
