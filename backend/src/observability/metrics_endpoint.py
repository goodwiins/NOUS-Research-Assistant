"""Prometheus scrape endpoint ``GET /metrics`` (GOO-451).

Serves the ``prometheus_client`` default ``REGISTRY`` in the text exposition
format. That one registry holds every metric the API process writes: the
OpenTelemetry instruments (``PrometheusMetricReader`` from
``configure_metrics()``), the agent metrics in
``src/services/agent/observability.py``, the cache and health counters, and the
``celery_queue_depth`` collector.

Access control. The API is internet-facing (Cloudflare tunnel) and the repo is
public, so the route is closed unless the operator sets
``METRICS_BEARER_TOKEN`` (32+ characters):

- token unset, too short, or ``ENABLE_METRICS=false``: 404 Not Found, so a
  deployment that never set the token exposes nothing;
- token set: the request must carry ``Authorization: Bearer <token>``; the
  value is compared in constant time. Anything else, including a valid user
  JWT, gets 401.

``MultiTenancyMiddleware`` exempts exactly ``/metrics`` (anchored), because the
scrape token is not a user JWT; this handler is the only gate on the route.

Worker processes. Each process has its own registry and the route is not in
Prometheus multiprocess mode: ``PrometheusMetricReader`` cannot aggregate
across processes. The deployed API runs one gunicorn worker
(``GUNICORN_WORKERS=1``), so a scrape sees the whole API. With more workers a
scrape would see whichever worker answered. Celery processes are not scraped;
their metrics are not visible here.
"""

from __future__ import annotations

import hmac
from typing import Optional, cast

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.security.utils import get_authorization_scheme_param
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest

from src.core.config import settings

METRICS_PATH = "/metrics"
MIN_TOKEN_LENGTH = 32

router = APIRouter()


def _configured_token() -> Optional[str]:
    """The scrape token, or None when the endpoint is off."""
    if not settings.ENABLE_METRICS:
        return None
    secret = settings.METRICS_BEARER_TOKEN
    if secret is None:
        return None
    token = secret.get_secret_value().strip()
    return token if len(token) >= MIN_TOKEN_LENGTH else None


def _presented_token(request: Request) -> Optional[str]:
    scheme, token = get_authorization_scheme_param(
        request.headers.get("Authorization", "")
    )
    if scheme.lower() != "bearer" or not token:
        return None
    return cast(str, token)


# A plain ``def`` on purpose: FastAPI runs it in the threadpool, and collecting
# ``celery_queue_depth`` issues blocking Redis LLEN calls.
@router.get(METRICS_PATH, include_in_schema=False)
def prometheus_metrics(request: Request) -> Response:
    """Prometheus text exposition of the API process's metrics."""
    expected = _configured_token()
    if expected is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    presented = _presented_token(request)
    if presented is None or not hmac.compare_digest(
        presented.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
