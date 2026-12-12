"""Recommendation generation JSON is bounded before route parsing."""

from typing import cast

import pytest
from starlette.types import Message, Receive, Scope, Send

from src.middleware.path_body_limit import PathBodyLimitMiddleware

pytestmark = pytest.mark.unit

GENERATE_PATH = "/api/v1/analytics/recommendations/generate"
MAX_GENERATE_BODY_BYTES = 4 * 1024


def _mounted_limit() -> tuple[dict[str, int], str]:
    from src.main import app

    for registration in app.user_middleware:
        limits = registration.kwargs.get("limits", {})
        if (
            registration.cls is PathBodyLimitMiddleware
            and isinstance(limits, dict)
            and GENERATE_PATH in limits
        ):
            assert limits[GENERATE_PATH] == MAX_GENERATE_BODY_BYTES
            detail = registration.kwargs["detail"]
            assert isinstance(detail, str)
            return cast(dict[str, int], limits), detail
    raise AssertionError("recommendation generation has no preparse body limit")


@pytest.mark.asyncio
async def test_declared_oversize_is_rejected_before_body_read() -> None:
    limits, detail = _mounted_limit()
    called = False
    read = False
    sent: list[Message] = []

    async def inner(_scope: Scope, _receive: Receive, _send: Send) -> None:
        nonlocal called
        called = True

    async def receive() -> Message:
        nonlocal read
        read = True
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    middleware = PathBodyLimitMiddleware(inner, limits=limits, detail=detail)
    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": GENERATE_PATH,
            "headers": [(b"content-length", str(MAX_GENERATE_BODY_BYTES + 1).encode())],
        },
        receive,
        send,
    )

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413
    assert not read
    assert not called
    assert b"Recommendation request body too large" in sent[1]["body"]


@pytest.mark.asyncio
async def test_chunked_oversize_is_rejected_before_route() -> None:
    limits, detail = _mounted_limit()
    called = False
    sent: list[Message] = []
    chunks = iter(
        [
            {
                "type": "http.request",
                "body": b" " * MAX_GENERATE_BODY_BYTES,
                "more_body": True,
            },
            {"type": "http.request", "body": b" ", "more_body": False},
        ]
    )

    async def inner(_scope: Scope, _receive: Receive, _send: Send) -> None:
        nonlocal called
        called = True

    async def receive() -> Message:
        return next(chunks)

    async def send(message: Message) -> None:
        sent.append(message)

    middleware = PathBodyLimitMiddleware(inner, limits=limits, detail=detail)
    await middleware(
        {"type": "http", "method": "POST", "path": GENERATE_PATH, "headers": []},
        receive,
        send,
    )

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413
    assert not called
    assert b"Recommendation request body too large" in sent[1]["body"]


@pytest.mark.asyncio
async def test_small_recommendation_body_is_replayed() -> None:
    limits, detail = _mounted_limit()
    body = b'{"focus_areas":["content"],"days_back":30}'
    seen: Message | None = None
    sent: list[Message] = []

    async def inner(_scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal seen
        seen = await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    middleware = PathBodyLimitMiddleware(inner, limits=limits, detail=detail)
    await middleware(
        {"type": "http", "method": "POST", "path": GENERATE_PATH, "headers": []},
        receive,
        send,
    )

    assert seen == {"type": "http.request", "body": body, "more_body": False}
    assert sent[0]["status"] == 200
