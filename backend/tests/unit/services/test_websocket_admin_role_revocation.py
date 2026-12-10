"""GOO-918: admin-channel delivery re-checks the recipient's persisted role.

The subscribe-time check only guards new admin subscriptions, so a socket
subscribed while its user was an admin kept receiving admin events after the
role was changed. Delivery (local and peer-worker) now re-reads the active
role and tenant, fails closed when it cannot, and drops stale admin
subscriptions on a confirmed revocation. Roles, accounts and delivery are all
fakes; nothing here touches a database, Redis or a network socket.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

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


def test_target_organization_must_match_persisted_org() -> None:
    mgr = EnhancedConnectionManager()
    conn, _ = _register(mgr, "u-admin")
    record = ("admin", "org-A")
    assert wm._holds_admin_scope(record, conn, _msg(target_org="org-A")) is True
    assert wm._holds_admin_scope(record, conn, _msg(target_org="org-B")) is False
    assert wm._holds_admin_scope(None, conn, _msg()) is False
