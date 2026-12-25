"""The backend ships one image, built from backend/docker/Dockerfile.prod (GOO-485).

Every build surface that names a backend Dockerfile must name a file that
exists, and the local Compose stacks must run Celery from that same image.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parents[4]
DOCKER_DIR = REPO_ROOT / "backend/docker"
BAKE = REPO_ROOT / "docker-bake.hcl"
COMPOSE_DIR = REPO_ROOT / "config/docker-compose"
PROD_DOCKERFILE = "backend/docker/Dockerfile.prod"

KEPT_FILES = {
    "Dockerfile.prod",
    "start-production.sh",
    "Dockerfile.lint",
    "Dockerfile.lint.dockerignore",
}


def _compose_services(name: str) -> dict[str, Any]:
    loaded = yaml.safe_load((COMPOSE_DIR / name).read_text(encoding="utf-8"))
    services = loaded["services"]
    assert isinstance(services, dict)
    return services


def _environment(service: dict[str, Any]) -> dict[str, str]:
    env: dict[str, str] = {}
    for entry in service.get("environment", []):
        key, _, value = str(entry).partition("=")
        env[key] = value
    return env


def test_backend_docker_dir_holds_only_the_kept_files() -> None:
    present = {path.name for path in DOCKER_DIR.iterdir()}
    assert present == KEPT_FILES


def test_bake_targets_and_groups_resolve() -> None:
    contents = BAKE.read_text(encoding="utf-8")
    dockerfiles = re.findall(r'^\s*dockerfile\s*=\s*"([^"]+)"', contents, re.M)
    assert dockerfiles, "docker-bake.hcl names no Dockerfile"
    missing = [path for path in dockerfiles if not (REPO_ROOT / path).is_file()]
    assert not missing, f"docker-bake.hcl names missing Dockerfiles: {missing}"

    targets = set(re.findall(r'^target "([^"]+)"', contents, re.M))
    groups = set(re.findall(r'^group "([^"]+)"', contents, re.M))
    for body in re.findall(r"^\s*targets\s*=\s*\[([^\]]*)\]", contents, re.M):
        for name in re.findall(r'"([^"]+)"', body):
            assert name in targets | groups, f"bake group names unknown {name!r}"


def test_development_compose_builds_the_production_image() -> None:
    services = _compose_services("docker-compose.development.yml")
    for name in ("backend", "celery-worker", "celery-beat", "flower"):
        build = services[name]["build"]
        assert build == {"context": ".", "dockerfile": PROD_DOCKERFILE}, name

    # Dockerfile.prod's entrypoint runs gunicorn and ignores its arguments.
    for name in ("celery-worker", "celery-beat", "flower"):
        assert services[name]["entrypoint"] == [], name
    assert "entrypoint" not in services["backend"]
    assert "command" not in services["backend"]

    backend_env = _environment(services["backend"])
    assert backend_env["GUNICORN_MAX_REQUESTS"] == "0"
    for name in ("backend", "celery-worker"):
        env = _environment(services[name])
        assert services[name]["user"], name
        assert env["HOME"].startswith("/tmp/"), name
        assert env["HF_HOME"].startswith("/tmp/"), name

    assert "--schedule=/tmp/" in services["celery-beat"]["command"]


def test_compose_backend_services_build_the_production_image() -> None:
    services = _compose_services("docker-compose.yml")
    for name in ("backend", "celery-worker", "celery-beat"):
        build = services[name]["build"]
        assert build["dockerfile"] == PROD_DOCKERFILE, name
        assert build["target"] == "production", name
    for name in ("celery-worker", "celery-beat"):
        assert services[name]["entrypoint"] == [], name
        assert "celery_app" in services[name]["command"], name


def test_nous_home_deep_reader_is_opt_in_and_backend_only() -> None:
    services = _compose_services("docker-compose.nous-home.yml")
    backend = services["backend"]
    assert backend["build"]["args"]["NOUS_HOME_DEEP_RESEARCH"] == (
        "${AGENT_DEEP_RESEARCH_ENABLED:-false}"
    )
    assert backend["environment"]["PYTHONUSERBASE"] == "/opt/nous-deep"
    for name in ("celery-worker", "celery-beat"):
        assert services[name]["image"] == backend["image"]
        assert "PYTHONUSERBASE" not in services[name]["environment"]
