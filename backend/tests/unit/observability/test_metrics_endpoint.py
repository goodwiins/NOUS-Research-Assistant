"""GOO-451: the real app serves ``GET /metrics`` to a token-holding scraper only.

Mutation checks (docs/engineering/testing.md):
- backend/src/observability/metrics_endpoint.py:prometheus_metrics — drop the
  ``compare_digest`` check: the missing/wrong/user-token cases fail.
- same file:_configured_token — return the token when it is shorter than
  ``MIN_TOKEN_LENGTH``: ``test_short_token_keeps_endpoint_closed`` fails.
- backend/src/middleware/multi_tenancy.py — remove the ``^/metrics$`` exemption:
  ``test_scrape_returns_exposition_with_app_metrics`` gets the middleware's 401.
- backend/src/observability/metrics.py:configure_metrics — drop the previous
  provider shutdown: ``test_no_metric_family_is_repeated`` fails (two
  ``target_info`` families).
- backend/src/observability/instrumentation.py:instrument_app — call
  ``configure_metrics()`` again instead of ``get_meter()``:
  ``test_instrument_app_keeps_the_configured_meter_provider`` fails.
"""

from __future__ import annotations

from typing import Iterator, List, Optional, cast
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from prometheus_client.parser import text_string_to_metric_families
from pydantic import SecretStr
from starlette.testclient import TestClient

from src.core.config import settings
from src.observability import metrics as metrics_mod

pytestmark = pytest.mark.unit

# Built by concatenation so secret scanners do not read it as a credential.
_TOKEN = "scrape-" + "x" * 40
_WRONG_TOKEN = "scrape-" + "y" * 40


@pytest.fixture(scope="module")
def app() -> FastAPI:
    from src.main import app as main_app

    return main_app


@pytest.fixture
def client(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "ENABLE_METRICS", True)
    monkeypatch.setattr(settings, "METRICS_BEARER_TOKEN", SecretStr(_TOKEN))
    with patch(
        "src.middleware.multi_tenancy._verified_token_data",
        side_effect=AssertionError("tenancy middleware must not inspect /metrics"),
    ):
        yield TestClient(app)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


def _scrape(client: TestClient) -> str:
    response = client.get("/metrics", headers=_auth(_TOKEN))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/plain")
    return cast(str, response.text)


def test_scrape_returns_exposition_with_app_metrics(client: TestClient) -> None:
    assert client.get("/health").status_code == 200

    families = {f.name: f for f in text_string_to_metric_families(_scrape(client))}

    http_requests = families.get("http_requests")
    assert http_requests is not None, sorted(families)
    health_samples = [
        s
        for s in http_requests.samples
        if s.name == "http_requests_total" and s.labels.get("path") == "/health"
    ]
    assert health_samples and health_samples[0].value >= 1
    assert health_samples[0].labels["status_class"] == "2xx"


def test_instrument_app_keeps_the_configured_meter_provider() -> None:
    # OpenTelemetry keeps the first global MeterProvider, so instrument_app()
    # must reuse the one main.py configured: rebuilding it would shut down the
    # provider that stays global, and the global meter would stop exporting.
    from src.observability.instrumentation import instrument_app

    metrics_mod.configure_metrics()
    provider, meter = metrics_mod._meter_provider, metrics_mod._meter
    assert provider is not None

    instrument_app(FastAPI())

    assert metrics_mod._meter_provider is provider
    assert metrics_mod._meter is meter
    assert not provider._shutdown_once._done  # still live


def test_no_metric_family_is_repeated(client: TestClient) -> None:
    # main.py and instrument_app() both call configure_metrics(). A superseded
    # provider that holds data would repeat target_info and http_requests next
    # to the new one, and Prometheus rejects such a scrape.
    assert client.get("/health").status_code == 200
    metrics_mod.configure_metrics()
    assert client.get("/health").status_code == 200

    type_lines = [
        line.split()[2]
        for line in _scrape(client).splitlines()
        if line.startswith("# TYPE ")
    ]
    repeated = sorted({name for name in type_lines if type_lines.count(name) > 1})
    assert repeated == []


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "Bearer " + _WRONG_TOKEN,
        "Bearer " + _TOKEN[:-1],
        "Basic " + _TOKEN,
        "Bearer",
        _TOKEN,
    ],
)
def test_missing_or_wrong_token_is_refused(
    client: TestClient, authorization: Optional[str]
) -> None:
    headers = {} if authorization is None else {"Authorization": authorization}

    response = client.get("/metrics", headers=headers)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert "http_requests_total" not in response.text


def test_user_jwt_is_refused(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """A token the tenancy middleware would accept still cannot scrape, and
    the middleware never sees the /metrics request."""
    from src.core.security import TokenData

    monkeypatch.setattr(settings, "METRICS_BEARER_TOKEN", SecretStr(_TOKEN))
    seen: List[str] = []

    async def _accept_any(request: object) -> TokenData:
        seen.append("called")
        return TokenData(user_id="00000000-0000-0000-0000-000000000001")

    with patch("src.middleware.multi_tenancy._verified_token_data", _accept_any):
        response = TestClient(app).get(
            "/metrics", headers=_auth("eyJhbGciOiJIUzI1NiJ9.e30." + "sig")
        )

    assert response.status_code == 401
    assert seen == []


def test_scrape_token_opens_no_other_route(client: TestClient, app: FastAPI) -> None:
    with patch("src.middleware.multi_tenancy._verified_token_data", return_value=None):
        response = TestClient(app).get("/api/v1/threads", headers=_auth(_TOKEN))

    assert response.status_code == 401
    assert "http_requests_total" not in response.text


@pytest.mark.parametrize("token", [None, "", "short-" + "z" * 10])
def test_short_token_keeps_endpoint_closed(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, token: Optional[str]
) -> None:
    monkeypatch.setattr(
        settings, "METRICS_BEARER_TOKEN", None if token is None else SecretStr(token)
    )
    response = TestClient(app).get("/metrics", headers=_auth(token) if token else {})

    assert response.status_code == 404
    assert "http_requests_total" not in response.text


def test_metrics_disabled_keeps_endpoint_closed(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "METRICS_BEARER_TOKEN", SecretStr(_TOKEN))
    monkeypatch.setattr(settings, "ENABLE_METRICS", False)

    response = TestClient(app).get("/metrics", headers=_auth(_TOKEN))

    assert response.status_code == 404


def test_metrics_route_is_not_in_openapi(app: FastAPI) -> None:
    assert "/metrics" not in app.openapi()["paths"]
