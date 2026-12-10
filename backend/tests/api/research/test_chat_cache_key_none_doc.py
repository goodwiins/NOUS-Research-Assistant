"""B6: the RAG cache key must tolerate contexts without a document_id.

``retrieved_contexts`` can contain entries whose ``document_id`` is None
(retrieve_context maps missing ids to None). The cache-key construction
sorted the raw Optional ids, so one id-less context raised TypeError and
turned an already-successful retrieval into a 500.
"""

from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import BackgroundTasks, HTTPException

from src.api.research import chat as chat_module
from src.api.research.chat import ChatCompletionRequest, ChatMessage, RetrievedContext


def _contexts() -> list[RetrievedContext]:
    return [
        RetrievedContext(
            document_id=None,
            title="Mystery doc",
            content="No id on this one.",
            score=0.5,
        ),
        RetrievedContext(
            document_id="doc-b",
            title="Real doc",
            content="Has an arXiv id.",
            score=0.9,
        ),
    ]


@pytest.fixture
def mock_user() -> Mock:
    user = Mock()
    user.id = "user-1"
    user.organization_id = "org-1"
    return user


@pytest.mark.asyncio
async def test_completion_survives_context_without_document_id(
    mock_user: Mock,
) -> None:
    """A None document_id must not 500 after successful retrieval."""
    with (
        patch.object(
            chat_module.azure_openai_service, "is_chat_available", return_value=True
        ),
        patch.object(
            chat_module.azure_openai_service,
            "chat_completion",
            new=AsyncMock(return_value={"content": "answer", "model": "gpt-4o"}),
        ),
        patch.object(
            chat_module,
            "retrieve_context",
            new=AsyncMock(return_value=(_contexts(), "trace-1")),
        ),
        patch.object(
            chat_module.llm_response_cache, "get", new=AsyncMock(return_value=None)
        ) as cache_get,
        patch.object(
            chat_module.llm_response_cache, "set", new=AsyncMock()
        ) as cache_set,
    ):
        request = ChatCompletionRequest(
            messages=[ChatMessage(role="user", content="what is rag?")],
            use_rag=True,
        )
        response = await chat_module.chat_completions(
            request, BackgroundTasks(), current_user=mock_user
        )

    assert response.message.content == "answer"
    assert response.rag_enabled is True

    # Omitting an id-less context from the fingerprint would make distinct
    # context sets collide, so this turn is deliberately not cacheable.
    cache_get.assert_not_awaited()
    cache_set.assert_not_awaited()


@pytest.mark.asyncio
async def test_cache_key_join_matches_expected_order(mock_user: Mock) -> None:
    """Ids are stringified, de-None'd, sorted, and '|'-joined."""
    contexts = [
        RetrievedContext(document_id="doc-c", title="C", content="c", score=0.3),
        RetrievedContext(document_id="doc-a", title="A", content="a", score=0.8),
    ]
    with (
        patch.object(
            chat_module.azure_openai_service, "is_chat_available", return_value=True
        ),
        patch.object(
            chat_module.azure_openai_service,
            "chat_completion",
            new=AsyncMock(return_value={"content": "ok"}),
        ),
        patch.object(
            chat_module,
            "retrieve_context",
            new=AsyncMock(return_value=(contexts, None)),
        ),
        patch.object(
            chat_module.llm_response_cache, "get", new=AsyncMock(return_value=None)
        ),
        patch.object(
            chat_module.llm_response_cache, "set", new=AsyncMock()
        ) as cache_set,
    ):
        request = ChatCompletionRequest(
            messages=[ChatMessage(role="user", content="q")], use_rag=True
        )
        await chat_module.chat_completions(
            request, BackgroundTasks(), current_user=mock_user
        )

    assert cache_set.await_args is not None
    cache_query = cache_set.await_args.kwargs["query"]
    assert cache_query.endswith("ctx:doc-a|doc-c")


@pytest.mark.asyncio
async def test_orgless_user_cache_scope_falls_back_to_user_id(
    mock_user: Mock,
) -> None:
    """Org-less users must not share the semantic-cache tenant bucket."""
    mock_user.organization_id = None
    with (
        patch.object(
            chat_module.azure_openai_service, "is_chat_available", return_value=True
        ),
        patch.object(
            chat_module.azure_openai_service,
            "chat_completion",
            new=AsyncMock(return_value={"content": "ok"}),
        ),
        patch.object(
            chat_module.llm_response_cache, "get", new=AsyncMock(return_value=None)
        ) as cache_get,
        patch.object(
            chat_module.llm_response_cache, "set", new=AsyncMock()
        ) as cache_set,
    ):
        request = ChatCompletionRequest(
            messages=[ChatMessage(role="user", content="q")], use_rag=False
        )
        await chat_module.chat_completions(
            request, BackgroundTasks(), current_user=mock_user
        )

    assert cache_get.await_args is not None
    assert cache_set.await_args is not None
    assert cache_get.await_args.kwargs["organization_id"] == "user:user-1"
    assert cache_set.await_args.kwargs["organization_id"] == "user:user-1"


@pytest.mark.asyncio
async def test_semantic_scope_binds_user_prompt_and_complete_history() -> None:
    async def scope_for(
        user_id: str,
        first_message: str,
        system_prompt: str,
        last_question: str = "current question",
    ) -> tuple[str, str]:
        user = Mock(id=user_id, organization_id="org-1")
        messages = [
            ChatMessage(role="user", content=first_message),
            ChatMessage(role="assistant", content="shared reply 1"),
            ChatMessage(role="user", content="shared follow-up"),
            ChatMessage(role="assistant", content="shared reply 2"),
            ChatMessage(role="user", content=last_question),
        ]
        with (
            patch.object(
                chat_module.azure_openai_service,
                "is_chat_available",
                return_value=True,
            ),
            patch.object(
                chat_module.azure_openai_service,
                "chat_completion",
                new=AsyncMock(return_value={"content": "answer"}),
            ),
            patch.object(
                chat_module.llm_response_cache,
                "get",
                new=AsyncMock(return_value=None),
            ) as cache_get,
            patch.object(
                chat_module.llm_response_cache,
                "set",
                new=AsyncMock(),
            ) as cache_set,
        ):
            await chat_module.chat_completions(
                ChatCompletionRequest(
                    messages=messages, use_rag=False, system_prompt=system_prompt
                ),
                BackgroundTasks(),
                current_user=user,
            )
        get_kwargs = cache_get.await_args.kwargs
        set_kwargs = cache_set.await_args.kwargs
        assert get_kwargs["semantic_scope"] == set_kwargs["semantic_scope"]
        return get_kwargs["semantic_scope"], get_kwargs["query"]

    base_scope, base_query = await scope_for(
        "user-1", "x" * 100 + "private A", "prompt A"
    )
    similar_scope, similar_query = await scope_for(
        "user-1", "x" * 100 + "private A", "prompt A", "similar question"
    )
    assert similar_scope == base_scope
    assert similar_query != base_query
    assert (await scope_for("user-2", "x" * 100 + "private A", "prompt A"))[
        0
    ] != base_scope
    assert (await scope_for("user-1", "x" * 100 + "private B", "prompt A"))[
        0
    ] != base_scope
    assert (await scope_for("user-1", "x" * 100 + "private A", "prompt B"))[
        0
    ] != base_scope


@pytest.mark.asyncio
@pytest.mark.parametrize("final_role", ["assistant", "system"])
async def test_final_non_user_message_skips_exact_and_semantic_cache(
    mock_user: Mock, final_role: str
) -> None:
    """The final prompt message cannot be dropped from the cache identity."""
    with (
        patch.object(
            chat_module.azure_openai_service, "is_chat_available", return_value=True
        ),
        patch.object(
            chat_module.azure_openai_service,
            "chat_completion",
            new=AsyncMock(side_effect=[{"content": "fresh A"}, {"content": "fresh B"}]),
        ) as completion,
        patch.object(
            chat_module.llm_response_cache,
            "get",
            new=AsyncMock(return_value={"content": "stale cached answer"}),
        ) as cache_get,
        patch.object(
            chat_module.llm_response_cache,
            "set",
            new=AsyncMock(),
        ) as cache_set,
    ):
        answers = []
        for final_content in ("private context A", "private context B"):
            response = await chat_module.chat_completions(
                ChatCompletionRequest(
                    messages=[
                        ChatMessage(role="user", content="same question"),
                        ChatMessage(role=final_role, content=final_content),
                    ],
                    use_rag=False,
                ),
                BackgroundTasks(),
                current_user=mock_user,
            )
            answers.append(response.message.content)

    assert answers == ["fresh A", "fresh B"]
    assert completion.await_count == 2
    cache_get.assert_not_awaited()
    cache_set.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_rag_mode", [True, False])
async def test_zero_context_rag_and_plain_chat_have_distinct_exact_keys(
    mock_user: Mock, first_rag_mode: bool
) -> None:
    """A RAG turn with no retrieved docs cannot reuse a plain chat answer."""
    entries: dict[str, str] = {}

    async def cache_get(*, query: str, **_: object) -> dict[str, str] | None:
        content = entries.get(query)
        return {"content": content} if content is not None else None

    async def cache_set(*, query: str, response_content: str, **_: object) -> bool:
        entries[query] = response_content
        return True

    with (
        patch.object(
            chat_module.azure_openai_service, "is_chat_available", return_value=True
        ),
        patch.object(
            chat_module.azure_openai_service,
            "chat_completion",
            new=AsyncMock(side_effect=[{"content": "first"}, {"content": "second"}]),
        ) as completion,
        patch.object(
            chat_module,
            "retrieve_context",
            new=AsyncMock(return_value=([], None)),
        ),
        patch.object(
            chat_module.llm_response_cache,
            "get",
            new=AsyncMock(side_effect=cache_get),
        ),
        patch.object(
            chat_module.llm_response_cache,
            "set",
            new=AsyncMock(side_effect=cache_set),
        ),
    ):
        responses = []
        for use_rag in (first_rag_mode, not first_rag_mode):
            response = await chat_module.chat_completions(
                ChatCompletionRequest(
                    messages=[ChatMessage(role="user", content="same question")],
                    use_rag=use_rag,
                ),
                BackgroundTasks(),
                current_user=mock_user,
            )
            responses.append(response.message.content)

    assert responses == ["first", "second"]
    assert completion.await_count == 2
    assert len(entries) == 2


# Old behavior (pre-B6), documented rather than unit-tested: the inline
# expression "|".join(sorted([c.document_id for c in contexts])) over raw
# Optional ids raised TypeError as soon as any document_id was None.
