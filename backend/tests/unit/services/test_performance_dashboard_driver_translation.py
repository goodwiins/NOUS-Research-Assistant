"""Connection failures are 503s after SQLAlchemy's real error translation (GOO-750).

On the pinned runtime (``sqlalchemy==2.1.9``, ``asyncpg==0.32.0``) a connect-time
asyncpg error such as ``CannotConnectNowError`` (57P03) or
``TooManyConnectionsError`` (53300) reaches the service as a plain
``sqlalchemy.exc.DBAPIError``, which is not an ``OperationalError``. SQLAlchemy
2.0 lets the same error escape raw. A test that raises the asyncpg class from
a patched session skips that translation, so these tests open a real
``postgresql+asyncpg`` engine whose ``async_creator`` raises the driver error
and let SQLAlchemy translate it, whatever version is installed.
"""

from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, cast
from uuid import uuid4

import pytest
from asyncpg import exceptions as asyncpg_errors
from fastapi import HTTPException
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from src.api.quality import performance_dashboard as pd
from src.models.user import User, UserRole
from src.services.quality import performance_dashboard_service as svc_module
from src.services.quality.performance_dashboard_service import (
    MetricsUnavailable,
    MetricTimeRange,
    PerformanceDashboardService,
    is_transient_db_error,
)

pytestmark = pytest.mark.unit

UNAVAILABLE = "Metrics are temporarily unavailable"
NULL_DB_FIELDS = {
    "p50": None,
    "p95": None,
    "error_rate": None,
    "active_connections": None,
}

ErrorFactory = Callable[[], BaseException]

# What the driver raises when the database cannot be reached.
CONNECTION_FAILURES: List[Any] = [
    pytest.param(
        lambda: asyncpg_errors.CannotConnectNowError("starting up"),
        id="cannot-connect-now-57P03",
    ),
    pytest.param(
        lambda: asyncpg_errors.TooManyConnectionsError("too many clients"),
        id="too-many-connections-53300",
    ),
    pytest.param(
        lambda: asyncpg_errors.AdminShutdownError("terminating"),
        id="admin-shutdown-57P01",
    ),
    pytest.param(
        lambda: asyncpg_errors.ConnectionFailureError("connection failure"),
        id="connection-failure-08006",
    ),
    pytest.param(
        lambda: ConnectionRefusedError(111, "Connect call failed"), id="refused"
    ),
    pytest.param(lambda: socket.gaierror(-2, "Name or service not known"), id="dns"),
    pytest.param(lambda: asyncio.TimeoutError(), id="connect-timeout"),
]

# Errors that are not an outage: a misconfiguration or a bug, so a 500.
NOT_OUTAGES: List[Any] = [
    pytest.param(
        lambda: asyncpg_errors.InvalidPasswordError("bad password"),
        id="invalid-password-28P01",
    ),
    pytest.param(
        lambda: asyncpg_errors.UndefinedColumnError("no such column"),
        id="undefined-column-42703",
    ),
    pytest.param(lambda: RuntimeError("boom"), id="runtime"),
]


def _engine_failing_with(make_error: ErrorFactory) -> AsyncEngine:
    async def _connect() -> Any:
        raise make_error()

    return create_async_engine(
        "postgresql+asyncpg://nous:unused@db.invalid/nous", async_creator=_connect
    )


async def _translated(make_error: ErrorFactory) -> BaseException:
    """The exception SQLAlchemy really raises when the connect fails."""
    engine = _engine_failing_with(make_error)
    try:
        async with engine.connect():
            pass
    except Exception as exc:
        return exc
    finally:
        await engine.dispose()
    raise AssertionError("the connect was expected to fail")


def _patch_real_session(
    monkeypatch: pytest.MonkeyPatch, make_error: ErrorFactory
) -> None:
    """A real AsyncSession whose first query opens the failing connection."""

    @asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        engine = _engine_failing_with(make_error)
        try:
            async with AsyncSession(engine) as session:
                yield session
        finally:
            await engine.dispose()

    monkeypatch.setattr(svc_module, "get_async_session", _session)
    # No cache: every call must reach the database.
    monkeypatch.setattr(svc_module, "_overview_cache_key", lambda *_a, **_k: None)


def _user() -> User:
    return cast(
        User, SimpleNamespace(id=uuid4(), organization_id=uuid4(), role=UserRole.USER)
    )


async def _overview(user: User) -> Any:
    return await pd.get_dashboard_overview(
        time_range=MetricTimeRange.LAST_24H, current_user=user
    )


async def _dashboard(user: User) -> Any:
    return await pd.get_performance_dashboard(
        time_range=MetricTimeRange.LAST_24H, current_user=user
    )


async def _export(user: User) -> Any:
    return await pd.export_dashboard_data(
        format="json",
        time_range=MetricTimeRange.LAST_24H,
        metrics=[],
        current_user=user,
    )


async def _chart(user: User) -> Any:
    return await pd.get_metric_chart_data(
        metric_name="search_volume",
        time_range=MetricTimeRange.LAST_24H,
        granularity="hour",
        current_user=user,
    )


ROUTES: Dict[str, Callable[[User], Awaitable[Any]]] = {
    "overview": _overview,
    "dashboard": _dashboard,
    "export": _export,
    "chart": _chart,
}


# --- the classifier -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", CONNECTION_FAILURES)
async def test_translated_connection_failure_is_transient(
    make_error: ErrorFactory,
) -> None:
    assert is_transient_db_error(await _translated(make_error))


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", NOT_OUTAGES)
async def test_translated_non_connection_error_is_not_transient(
    make_error: ErrorFactory,
) -> None:
    assert not is_transient_db_error(await _translated(make_error))


def _wrapped_like_sqlalchemy_2_1(driver_error: BaseException) -> DBAPIError:
    """The 2.1 shape: a plain DBAPIError whose adapter error has the driver cause."""
    adapted = Exception(str(driver_error))
    adapted.__cause__ = driver_error
    return DBAPIError("connect", None, adapted)


@pytest.mark.parametrize(
    "driver_error",
    [
        asyncpg_errors.CannotConnectNowError("starting up"),
        asyncpg_errors.TooManyConnectionsError("too many clients"),
        asyncpg_errors.CrashShutdownError("crashed"),
        asyncpg_errors.ConnectionDoesNotExistError("closed"),
        ConnectionResetError(54, "reset"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_plain_dbapi_error_with_a_connection_cause_is_transient(
    driver_error: BaseException,
) -> None:
    # Holds on any installed SQLAlchemy, so the 2.1 shape is covered even
    # where the real translation above leaves the error raw (2.0).
    assert is_transient_db_error(_wrapped_like_sqlalchemy_2_1(driver_error))


@pytest.mark.parametrize(
    "driver_error",
    [
        asyncpg_errors.InvalidPasswordError("bad password"),
        asyncpg_errors.UndefinedColumnError("no such column"),
        asyncpg_errors.QueryCanceledError("statement timeout"),
        ValueError("bad value"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_plain_dbapi_error_with_another_cause_is_not_transient(
    driver_error: BaseException,
) -> None:
    assert not is_transient_db_error(_wrapped_like_sqlalchemy_2_1(driver_error))


# --- the routes -----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(ROUTES))
@pytest.mark.parametrize("make_error", CONNECTION_FAILURES)
async def test_route_answers_503_for_a_translated_outage(
    monkeypatch: pytest.MonkeyPatch, route: str, make_error: ErrorFactory
) -> None:
    _patch_real_session(monkeypatch, make_error)

    with pytest.raises(HTTPException) as raised:
        await ROUTES[route](_user())

    assert raised.value.status_code == 503
    assert raised.value.detail == UNAVAILABLE


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(ROUTES))
@pytest.mark.parametrize("make_error", NOT_OUTAGES)
async def test_route_answers_500_for_a_translated_non_outage(
    monkeypatch: pytest.MonkeyPatch, route: str, make_error: ErrorFactory
) -> None:
    _patch_real_session(monkeypatch, make_error)

    with pytest.raises(HTTPException) as raised:
        await ROUTES[route](_user())

    assert raised.value.status_code == 500
    assert raised.value.detail == "Internal server error"


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", CONNECTION_FAILURES)
async def test_chart_service_raises_unavailable_for_a_translated_outage(
    monkeypatch: pytest.MonkeyPatch, make_error: ErrorFactory
) -> None:
    _patch_real_session(monkeypatch, make_error)

    with pytest.raises(MetricsUnavailable):
        await PerformanceDashboardService().get_metric_chart_data(
            str(uuid4()), "search_volume", MetricTimeRange.LAST_24H
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", CONNECTION_FAILURES)
async def test_system_health_nulls_the_db_fields_for_a_translated_outage(
    monkeypatch: pytest.MonkeyPatch, make_error: ErrorFactory
) -> None:
    _patch_real_session(monkeypatch, make_error)

    metrics = await PerformanceDashboardService()._get_db_health_metrics()

    assert metrics == NULL_DB_FIELDS


@pytest.mark.asyncio
@pytest.mark.parametrize("make_error", NOT_OUTAGES)
async def test_system_health_propagates_a_translated_non_outage(
    monkeypatch: pytest.MonkeyPatch, make_error: ErrorFactory
) -> None:
    _patch_real_session(monkeypatch, make_error)

    with pytest.raises(Exception) as raised:
        await PerformanceDashboardService()._get_db_health_metrics()

    assert not isinstance(raised.value, MetricsUnavailable)
