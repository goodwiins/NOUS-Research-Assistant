"""Tenant metrics must exclude other organizations' activity."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi.routing import APIRoute
from sqlalchemy.dialects import postgresql

from src.api.realtime import realtime_document_status as realtime
from src.api.realtime import websocket_v2
from src.core.dependencies import require_platform_operator
from src.models.organization import Organization
from src.services.infrastructure.status_update_service import (
    StatusUpdateService,
    SystemStatus,
)
from src.services.websocket.websocket_manager import (
    ConnectionInfo,
    EnhancedConnectionManager,
)

pytestmark = pytest.mark.unit

ORG_A = UUID("11111111-1111-1111-1111-111111111111")
ORG_B = UUID("22222222-2222-2222-2222-222222222222")


def _connection(connection_id: str, user_id: str, org_id: UUID) -> ConnectionInfo:
    now = datetime.now(timezone.utc)
    return ConnectionInfo(
        user_id=user_id,
        organization_id=str(org_id),
        connection_id=connection_id,
        websocket=MagicMock(),
        connected_at=now,
        last_heartbeat=now,
        subscribed_channels={"document_processing"},
        client_info={},
    )


def test_connection_statistics_exclude_foreign_tenant() -> None:
    manager = EnhancedConnectionManager()
    for connection in (
        _connection("a-1", "user-a", ORG_A),
        _connection("a-2", "user-a", ORG_A),
        _connection("b-1", "user-b", ORG_B),
    ):
        manager.active_connections[connection.connection_id] = connection
        manager.channel_subscribers["document_processing"].add(connection.connection_id)
    manager.channel_subscribers["private_foreign_channel"].add("b-1")

    own = manager.get_connection_stats(str(ORG_A))
    assert own["total_connections"] == 2
    assert own["unique_users"] == 1
    assert own["unique_organizations"] == 1
    assert own["channel_subscriptions"]["document_processing"] == 2
    assert "private_foreign_channel" not in own["channel_subscriptions"]
    assert manager.get_connection_stats()["total_connections"] == 3


async def test_processing_statistics_query_is_tenant_scoped() -> None:
    session = AsyncMock()
    session.execute.return_value = MagicMock()
    session.execute.return_value.scalar.return_value = 1
    context = AsyncMock()
    context.__aenter__.return_value = session
    context.__aexit__.return_value = None

    manager = MagicMock()
    manager.get_connection_stats.return_value = {"total_connections": 2}
    with (
        patch(
            "src.services.infrastructure.status_update_service.get_async_session",
            return_value=context,
        ),
        patch(
            "src.services.infrastructure.status_update_service.connection_manager",
            manager,
        ),
    ):
        result = await StatusUpdateService().get_system_status(ORG_A)

    assert result.average_processing_time_seconds == 1.0
    assert session.execute.await_count == 5
    for call in session.execute.await_args_list:
        statement = call.args[0]
        params = statement.compile(dialect=postgresql.dialect()).params
        assert ORG_A in params.values()
    manager.get_connection_stats.assert_called_once_with(str(ORG_A))


async def test_tenant_metrics_request_scopes_both_services() -> None:
    status = SystemStatus(0, 0, 0, 0, 2.5, 0, 0, 0, 2, 0)
    status_service = SimpleNamespace(get_system_status=AsyncMock(return_value=status))
    manager = SimpleNamespace(
        get_connection_stats=MagicMock(
            return_value={
                "total_connections": 2,
                "channel_subscriptions": {"document_processing": 2},
            }
        )
    )
    db = AsyncMock()
    db.execute.return_value = MagicMock()
    db.execute.return_value.scalar.return_value = 0

    with (
        patch.object(realtime, "status_update_service", status_service),
        patch.object(realtime, "connection_manager", manager),
    ):
        result = await realtime.get_realtime_system_metrics(
            current_user=MagicMock(),
            organization=Organization(
                id=ORG_A, name="Tenant A", storage_limit_bytes=1024
            ),
            session=db,
        )

    assert result.active_connections == 2
    assert result.average_processing_time_seconds == 2.5
    assert result.websocket_connections_by_channel == {"document_processing": 2}
    status_service.get_system_status.assert_awaited_once_with(ORG_A)
    manager.get_connection_stats.assert_called_once_with(str(ORG_A))


def test_global_websocket_health_requires_platform_operator() -> None:
    route = next(
        route
        for route in websocket_v2.router.routes
        if isinstance(route, APIRoute) and route.path.endswith("/health")
    )
    assert require_platform_operator in [
        dependency.call for dependency in route.dependant.dependencies
    ]
