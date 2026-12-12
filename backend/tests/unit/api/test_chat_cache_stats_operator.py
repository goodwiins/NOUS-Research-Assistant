"""Global chat-cache activity is operational data for platform operators."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.research import chat
from src.core import dependencies
from src.core.dependencies import get_current_user
from src.models.user import User
from src.shared.utils import RateLimiter

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("is_org_admin", [False, True])
def test_tenant_user_cannot_read_global_cache_activity(
    monkeypatch: pytest.MonkeyPatch, is_org_admin: bool
) -> None:
    operator_id = uuid4()
    monkeypatch.setattr(
        dependencies.settings, "PLATFORM_OPERATOR_USER_IDS", str(operator_id)
    )
    stats = MagicMock(return_value={"memory_entries": 37, "hit_rate_percent": 83.0})
    monkeypatch.setattr(chat.llm_response_cache, "get_stats", stats)
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=uuid4(), has_permission=lambda _role: is_org_admin),
    )

    with TestClient(app) as client:
        response = client.get("/api/v1/chat/cache/stats")

    assert response.status_code == 403
    stats.assert_not_called()


def test_platform_operator_can_read_global_cache_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator_id = uuid4()
    monkeypatch.setattr(
        dependencies.settings, "PLATFORM_OPERATOR_USER_IDS", str(operator_id)
    )
    stats = MagicMock(return_value={"memory_entries": 37, "hit_rate_percent": 83.0})
    monkeypatch.setattr(chat.llm_response_cache, "get_stats", stats)
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=operator_id, has_permission=lambda _role: False),
    )

    with TestClient(app) as client:
        response = client.get("/api/v1/chat/cache/stats")

    assert response.status_code == 200
    assert response.json()["cache_stats"]["memory_entries"] == 37
    assert response.json()["cache_stats"]["hit_rate_percent"] == 83.0
    stats.assert_called_once_with()


@pytest.mark.parametrize("attempts", [1, 3])
def test_organization_admin_cannot_clear_shared_cache(
    monkeypatch: pytest.MonkeyPatch, attempts: int
) -> None:
    operator_id = uuid4()
    monkeypatch.setattr(
        dependencies.settings, "PLATFORM_OPERATOR_USER_IDS", str(operator_id)
    )
    clear = AsyncMock(return_value=37)
    monkeypatch.setattr(chat.llm_response_cache, "clear", clear)
    reserve = AsyncMock(return_value=(True, 0))
    monkeypatch.setattr(chat._cache_clear_limiter, "reserve_units_with_reset", reserve)
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=uuid4(), has_permission=lambda _role: True),
    )

    with TestClient(app) as client:
        responses = [client.post("/api/v1/chat/cache/clear") for _ in range(attempts)]

    assert all(response.status_code == 403 for response in responses)
    reserve.assert_not_awaited()
    clear.assert_not_awaited()


def test_platform_operator_can_clear_shared_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator_id = uuid4()
    monkeypatch.setattr(
        dependencies.settings, "PLATFORM_OPERATOR_USER_IDS", str(operator_id)
    )
    clear = AsyncMock(return_value=37)
    monkeypatch.setattr(chat.llm_response_cache, "clear", clear)
    reserve = AsyncMock(return_value=(True, 0))
    monkeypatch.setattr(chat._cache_clear_limiter, "reserve_units_with_reset", reserve)
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=operator_id, has_permission=lambda _role: False),
    )

    with TestClient(app) as client:
        response = client.post("/api/v1/chat/cache/clear")

    assert response.status_code == 200
    assert response.json()["cleared_entries"] == 37
    reserve.assert_awaited_once_with("chat_cache_clear", 1, 60, 1, identifier="global")
    clear.assert_awaited_once_with()


def test_repeated_operator_clears_are_throttled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Mutation-verified guard: chat cache clear denial (`if not allowed`).
    # Replacing it with `if False and not allowed` made this test fail with
    # [200, 200, 200] instead of [200, 429, 429]. Command from backend/:
    # pytest -q tests/unit/api/test_chat_cache_stats_operator.py::test_repeated_operator_clears_are_throttled --disable-warnings -o log_cli=false
    operator_ids = (uuid4(), uuid4())
    monkeypatch.setattr(
        dependencies.settings,
        "PLATFORM_OPERATOR_USER_IDS",
        ",".join(str(operator_id) for operator_id in operator_ids),
    )
    reserved_keys: set[str] = set()

    async def reserve_once_per_global_key(
        key: str, limit: int, window: int, units: int, *, identifier: str
    ) -> tuple[bool, int]:
        assert (key, limit, window, units) == ("chat_cache_clear", 1, 60, 1)
        reset_at = (int(chat.time.time()) // window + 1) * window
        full_key = f"{key}:{identifier}"
        if full_key in reserved_keys:
            return False, reset_at
        reserved_keys.add(full_key)
        return True, reset_at

    reserve = AsyncMock(side_effect=reserve_once_per_global_key)
    monkeypatch.setattr(chat._cache_clear_limiter, "reserve_units_with_reset", reserve)
    clear = AsyncMock(return_value=37)
    monkeypatch.setattr(chat.llm_response_cache, "clear", clear)
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    current_operator = [operator_ids[0]]
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=current_operator[0], has_permission=lambda _role: False),
    )

    with TestClient(app) as client:
        first = client.post("/api/v1/chat/cache/clear")
        current_operator[0] = operator_ids[1]
        second = client.post("/api/v1/chat/cache/clear")
        third = client.post("/api/v1/chat/cache/clear")

    responses = [first, second, third]

    assert [response.status_code for response in responses] == [200, 429, 429]
    assert all(
        1 <= int(response.headers["Retry-After"]) <= 60 for response in responses[1:]
    )
    assert reserve.await_count == 3
    clear.assert_awaited_once_with()


def test_operator_clear_fails_closed_when_shared_limit_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator_id = uuid4()
    monkeypatch.setattr(
        dependencies.settings, "PLATFORM_OPERATOR_USER_IDS", str(operator_id)
    )
    unavailable = SimpleNamespace(
        eval=AsyncMock(side_effect=ConnectionError("shared store unavailable"))
    )
    monkeypatch.setattr(chat._cache_clear_limiter, "_redis", unavailable)
    clear = AsyncMock(return_value=37)
    monkeypatch.setattr(chat.llm_response_cache, "clear", clear)
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=operator_id, has_permission=lambda _role: False),
    )

    with TestClient(app) as client:
        response = client.post("/api/v1/chat/cache/clear")

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert chat._cache_clear_limiter.fail_open is False
    unavailable.eval.assert_awaited_once()
    clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_denied_reservation_reports_its_selected_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limiter = RateLimiter("redis://unused", fail_open=False)
    store = SimpleNamespace(eval=AsyncMock(return_value=0))
    monkeypatch.setattr(limiter, "_redis", store)
    monkeypatch.setattr("src.shared.utils.time.time", lambda: 119.9)

    allowed, reset_at = await limiter.reserve_units_with_reset(
        "chat_cache_clear", 1, 60, 1, identifier="global"
    )

    assert (allowed, reset_at) == (False, 120)
    assert store.eval.await_args.args[2] == "rate_limit:chat_cache_clear:global:1"


def test_denied_clear_uses_selected_window_across_response_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator_id = uuid4()
    monkeypatch.setattr(
        dependencies.settings, "PLATFORM_OPERATOR_USER_IDS", str(operator_id)
    )
    reserve = AsyncMock(return_value=(False, 120))
    monkeypatch.setattr(chat._cache_clear_limiter, "reserve_units_with_reset", reserve)
    monkeypatch.setattr(chat.time, "time", lambda: 120.1)
    clear = AsyncMock(return_value=37)
    monkeypatch.setattr(chat.llm_response_cache, "clear", clear)
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=operator_id, has_permission=lambda _role: False),
    )

    with TestClient(app) as client:
        response = client.post("/api/v1/chat/cache/clear")

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "1"
    reserve.assert_awaited_once()
    clear.assert_not_awaited()
