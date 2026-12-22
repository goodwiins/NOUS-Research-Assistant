"""Regression tests for ObservabilityMiddleware HTTP tracing."""

from contextlib import asynccontextmanager, contextmanager

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.observability import instrumentation
from src.observability.instrumentation import ObservabilityMiddleware
from src.observability.metrics import configure_metrics


@pytest.fixture
def observability_app():
    configure_metrics()
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    return app


@pytest.mark.unit
def test_observability_middleware_handles_requests(observability_app):
    """Middleware must use async_trace_span correctly (async with, not with)."""
    with TestClient(observability_app, raise_server_exceptions=False) as client:
        response = client.get("/health")

    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok"}
    assert response.headers.get("x-correlation-id")


class _Span:
    def set_attribute(self, *_args):
        pass

    def set_status(self, *_args):
        pass


@pytest.mark.unit
def test_request_span_omits_query_capabilities(observability_app, monkeypatch):
    captured = {}

    @asynccontextmanager
    async def capture_span(_name, *, attributes):
        captured.update(attributes)
        yield _Span()

    monkeypatch.setattr(instrumentation, "async_trace_span", capture_span)

    with TestClient(observability_app) as client:
        response = client.get(
            "/health?poll_token=redeemable-secret",
            headers={"referer": "https://example.invalid/?token=referrer-secret"},
        )

    assert response.status_code == 200
    assert captured["http.url"].endswith("/health")
    assert "redeemable-secret" not in str(captured)
    assert "referrer-secret" not in str(captured)


@pytest.mark.unit
def test_outbound_span_omits_query_capabilities(monkeypatch):
    captured = {}

    @contextmanager
    def capture_span(_name, *, attributes):
        captured.update(attributes)
        yield _Span()

    monkeypatch.setattr(instrumentation, "trace_span", capture_span)

    def respond(request):
        assert request.url.query == b"api_key=outbound-secret"
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        instrumentation.HTTPClientInstrumentation.instrument_httpx_client(client)
        response = client.get("https://example.invalid/health?api_key=outbound-secret")

    assert response.status_code == 200
    assert captured["http.url"] == "https://example.invalid/health"
    assert "outbound-secret" not in str(captured)
