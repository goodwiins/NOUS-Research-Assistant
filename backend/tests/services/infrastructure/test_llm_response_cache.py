"""Tests for LLM response cache organization scoping."""

import asyncio
from typing import Any


def test_cache_key_differs_per_organization() -> None:
    from src.services.infrastructure.llm_response_cache import LLMResponseCache

    cache = LLMResponseCache()
    h_org_a = cache._generate_query_hash(
        "hello", "gpt-4o", 0.7, organization_id="org-a"
    )
    h_org_b = cache._generate_query_hash(
        "hello", "gpt-4o", 0.7, organization_id="org-b"
    )
    h_no_org = cache._generate_query_hash("hello", "gpt-4o", 0.7)
    assert h_org_a != h_org_b
    assert h_org_a != h_no_org


def test_get_does_not_return_entry_set_by_other_organization() -> None:
    from src.services.infrastructure.llm_response_cache import LLMResponseCache

    async def scenario() -> None:
        cache = LLMResponseCache()
        await cache.set(
            query="what is rag",
            response_content="org a answer",
            model="gpt-4o",
            temperature=0.7,
            organization_id="org-a",
        )
        hit = await cache.get(
            query="what is rag",
            model="gpt-4o",
            temperature=0.7,
            use_semantic=False,
            organization_id="org-b",
        )
        assert hit is None
        own = await cache.get(
            query="what is rag",
            model="gpt-4o",
            temperature=0.7,
            use_semantic=False,
            organization_id="org-a",
        )
        assert own is not None and own["content"] == "org a answer"

    asyncio.run(scenario())


def test_semantic_match_is_organization_scoped() -> None:
    """Org-B semantic get must never return an entry set by org-A.

    Both queries resolve to the SAME embedding vector so similarity is
    maximal — isolation must come purely from the index structure.
    """
    from src.services.infrastructure.llm_response_cache import (
        LLMCacheConfig,
        LLMResponseCache,
    )

    class _SameEmbeddingService:
        async def generate_embedding(self, request: Any) -> Any:
            from src.models.vector import EmbeddingResponse

            return EmbeddingResponse(
                embedding=[1.0, 0.0, 0.0],
                model="test",
                dimension=3,
                processing_time=0.0,
            )

    async def scenario() -> None:
        cache = LLMResponseCache(config=LLMCacheConfig(use_redis=False))
        cache._embedding_service = _SameEmbeddingService()  # type: ignore[assignment]
        await cache.set(
            query="what is retrieval augmented generation",
            response_content="org a answer",
            model="gpt-4o",
            temperature=0.7,
            organization_id="org-a",
            semantic_scope="user:a|conv:|sys:",
        )
        # Near-identical text (different hash → skips exact tier, forces semantic)
        cross_tenant = await cache.get(
            query="what is retrieval augmented generation?",
            model="gpt-4o",
            temperature=0.7,
            use_semantic=True,
            organization_id="org-b",
            semantic_scope="user:a|conv:|sys:",
        )
        assert cross_tenant is None

        own_org = await cache.get(
            query="what is retrieval augmented generation?",
            model="gpt-4o",
            temperature=0.7,
            use_semantic=True,
            organization_id="org-a",
            semantic_scope="user:a|conv:|sys:",
        )
        assert own_org is not None
        assert own_org["cache_type"] == "semantic"
        assert own_org["content"] == "org a answer"

    asyncio.run(scenario())


def test_semantic_match_does_not_cross_user_context() -> None:
    """A perfect vector match does not authorize reuse of a private answer."""
    from src.models.vector import EmbeddingResponse
    from src.services.infrastructure.llm_response_cache import (
        LLMCacheConfig,
        LLMResponseCache,
    )

    class _SameEmbeddingService:
        async def generate_embedding(self, request: Any) -> Any:
            return EmbeddingResponse(
                embedding=[1.0, 0.0, 0.0],
                model="test",
                dimension=3,
                processing_time=0.0,
            )

    async def scenario() -> None:
        cache = LLMResponseCache(config=LLMCacheConfig(use_redis=False))
        cache._embedding_service = _SameEmbeddingService()  # type: ignore[assignment]
        await cache.set(
            query="org:org-a|user:victim|what did I say?||conv:private",
            response_content="victim's private answer",
            model="gpt-4o",
            temperature=0.7,
            organization_id="org-a",
            semantic_scope="user:victim|conv:private|sys:private",
        )
        coworker = await cache.get(
            query="org:org-a|user:coworker|what did I say?||conv:other",
            model="gpt-4o",
            temperature=0.7,
            organization_id="org-a",
            semantic_scope="user:coworker|conv:other|sys:private",
        )
        assert coworker is None
        changed_context = await cache.get(
            query="org:org-a|user:victim|what did I say again?||conv:new",
            model="gpt-4o",
            temperature=0.7,
            organization_id="org-a",
            semantic_scope="user:victim|conv:new|sys:private",
        )
        assert changed_context is None
        changed_prompt = await cache.get(
            query="org:org-a|user:victim|remind me?||conv:private",
            model="gpt-4o",
            temperature=0.7,
            organization_id="org-a",
            semantic_scope="user:victim|conv:private|sys:new",
        )
        assert changed_prompt is None
        same_context = await cache.get(
            query="org:org-a|user:victim|what did I say again?||conv:private",
            model="gpt-4o",
            temperature=0.7,
            organization_id="org-a",
            semantic_scope="user:victim|conv:private|sys:private",
        )
        assert same_context is not None
        assert same_context["cache_type"] == "semantic"
        assert same_context["content"] == "victim's private answer"

    asyncio.run(scenario())


def test_unscoped_legacy_entry_remains_exact_only() -> None:
    """Old cache entries may be read exactly but never by a vector neighbor."""
    from src.models.vector import EmbeddingResponse
    from src.services.infrastructure.llm_response_cache import (
        LLMCacheConfig,
        LLMCacheEntry,
        LLMResponseCache,
    )

    class _SameEmbeddingService:
        async def generate_embedding(self, request: Any) -> Any:
            return EmbeddingResponse(
                embedding=[1.0, 0.0, 0.0],
                model="test",
                dimension=3,
                processing_time=0.0,
            )

    async def scenario() -> None:
        cache = LLMResponseCache(config=LLMCacheConfig(use_redis=False))
        cache._embedding_service = _SameEmbeddingService()  # type: ignore[assignment]
        await cache.set(
            query="legacy exact question",
            response_content="legacy answer",
            organization_id="org-a",
            semantic_scope="user:victim|conv:|sys:",
        )
        key = next(iter(cache._memory_cache))
        serialized = cache._memory_cache[key].to_dict()
        serialized.pop("semantic_scope")
        cache._memory_cache[key] = LLMCacheEntry.from_dict(serialized)

        exact = await cache.get(
            query="legacy exact question",
            organization_id="org-a",
            semantic_scope="user:victim|conv:|sys:",
        )
        assert exact is not None and exact["cache_type"] == "exact"
        neighbor = await cache.get(
            query="legacy exact question?",
            organization_id="org-a",
            semantic_scope="user:victim|conv:|sys:",
        )
        assert neighbor is None

    asyncio.run(scenario())


def test_semantic_match_requires_compatible_generation_settings() -> None:
    """Semantic hits must preserve the response-generation contract."""
    from src.models.vector import EmbeddingResponse
    from src.services.infrastructure.llm_response_cache import (
        LLMCacheConfig,
        LLMResponseCache,
    )

    class _SameEmbeddingService:
        async def generate_embedding(self, request: Any) -> Any:
            return EmbeddingResponse(
                embedding=[1.0, 0.0, 0.0],
                model="test",
                dimension=3,
                processing_time=0.0,
            )

    async def semantic_hit_for(
        *, model: str = "gpt-4o", temperature: float = 0.2
    ) -> Any:
        cache = LLMResponseCache(config=LLMCacheConfig(use_redis=False))
        cache._embedding_service = _SameEmbeddingService()  # type: ignore[assignment]
        await cache.set(
            query="explain retrieval augmented generation",
            response_content="cached answer",
            model="gpt-4o",
            temperature=0.2,
            metadata={"rag_enabled": False},
            organization_id="org-a",
        )
        return await cache.get(
            query="explain retrieval augmented generation?",
            model=model,
            temperature=temperature,
            use_semantic=True,
            organization_id="org-a",
        )

    async def scenario() -> None:
        assert await semantic_hit_for(model="gpt-4o-mini") is None
        assert await semantic_hit_for(temperature=0.7) is None

    asyncio.run(scenario())


def test_non_rag_semantic_lookup_rejects_rag_entries() -> None:
    """A context-dependent RAG answer must not satisfy a plain semantic lookup."""
    from src.models.vector import EmbeddingResponse
    from src.services.infrastructure.llm_response_cache import (
        LLMCacheConfig,
        LLMResponseCache,
    )

    class _SameEmbeddingService:
        async def generate_embedding(self, request: Any) -> Any:
            return EmbeddingResponse(
                embedding=[1.0, 0.0, 0.0],
                model="test",
                dimension=3,
                processing_time=0.0,
            )

    async def scenario() -> None:
        cache = LLMResponseCache(config=LLMCacheConfig(use_redis=False))
        cache._embedding_service = _SameEmbeddingService()  # type: ignore[assignment]
        await cache.set(
            query="what does this paper conclude",
            response_content="context-dependent answer",
            model="gpt-4o",
            temperature=0.7,
            metadata={"rag_enabled": True},
            organization_id="org-a",
        )
        hit = await cache.get(
            query="what does this paper conclude?",
            model="gpt-4o",
            temperature=0.7,
            use_semantic=True,
            organization_id="org-a",
        )
        assert hit is None

    asyncio.run(scenario())


def test_compute_embedding_uses_generate_embedding() -> None:
    """_compute_embedding must call the real EmbeddingService API.

    EmbeddingService has no embed() — only async generate_embedding(
    EmbeddingRequest). Calling a missing method raised AttributeError,
    was swallowed, and permanently disabled the semantic tier.
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    from src.services.infrastructure.llm_response_cache import (
        LLMCacheConfig,
        LLMResponseCache,
    )

    async def scenario() -> None:
        cache = LLMResponseCache(config=LLMCacheConfig(use_redis=False))
        fake_service = MagicMock()
        fake_service.generate_embedding = AsyncMock(
            return_value=MagicMock(embedding=[0.1, 0.2])
        )
        with patch.object(
            cache, "_get_embedding_service", AsyncMock(return_value=fake_service)
        ):
            vec = await cache._compute_embedding("hello")
        assert vec == [0.1, 0.2]
        fake_service.generate_embedding.assert_awaited_once()
        # request arg carries the text
        args = fake_service.generate_embedding.await_args
        assert args is not None
        assert args.args[0].text == "hello"

    asyncio.run(scenario())
