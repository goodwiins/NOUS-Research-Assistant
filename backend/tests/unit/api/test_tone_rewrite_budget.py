"""Paid rewrites need user, organization, and in-flight work bounds."""

import asyncio
from threading import BoundedSemaphore
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import openai
import pytest
from fastapi import HTTPException

from src.api.research import tone_engine
from src.middleware.rate_limiting import resolve_bucket
from src.models.user import User
from src.services.research.tone_engine_service import ToneEngineService
from src.shared.scispace_schemas import RewriteRequest, ToneOption

pytestmark = pytest.mark.unit


def _request() -> RewriteRequest:
    return cast(
        RewriteRequest,
        RewriteRequest.model_validate(
            {
                "text": "These five words need a careful scholarly rewrite.",
                "tone": ToneOption.ACADEMIC,
            }
        ),
    )


def _user() -> User:
    return cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))


def test_rewrite_has_a_dedicated_verified_user_bucket() -> None:
    bucket = resolve_bucket("/api/v1/research/rewrite", "POST")
    assert bucket.name == "research_rewrite"
    assert bucket.requests == 3
    assert bucket.window == 60


@pytest.mark.asyncio
async def test_exhausted_organization_budget_never_calls_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = AsyncMock()
    admission = AsyncMock(return_value=False)
    monkeypatch.setattr(tone_engine._service, "rewrite", provider)
    monkeypatch.setattr(tone_engine, "admit_expensive_work", admission)
    user = _user()

    with pytest.raises(HTTPException) as denied:
        await tone_engine.rewrite_text(_request(), current_user=user)

    assert denied.value.status_code == 429
    assert denied.value.headers is not None
    assert denied.value.headers["Retry-After"] == "60"
    admission.assert_awaited_once_with(
        user_id=user.id, organization_id=user.organization_id
    )
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_worker_capacity_rejects_without_debit_or_provider_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slots = BoundedSemaphore(1)
    assert slots.acquire(blocking=False)
    provider = AsyncMock()
    admission = AsyncMock(return_value=True)
    monkeypatch.setattr(tone_engine, "_rewrite_slots", slots)
    monkeypatch.setattr(tone_engine._service, "rewrite", provider)
    monkeypatch.setattr(tone_engine, "admit_expensive_work", admission)

    with pytest.raises(HTTPException) as denied:
        await tone_engine.rewrite_text(_request(), current_user=_user())

    assert denied.value.status_code == 429
    admission.assert_not_awaited()
    provider.assert_not_awaited()
    slots.release()


@pytest.mark.asyncio
async def test_route_deadline_releases_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slots = BoundedSemaphore(1)

    async def slow_rewrite(**_kwargs: Any) -> None:
        await asyncio.sleep(1)

    provider = AsyncMock(side_effect=slow_rewrite)
    monkeypatch.setattr(tone_engine, "_rewrite_slots", slots)
    monkeypatch.setattr(tone_engine, "REWRITE_DEADLINE_SECONDS", 0.001)
    monkeypatch.setattr(
        tone_engine, "admit_expensive_work", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(tone_engine._service, "rewrite", provider)

    with pytest.raises(HTTPException) as timed_out:
        await tone_engine.rewrite_text(_request(), current_user=_user())

    assert timed_out.value.status_code == 504
    assert slots.acquire(blocking=False)
    slots.release()


@pytest.mark.asyncio
async def test_provider_timeout_maps_to_gateway_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ToneEngineService()
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    provider = AsyncMock(side_effect=openai.APITimeoutError(request=request))
    service._client = cast(
        Any,
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=provider))
        ),
    )
    monkeypatch.setattr(tone_engine, "_service", service)
    monkeypatch.setattr(
        tone_engine, "admit_expensive_work", AsyncMock(return_value=True)
    )

    with pytest.raises(HTTPException) as timed_out:
        await tone_engine.rewrite_text(_request(), current_user=_user())

    assert timed_out.value.status_code == 504


@pytest.mark.asyncio
async def test_token_limited_completion_is_not_returned_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ToneEngineService()
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="length",
                message=SimpleNamespace(content="Only the first half of the rewrite"),
            )
        ]
    )
    service._client = cast(
        Any,
        SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(return_value=response))
            )
        ),
    )
    monkeypatch.setattr(tone_engine, "_service", service)
    monkeypatch.setattr(
        tone_engine, "admit_expensive_work", AsyncMock(return_value=True)
    )

    with pytest.raises(HTTPException) as incomplete:
        await tone_engine.rewrite_text(_request(), current_user=_user())

    assert incomplete.value.status_code == 502
    assert incomplete.value.detail == "Rewrite output was incomplete"


@pytest.mark.asyncio
async def test_provider_call_has_explicit_output_token_cap() -> None:
    service = ToneEngineService()
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="A scholarly rewrite."))
        ]
    )
    provider = AsyncMock(return_value=response)
    service._client = cast(
        Any,
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=provider))
        ),
    )

    await service.rewrite(
        "These five words need a careful scholarly rewrite.", "academic"
    )

    assert provider.await_args is not None
    assert provider.await_args.kwargs["max_completion_tokens"] == 8192
