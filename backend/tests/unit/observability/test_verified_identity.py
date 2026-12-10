"""Request telemetry must use verified state, never caller identity headers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.responses import Response

from src.observability import instrumentation
from src.observability.instrumentation import ObservabilityMiddleware
from src.observability.logging import tenant_id_var, user_id_var

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """This suite verifies logging identity, independent of global OTel state."""
    monkeypatch.setattr(instrumentation, "record_histogram", MagicMock())
    monkeypatch.setattr(instrumentation, "increment_counter", MagicMock())


def test_public_request_does_not_accept_forged_telemetry_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = MagicMock()
    monkeypatch.setattr(instrumentation, "logger", logger)
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware)

    @app.get("/health")
    async def health() -> dict[str, str | None]:
        return {"user_id": user_id_var.get(), "tenant_id": tenant_id_var.get()}

    with TestClient(app) as client:
        response = client.get(
            "/health",
            headers={"x-user-id": "forged-user", "x-tenant-id": "forged-tenant"},
        )

    assert response.status_code == 200
    assert response.json() == {"user_id": None, "tenant_id": None}
    assert logger.info.call_args.kwargs["user_id"] is None
    assert logger.info.call_args.kwargs["tenant_id"] is None


def test_telemetry_uses_verified_state_despite_conflicting_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = MagicMock()
    monkeypatch.setattr(instrumentation, "logger", logger)
    verified_user = uuid4()
    verified_tenant = uuid4()
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware)

    # The outer tenancy middleware verifies credentials and sets these fields
    # before the inner observability middleware runs in the production app.
    @app.middleware("http")
    async def verified_state(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request.state.user_id = verified_user
        request.state.tenant_id = verified_tenant
        return await call_next(request)

    @app.get("/verified")
    async def verified() -> dict[str, str | None]:
        return {"user_id": user_id_var.get(), "tenant_id": tenant_id_var.get()}

    with TestClient(app) as client:
        response = client.get(
            "/verified",
            headers={"x-user-id": "forged-user", "x-tenant-id": "forged-tenant"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "user_id": str(verified_user),
        "tenant_id": str(verified_tenant),
    }
    assert logger.info.call_args.kwargs["user_id"] == str(verified_user)
    assert logger.info.call_args.kwargs["tenant_id"] == str(verified_tenant)
