"""Guard Loki's local monitoring-network boundary and consumer routes."""

from pathlib import Path
from typing import Any, cast

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
MONITORING_DIR = REPO_ROOT / "monitoring"


def _load_yaml(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(path.read_text(encoding="utf-8")))


def test_loki_stays_internal_and_keeps_its_monitoring_consumers() -> None:
    compose = _load_yaml(MONITORING_DIR / "docker-compose.monitoring.yml")
    services = compose["services"]
    loki = services["loki"]

    assert "ports" not in loki
    assert "monitoring" in loki["networks"]
    assert "./data/loki:/loki" in loki["volumes"]
    assert "http://localhost:3100/ready" in loki["healthcheck"]["test"]
    for service_name in ("grafana", "promtail", "otel-collector"):
        assert "monitoring" in services[service_name]["networks"]

    datasources = _load_yaml(
        MONITORING_DIR / "grafana/provisioning/datasources/datasources.yml"
    )["datasources"]
    loki_datasource = next(source for source in datasources if source["uid"] == "loki")
    assert loki_datasource["url"] == "http://loki:3100"

    promtail = _load_yaml(MONITORING_DIR / "promtail-config.yml")
    assert promtail["clients"][0]["url"] == "http://loki:3100/loki/api/v1/push"

    otel = _load_yaml(MONITORING_DIR / "otel-collector-config.yaml")
    assert otel["exporters"]["loki"]["endpoint"] == (
        "http://loki:3100/loki/api/v1/push"
    )
    assert "loki" in otel["service"]["pipelines"]["logs"]["exporters"]


def test_setup_does_not_advertise_or_preflight_loki_host_port() -> None:
    setup = (MONITORING_DIR / "setup.sh").read_text(encoding="utf-8")
    preflight = next(line for line in setup.splitlines() if "ports=(" in line)

    assert "3100" not in preflight
    assert "http://localhost:3100" not in setup
    assert 'echo "  Grafana:' in setup
    env_example = (MONITORING_DIR / ".env.example").read_text(encoding="utf-8")
    assert "LOKI_PORT=" not in env_example


def test_legacy_websocket_compose_does_not_publish_loki() -> None:
    compose = _load_yaml(
        REPO_ROOT / "config/docker-compose/docker-compose.websocket.yml"
    )
    loki = compose["services"]["loki"]

    assert "ports" not in loki
    assert "multimodal-rag-network" in loki["networks"]
