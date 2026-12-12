"""Processing JSON is bounded before FastAPI or route dependencies run."""

import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from src.middleware.path_body_limit import (
    PROCESSING_BODY_LIMITS,
    PathBodyLimitMiddleware,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("path", list(PROCESSING_BODY_LIMITS))
def test_large_valid_json_is_rejected_before_route(path: str) -> None:
    app = FastAPI()
    called = False

    @app.post(path)
    async def endpoint(body: dict[str, Any]) -> dict[str, Any]:
        nonlocal called
        called = True
        return body

    app.add_middleware(
        PathBodyLimitMiddleware,
        limits=PROCESSING_BODY_LIMITS,
        detail="Processing request body too large",
    )
    body = json.dumps({"document_ids": []}) + " " * PROCESSING_BODY_LIMITS[path]

    with TestClient(app) as client:
        response = client.post(
            path, content=body, headers={"Content-Type": "application/json"}
        )

    assert response.status_code == 413
    assert not called


@pytest.mark.asyncio
@pytest.mark.parametrize("path", list(PROCESSING_BODY_LIMITS))
async def test_chunked_body_without_length_is_rejected_before_inner_app(
    path: str,
) -> None:
    called = False

    async def inner(_scope: Scope, _receive: Receive, _send: Send) -> None:
        nonlocal called
        called = True

    middleware = PathBodyLimitMiddleware(
        inner,
        limits=PROCESSING_BODY_LIMITS,
        detail="Processing request body too large",
    )
    chunks = iter(
        [
            {
                "type": "http.request",
                "body": b" " * PROCESSING_BODY_LIMITS[path],
                "more_body": True,
            },
            {"type": "http.request", "body": b"[]", "more_body": False},
        ]
    )
    sent: list[Message] = []

    async def receive() -> Message:
        return next(chunks)

    async def send(message: Message) -> None:
        sent.append(message)

    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "headers": [],
        },
        receive,
        send,
    )

    assert not called
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413


def test_mounted_app_registers_trigger_body_limits() -> None:
    from src.main import app

    assert any(
        middleware.cls is PathBodyLimitMiddleware
        and middleware.kwargs.get("limits") == PROCESSING_BODY_LIMITS
        for middleware in app.user_middleware
    )
