"""Evidence classify bodies are bounded before UUID list validation."""

from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from src.middleware.evidence_body_limit import (
    MAX_EVIDENCE_CLASSIFY_BODY_BYTES,
    EvidenceClassifyBodyLimitMiddleware,
)

pytestmark = pytest.mark.unit


def test_small_body_reaches_route_and_large_body_is_rejected_before_parse() -> None:
    app = FastAPI()
    calls: list[int] = []

    @app.post("/api/v1/evidence/classify")
    async def classify(source_ids: list[UUID]) -> dict[str, int]:
        calls.append(len(source_ids))
        return {"count": len(source_ids)}

    app.add_middleware(EvidenceClassifyBodyLimitMiddleware)
    client = TestClient(app)
    allowed = client.post(
        "/api/v1/evidence/classify", json=[str(uuid4()) for _ in range(25)]
    )
    assert allowed.status_code == 200
    assert allowed.json() == {"count": 25}

    denied = client.post(
        "/api/v1/evidence/classify",
        content=b"[" + b"x" * MAX_EVIDENCE_CLASSIFY_BODY_BYTES + b"]",
        headers={"content-type": "application/json"},
    )
    assert denied.status_code == 413
    assert denied.json()["error"]["message"] == "Classification request body too large"
    assert calls == [25]


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [[], [(b"content-length", b"1")]])
async def test_chunked_or_false_length_cannot_bypass_stream_limit(
    headers: list[tuple[bytes, bytes]],
) -> None:
    inner_called = False

    async def inner(_scope: Scope, _receive: Receive, _send: Send) -> None:
        nonlocal inner_called
        inner_called = True

    middleware = EvidenceClassifyBodyLimitMiddleware(inner)
    chunks = iter(
        [
            {"type": "http.request", "body": b"a" * 3000, "more_body": True},
            {"type": "http.request", "body": b"b" * 1200, "more_body": False},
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
            "path": "/api/v1/evidence/classify",
            "headers": headers,
        },
        receive,
        send,
    )

    assert not inner_called
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413


def test_main_app_registers_the_preparse_limit() -> None:
    from src.main import app

    assert any(
        middleware.cls is EvidenceClassifyBodyLimitMiddleware
        for middleware in app.user_middleware
    )
