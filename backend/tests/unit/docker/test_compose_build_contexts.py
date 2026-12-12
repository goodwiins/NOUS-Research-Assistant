"""Static contract: every Compose build block names a Dockerfile it can build."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]  # CI lint gate installs no types-PyYAML

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPOSE_DIR = REPO_ROOT / "config/docker-compose"
COMPOSE_FILE = COMPOSE_DIR / "docker-compose.yml"
BUILD_SERVICES = ("frontend", "backend", "celery-worker", "celery-beat")


def _build(service: str) -> dict[str, str]:
    compose = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    build: dict[str, str] = compose["services"][service]["build"]
    return build


def _context_dir(build: dict[str, str]) -> str:
    # Compose resolves contexts against the file's folder without following
    # the frontend/backend symlinks there, so normpath rather than resolve.
    return os.path.normpath(os.path.join(COMPOSE_DIR, build["context"]))


@pytest.mark.parametrize("service", BUILD_SERVICES)
def test_build_dockerfile_exists_with_target_stage(service: str) -> None:
    build = _build(service)
    dockerfile = os.path.join(_context_dir(build), build["dockerfile"])

    assert os.path.isfile(dockerfile), f"{service}: {dockerfile} is not a file"

    target = build.get("target")
    if target:
        text = Path(dockerfile).read_text(encoding="utf-8")
        pattern = rf"^FROM\s+\S+\s+AS\s+{re.escape(target)}\s*$"
        assert re.search(
            pattern, text, re.MULTILINE | re.IGNORECASE
        ), f"{service}: no 'FROM ... AS {target}' stage in {dockerfile}"


def test_frontend_context_holds_workspace_files() -> None:
    context = _context_dir(_build("frontend"))

    for name in ("pnpm-lock.yaml", "pnpm-workspace.yaml"):
        assert os.path.isfile(
            os.path.join(context, name)
        ), f"frontend context {context} has no {name}"
