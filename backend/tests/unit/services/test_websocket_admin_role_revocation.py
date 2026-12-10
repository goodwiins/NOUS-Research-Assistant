"""GOO-918: admin-channel delivery re-checks the recipient's persisted role.

The subscribe-time check only guards new admin subscriptions, so a socket
subscribed while its user was an admin kept receiving admin events after the
role was changed. Delivery (local and peer-worker) now re-reads the active
role and tenant, fails closed when it cannot, and drops stale admin
subscriptions on a confirmed revocation. Roles, accounts and delivery are all
fakes; nothing here touches a database, Redis or a network socket.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.models.user import UserRole
from src.services.websocket import websocket_manager as wm
from src.services.websocket.websocket_manager import (
    ConnectionInfo,
    EnhancedConnectionManager,
    MessageType,
    WebSocketMessage,
)

pytestmark = pytest.mark.unit

State = Optional[Dict[str, Tuple[str, str]]]


class FakeWS:
    def __init__(self) -> None:
        self.sent: list = []

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    async def close(self, *args: object, **kwargs: object) -> None:
        pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _msg(
    channel: str = "admin_alerts", target_org: Optional[str] = None
) -> WebSocketMessage:
    return WebSocketMessage(
        type=MessageType.SYSTEM_NOTIFICATION,
        data={"x": 1},
        timestamp=_now(),
        target_channels=[channel],
        target_organization=target_org,
    )


def _register(
    mgr: EnhancedConnectionManager,
    user_id: str,
    org_id: str = "org-A",
    channels: tuple = ("admin_alerts", "document_processing"),
) -> Tuple[ConnectionInfo, FakeWS]:
    ws = FakeWS()
    cid = f"c-{user_id}"
    conn = ConnectionInfo(
        user_id=user_id,
        organization_id=org_id,
        connection_id=cid,
        websocket=ws,
        connected_at=_now(),
        last_heartbeat=_now(),
        subscribed_channels=set(channels),
        # Connect-time snapshot says admin for everyone; delivery must not trust it.
        client_info={"role": "ADMIN"},
    )
    mgr.active_connections[cid] = conn
    mgr.user_connections[user_id].add(cid)
    mgr.organization_connections[org_id].add(cid)
    for ch in channels:
        mgr.channel_subscribers[ch].add(cid)
    return conn, ws


def _roles(state: State) -> AsyncMock:
    return AsyncMock(return_value=state)


def _peer_payload(mgr: EnhancedConnectionManager, message: WebSocketMessage) -> dict:
    channel = message.target_channels[0]
    return {
        "kind": "channel",
        "target": channel,
        "channel": channel,
        "message": mgr._serialize_for_cluster(message),
        "source_instance": "peer-worker",
    }


async def _deliver(
    mgr: EnhancedConnectionManager, message: WebSocketMessage, path: str
) -> None:
    if path == "local":
        await mgr.broadcast_to_channel(message.target_channels[0], message)
    else:
        await mgr._dispatch_cluster_message(_peer_payload(mgr, message))


PATHS = pytest.mark.parametrize("path", ["local", "peer"])


# --- delivery gate --------------------------------------------------------


@PATHS
async def test_revoked_role_gets_no_admin_event_and_loses_admin_subscription(
    path: str,
) -> None:
    mgr = EnhancedConnectionManager()
    conn, ws = _register(mgr, "u-demoted")
    with patch.object(
        wm, "_load_admin_recipient_state", _roles({"u-demoted": ("user", "org-A")})
    ):
        await _deliver(mgr, _msg(), path)

    assert ws.sent == []
    assert "admin_alerts" not in conn.subscribed_channels
    assert "admin_alerts" not in mgr.channel_subscribers
    # Ordinary subscriptions survive the cleanup.
    assert "document_processing" in conn.subscribed_channels
    assert conn.connection_id in mgr.channel_subscribers["document_processing"]


@PATHS
async def test_authorized_admin_still_receives_admin_event(path: str) -> None:
    mgr = EnhancedConnectionManager()
    conn, ws = _register(mgr, "u-admin")
    with patch.object(
        wm, "_load_admin_recipient_state", _roles({"u-admin": ("admin", "org-A")})
    ):
        await _deliver(mgr, _msg(target_org="org-A"), path)

    assert len(ws.sent) == 1
    assert "admin_alerts" in conn.subscribed_channels


@PATHS
async def test_lookup_failure_fails_closed_without_dropping_subscription(
    path: str,
) -> None:
    mgr = EnhancedConnectionManager()
    conn, ws = _register(mgr, "u-admin")
    with patch.object(wm, "_load_admin_recipient_state", _roles(None)):
        await _deliver(mgr, _msg(), path)

    assert ws.sent == []
    # Nothing was confirmed, so the subscription is kept for the next event.
    assert "admin_alerts" in conn.subscribed_channels
    assert conn.connection_id in mgr.channel_subscribers["admin_alerts"]


@PATHS
async def test_mixed_recipients_only_current_admins_receive(path: str) -> None:
    mgr = EnhancedConnectionManager()
    _, admin_ws = _register(mgr, "u-admin")
    demoted, demoted_ws = _register(mgr, "u-demoted")
    inactive, inactive_ws = _register(mgr, "u-inactive")
    state = {"u-admin": ("admin", "org-A"), "u-demoted": ("analyst", "org-A")}
    with patch.object(wm, "_load_admin_recipient_state", _roles(state)):
        await _deliver(mgr, _msg(), path)

    assert len(admin_ws.sent) == 1
    assert demoted_ws.sent == [] and inactive_ws.sent == []
    assert "admin_alerts" not in demoted.subscribed_channels
    assert "admin_alerts" not in inactive.subscribed_channels


@PATHS
async def test_admin_of_another_tenant_is_not_authorized(path: str) -> None:
    mgr = EnhancedConnectionManager()
    conn, ws = _register(mgr, "u-moved", org_id="org-A")
    with patch.object(
        wm, "_load_admin_recipient_state", _roles({"u-moved": ("admin", "org-B")})
    ):
        await _deliver(mgr, _msg(), path)

    assert ws.sent == []
    assert "admin_alerts" not in conn.subscribed_channels


@PATHS
async def test_ordinary_channel_delivery_skips_role_lookup(path: str) -> None:
    mgr = EnhancedConnectionManager()
    _, ws = _register(mgr, "u-user")
    lookup = _roles(None)
    with patch.object(wm, "_load_admin_recipient_state", lookup):
        await _deliver(
            mgr, _msg(channel="document_processing", target_org="org-A"), path
        )

    assert len(ws.sent) == 1
    lookup.assert_not_awaited()


@PATHS
async def test_mixed_admin_and_public_channels_withhold_the_entire_event_from_nonadmins(
    path: str,
) -> None:
    """One payload addressed to an admin channel cannot leak via a public one."""
    mgr = EnhancedConnectionManager()
    _, admin_ws = _register(mgr, "u-admin", channels=("admin_alerts",))
    public_conn, public_ws = _register(
        mgr, "u-public", channels=("document_processing",)
    )
    message = _msg(target_org="org-A")
    message.target_channels.append("document_processing")
    lookup = _roles({"u-admin": ("admin", "org-A"), "u-public": ("user", "org-A")})

    with patch.object(wm, "_load_admin_recipient_state", lookup):
        if path == "local":
            await mgr.broadcast_to_channels(
                ["admin_alerts", "document_processing"], message
            )
        else:
            payload = {
                "kind": "channels",
                "targets": ["admin_alerts", "document_processing"],
                "target": "admin_alerts",
                "message": mgr._serialize_for_cluster(message),
                "source_instance": "peer-worker",
            }
            await mgr._dispatch_cluster_message(payload)

    assert len(admin_ws.sent) == 1
    assert public_ws.sent == []
    assert "document_processing" in public_conn.subscribed_channels
    lookup.assert_awaited_once()


# --- persisted role lookup --------------------------------------------------


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return self._rows


def _session_factory(db: object) -> Callable[[], MagicMock]:
    def make() -> MagicMock:
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=db)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    return make


async def test_role_lookup_normalizes_persisted_role_and_org() -> None:
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Rows([("u-1", UserRole.ADMIN, "org-A")]))
    with patch.object(wm, "get_async_session", new=_session_factory(db)):
        state = await wm._load_admin_recipient_state({"u-1", "u-gone"})

    assert state == {"u-1": ("admin", "org-A")}  # inactive user absent


async def test_role_lookup_error_returns_none() -> None:
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=RuntimeError("db down"))
    with patch.object(wm, "get_async_session", new=_session_factory(db)):
        assert await wm._load_admin_recipient_state({"u-1"}) is None


async def test_role_lookup_queries_live_active_rows() -> None:
    """Exercise SQL filtering and enum/UUID decoding with an actual session."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    admin_id, demoted_id, inactive_id, deleted_id = (uuid4() for _ in range(4))
    org_id = uuid4()
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "CREATE TABLE users (id CHAR(36) PRIMARY KEY, role VARCHAR(32), "
                    "organization_id CHAR(36), is_active BOOLEAN, is_deleted BOOLEAN)"
                )
            )
            for user_id, role, active, deleted in (
                (admin_id, "ADMIN", True, False),
                (demoted_id, "USER", True, False),
                (inactive_id, "ADMIN", False, False),
                (deleted_id, "ADMIN", True, True),
            ):
                await connection.execute(
                    text(
                        "INSERT INTO users (id, role, organization_id, is_active, "
                        "is_deleted) VALUES (:id, :role, :org, :active, :deleted)"
                    ),
                    {
                        "id": str(user_id),
                        "role": role,
                        "org": str(org_id),
                        "active": active,
                        "deleted": deleted,
                    },
                )

        maker = async_sessionmaker(engine)

        @asynccontextmanager
        async def session() -> AsyncIterator[AsyncSession]:
            async with maker() as db:
                yield db

        with patch.object(wm, "get_async_session", session):
            state = await wm._load_admin_recipient_state(
                {
                    str(user_id)
                    for user_id in (admin_id, demoted_id, inactive_id, deleted_id)
                }
            )

        assert state == {
            str(admin_id): ("admin", str(org_id)),
            str(demoted_id): ("user", str(org_id)),
        }
    finally:
        await engine.dispose()


def test_target_organization_must_match_persisted_org() -> None:
    mgr = EnhancedConnectionManager()
    conn, _ = _register(mgr, "u-admin")
    record = ("admin", "org-A")
    assert wm._holds_admin_scope(record, conn, _msg(target_org="org-A")) is True
    assert wm._holds_admin_scope(record, conn, _msg(target_org="org-B")) is False
    assert wm._holds_admin_scope(None, conn, _msg()) is False
