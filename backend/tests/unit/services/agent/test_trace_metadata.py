"""Bounded, allow-listed metadata for root LangSmith traces."""

from uuid import UUID

import pytest

from src.services.agent.trace_metadata import (
    LS_MESSAGE_VIEW_EXCLUDE,
    TraceSource,
    build_trace_metadata,
    internal_llm_config,
)

pytestmark = pytest.mark.unit

QA_UUID = "8f14e45f-ceea-467f-9575-3c1a2b6d9e01"


def test_build_trace_metadata_emits_all_identifiers_and_release_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_SHA", "sha-123")
    monkeypatch.setenv("APP_VERSION", "fallback-version")
    monkeypatch.setenv("IMAGE_TAG", "backend-456")
    monkeypatch.delenv("EVAL_QA_USER_IDS", raising=False)

    assert build_trace_metadata(
        trace_source=TraceSource.GRAPH,
        user_id="user-1",
        org_id="org-1",
        thread_id="thread-1",
        request_id="request-1",
        agent_run_id="run-1",
        user_message_id="message-1",
        client_message_id="client-1",
    ) == {
        "trace_source": "graph",
        "traffic": "user",
        "user_id": "user-1",
        "org_id": "org-1",
        "thread_id": "thread-1",
        "request_id": "request-1",
        "agent_run_id": "run-1",
        "user_message_id": "message-1",
        "client_message_id": "client-1",
        "deployment_sha": "sha-123",
        "image_tag": "backend-456",
    }


def test_build_trace_metadata_falls_back_to_app_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GIT_SHA", raising=False)
    monkeypatch.setenv("APP_VERSION", "app-version-789")
    monkeypatch.delenv("IMAGE_TAG", raising=False)

    assert (
        build_trace_metadata(trace_source=TraceSource.GRAPH)["deployment_sha"]
        == "app-version-789"
    )


def test_build_trace_metadata_whitespace_git_sha_falls_back_to_stripped_app_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_SHA", "   \t")
    monkeypatch.setenv("APP_VERSION", "  app-version-789  ")

    assert (
        build_trace_metadata(trace_source=TraceSource.GRAPH)["deployment_sha"]
        == "app-version-789"
    )


def test_build_trace_metadata_omits_missing_and_empty_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("GIT_SHA", "APP_VERSION", "IMAGE_TAG"):
        monkeypatch.delenv(name, raising=False)

    metadata = build_trace_metadata(
        trace_source=TraceSource.GRAPH,
        user_id=None,
        org_id="",
        thread_id=None,
        request_id="request-1",
        agent_run_id=None,
        user_message_id=None,
        client_message_id=None,
    )

    assert metadata == {"trace_source": "graph", "request_id": "request-1"}
    assert "None" not in metadata.values()


def test_build_trace_metadata_bounds_every_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_SHA", "s" * 200)
    monkeypatch.setenv("IMAGE_TAG", "i" * 200)

    metadata = build_trace_metadata(
        trace_source=TraceSource.GRAPH,
        user_id="u" * 200,
        org_id="o" * 200,
        thread_id="t" * 200,
        request_id="q" * 200,
        agent_run_id="r" * 200,
        user_message_id="m" * 200,
        client_message_id="c" * 200,
    )

    assert metadata
    assert metadata["trace_source"] == TraceSource.GRAPH.value
    assert all(
        len(value) == 128
        for key, value in metadata.items()
        if key not in ("trace_source", "traffic")
    )


def test_internal_llm_config_sets_exclude_key_without_base_config() -> None:
    config = internal_llm_config()

    assert config == {"metadata": {LS_MESSAGE_VIEW_EXCLUDE: True}}
    assert LS_MESSAGE_VIEW_EXCLUDE == "ls_message_view_exclude"


def test_internal_llm_config_merges_and_does_not_mutate_base_config() -> None:
    base = {
        "metadata": {"thread_id": "thread-1"},
        "callbacks": ["cb-sentinel"],
        "configurable": {"thread_id": "thread-1"},
    }

    config = internal_llm_config(base)

    assert config["metadata"] == {
        "thread_id": "thread-1",
        LS_MESSAGE_VIEW_EXCLUDE: True,
    }
    assert config["callbacks"] == ["cb-sentinel"]
    assert config["configurable"] == {"thread_id": "thread-1"}
    # The caller's config must not be mutated in place.
    assert base["metadata"] == {"thread_id": "thread-1"}


def test_internal_llm_config_handles_none_metadata_and_non_dict_config() -> None:
    assert internal_llm_config({"metadata": None}) == {
        "metadata": {LS_MESSAGE_VIEW_EXCLUDE: True}
    }
    assert internal_llm_config(None) == {"metadata": {LS_MESSAGE_VIEW_EXCLUDE: True}}


def test_build_trace_metadata_rejects_unknown_fields() -> None:
    with pytest.raises(TypeError):
        build_trace_metadata(  # type: ignore[call-arg]
            trace_source=TraceSource.GRAPH,
            prompt="must never enter trace metadata",
        )


def test_trace_revision_is_a_commit_not_an_image_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_SHA", "a" * 40)
    assert (
        build_trace_metadata(trace_source=TraceSource.GRAPH)["revision_id"] == "a" * 40
    )
    monkeypatch.setenv("GIT_SHA", "unknown")
    assert "revision_id" not in build_trace_metadata(trace_source=TraceSource.GRAPH)


@pytest.mark.parametrize(
    ("listed", "user_id", "expected"),
    [
        (None, "qa-1", "user"),
        ("", "qa-1", "user"),
        (" , ", "qa-1", "user"),
        ("qa-1", "qa-1", "qa"),
        ("qa-0, qa-1 ,qa-2", "qa-1", "qa"),
        ("QA-1", "qa-1", "qa"),
        ("qa-1", "someone-else", "user"),
        ("qa-10", "qa-1", "user"),
        (QA_UUID, UUID(QA_UUID), "qa"),
    ],
)
def test_traffic_comes_from_the_server_side_qa_list(
    monkeypatch: pytest.MonkeyPatch,
    listed: str | None,
    user_id: object,
    expected: str,
) -> None:
    if listed is None:
        monkeypatch.delenv("EVAL_QA_USER_IDS", raising=False)
    else:
        monkeypatch.setenv("EVAL_QA_USER_IDS", listed)

    metadata = build_trace_metadata(trace_source=TraceSource.GRAPH, user_id=user_id)

    assert metadata["traffic"] == expected


def test_traffic_is_omitted_when_the_user_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EVAL_QA_USER_IDS", "None,qa-1")

    assert "traffic" not in build_trace_metadata(trace_source=TraceSource.GRAPH)
