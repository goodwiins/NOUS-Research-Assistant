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
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: cast(
        User,
        SimpleNamespace(id=uuid4(), has_permission=lambda _role: True),
    )

    with TestClient(app) as client:
        responses = [client.post("/api/v1/chat/cache/clear") for _ in range(attempts)]

    assert all(response.status_code == 403 for response in responses)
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
    clear.assert_awaited_once_with()
