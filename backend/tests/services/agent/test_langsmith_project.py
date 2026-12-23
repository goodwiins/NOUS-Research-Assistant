"""LangSmith project name is derived authoritatively from the deploy env.

Guards the fix for trace fragmentation: a stale externally-injected
LANGSMITH_PROJECT (e.g. an old Infisical rag-agent-dev-local) must NOT win for
a recognised deploy env — the project is forced to rag-agent-{dev|staging|prod}.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from unittest.mock import patch

import pytest

from src.services.agent.observability import _normalize_deploy_env, configure_langsmith

pytestmark = pytest.mark.usefixtures("isolated_langsmith_env")


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("dev", "dev"),
        ("development", "dev"),
        ("staging", "staging"),
        ("stage", "staging"),
        ("prod", "prod"),
        ("production", "prod"),
        ("PRODUCTION", "prod"),
        ("", None),
        ("test", None),
        ("ci", None),
    ],
)
def test_normalize_deploy_env(monkeypatch, raw, expected):
    monkeypatch.delenv("DEPLOY_ENV", raising=False)
    monkeypatch.setenv("ENVIRONMENT", raw)
    assert _normalize_deploy_env() == expected


@pytest.mark.unit
def test_stale_project_overridden_for_known_env(monkeypatch):
    monkeypatch.setenv("LANGSMITH_API_KEY", "test-key")
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("DEPLOY_ENV", raising=False)
    monkeypatch.delenv("LANGSMITH_PROJECT_OVERRIDE", raising=False)
    # A stale injected value that previously fragmented traces:
    monkeypatch.setenv("LANGSMITH_PROJECT", "rag-agent-dev-local")
    monkeypatch.setenv("LANGCHAIN_PROJECT", "rag-agent-dev-local")

    configure_langsmith()

    assert os.environ["LANGSMITH_PROJECT"] == "rag-agent-dev"
    assert os.environ["LANGCHAIN_PROJECT"] == "rag-agent-dev"


@pytest.mark.unit
def test_production_env_maps_to_prod_project(monkeypatch):
    monkeypatch.setenv("LANGSMITH_API_KEY", "test-key")
    monkeypatch.delenv("DEPLOY_ENV", raising=False)
    monkeypatch.delenv("LANGSMITH_PROJECT_OVERRIDE", raising=False)
    monkeypatch.delenv("LANGSMITH_PROJECT", raising=False)
    monkeypatch.delenv("LANGCHAIN_PROJECT", raising=False)
    for key in (
        "LANGCHAIN_HIDE_INPUTS",
        "LANGCHAIN_HIDE_OUTPUTS",
        "LANGSMITH_HIDE_INPUTS",
        "LANGSMITH_HIDE_OUTPUTS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")

    configure_langsmith()

    assert os.environ["LANGSMITH_PROJECT"] == "rag-agent-prod"
    for key in (
        "LANGCHAIN_HIDE_INPUTS",
        "LANGCHAIN_HIDE_OUTPUTS",
        "LANGSMITH_HIDE_INPUTS",
        "LANGSMITH_HIDE_OUTPUTS",
    ):
        assert os.environ[key] == "true"


@pytest.mark.unit
def test_override_always_wins(monkeypatch):
    monkeypatch.setenv("LANGSMITH_API_KEY", "test-key")
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("DEPLOY_ENV", raising=False)
    monkeypatch.setenv("LANGSMITH_PROJECT_OVERRIDE", "my-branch-project")

    configure_langsmith()

    assert os.environ["LANGSMITH_PROJECT"] == "my-branch-project"


@pytest.mark.unit
def test_unknown_env_honours_explicit_value(monkeypatch):
    monkeypatch.setenv("LANGSMITH_API_KEY", "test-key")
    monkeypatch.setenv("ENVIRONMENT", "test")  # unrecognised → None
    monkeypatch.delenv("DEPLOY_ENV", raising=False)
    monkeypatch.delenv("LANGSMITH_PROJECT_OVERRIDE", raising=False)
    monkeypatch.setenv("LANGSMITH_PROJECT", "rag-agent-evals")

    configure_langsmith()

    assert os.environ["LANGSMITH_PROJECT"] == "rag-agent-evals"


@pytest.fixture
def agent_env(isolated_langsmith_env: None) -> Iterator[None]:
    from langsmith import utils

    with patch.dict(os.environ, clear=True):
        os.environ.update(
            ENVIRONMENT="development",
            LANGSMITH_AGENT_ID="nous",
            LANGSMITH_AGENT_ENVIRONMENT="development",
            LANGSMITH_API_KEY="test-key",
        )
        utils.get_env_var.cache_clear()
        yield
    utils.get_env_var.cache_clear()


@pytest.mark.usefixtures("agent_env")
@pytest.mark.parametrize(
    "deploy, target", [("dev", "development"), ("prod", "production")]
)
def test_agent_address_replaces_stale_projects(
    monkeypatch: pytest.MonkeyPatch, deploy: str, target: str
) -> None:
    from langsmith import address, utils

    monkeypatch.setenv("ENVIRONMENT", deploy)
    monkeypatch.setenv("LANGSMITH_AGENT_ENVIRONMENT", target)
    monkeypatch.setenv("LANGSMITH_PROJECT_OVERRIDE", "old-override")
    monkeypatch.setenv("LANGCHAIN_SESSION", "old-session")
    monkeypatch.setenv("LANGSMITH_PROJECT", "old-project")
    assert utils.get_tracer_project() == "old-project"
    configure_langsmith()
    configure_langsmith()
    assert address.resolve_destination() == (
        None,
        address.agent_address("nous", target),
    )
    assert os.environ["LANGSMITH_ENDPOINT"] == "https://aws.api.smith.langchain.com"
    assert os.environ["LANGSMITH_HIDE_INPUTS"] == "true"
    assert os.environ["LANGSMITH_HIDE_OUTPUTS"] == "true"


@pytest.mark.usefixtures("agent_env")
@pytest.mark.parametrize("target", ["", "production", "invalid"])
def test_bad_address_does_not_trace_to_a_fallback(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    from langsmith import utils

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_AGENT_ENVIRONMENT", target)
    assert utils.tracing_is_enabled()
    configure_langsmith()
    assert not utils.tracing_is_enabled()


@pytest.mark.usefixtures("agent_env")
def test_graph_entrypoint_supports_explicit_oauth_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langsmith import address

    from src.services.agent.graph import create_graph

    monkeypatch.delenv("LANGSMITH_API_KEY")
    monkeypatch.setenv("LANGSMITH_PROFILE", "nous-aws")
    graph = create_graph()
    assert "preprocessing_node" in graph.nodes
    assert os.environ["LANGSMITH_TRACING"] == "true"
    assert "LANGCHAIN_API_KEY" not in os.environ
    assert address.resolve_destination() == (
        None,
        address.agent_address("nous", "development"),
    )


@pytest.mark.usefixtures("agent_env")
def test_explicit_opt_out_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    from langsmith import utils

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    configure_langsmith()
    assert not utils.tracing_is_enabled()


@pytest.mark.usefixtures("agent_env")
@pytest.mark.parametrize("modern", [None, "https://aws.api.smith.langchain.com"])
def test_agent_endpoint_preserves_explicit_cloud(
    monkeypatch: pytest.MonkeyPatch, modern: str | None
) -> None:
    legacy = "https://api.smith.langchain.com"
    monkeypatch.setenv("LANGCHAIN_ENDPOINT", legacy)
    if modern:
        monkeypatch.setenv("LANGSMITH_ENDPOINT", modern)
    configure_langsmith()
    assert os.environ["LANGSMITH_ENDPOINT"] == (modern or legacy)
    assert os.environ["LANGCHAIN_ENDPOINT"] == (modern or legacy)
