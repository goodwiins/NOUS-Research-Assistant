"""Authenticated WSS bridge transport; delivery service owns transactions."""

import asyncio
import json
from contextlib import ExitStack
from datetime import timezone
from typing import Any
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.integrations.auth import require_interactive_user
from src.core import tenant_rls
from src.core.config import settings
from src.core.database import AsyncSessionLocal, get_db
from src.core.dependencies import get_current_user
from src.core.websocket_auth import WebSocketAuthenticator, WebSocketAuthError
from src.models.integration_grant import IntegrationGrant
from src.models.user import User
from src.schemas.harness import (
    BridgeEvent,
    NativeRequest,
    NativeRequestDTO,
    NativeResponseAck,
)
from src.schemas.integration_context import IntegrationContext
from src.services.harness.approvals import (
    NativeDecision,
    NativeRequestConflict,
    get_native_request,
    ingest_native_request,
    ingest_native_response_ack,
    native_request_context,
    resolve_native_request,
)
from src.services.harness.delivery import (
    ingest_bridge_event,
    lease_commands,
    lease_runs,
)
from src.services.integrations.context import (
    IntegrationAccessDenied,
    resolve_integration_context,
)

router = APIRouter(prefix="/harness", tags=["harness"])


@router.get("/requests/{request_id}", response_model=NativeRequestDTO)
async def read_native_request(
    request_id: UUID,
    user: User = Depends(require_interactive_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    try:
        request = await get_native_request(db, request_id, UUID(str(user.id)))
    except IntegrationAccessDenied as error:
        raise HTTPException(404, "Native request not found") from error
    return {
        "id": request["id"],
        "runId": request["run_id"],
        "method": request["method"],
        "target": request["target"],
        "targetHash": request["target_hash"],
        "expiresAt": request["expires_at"],
        "consumed": request["consumed"],
        "expired": request["expired"],
    }


@router.post("/requests/{request_id}/decision", status_code=204)
async def decide_native_request(
    request_id: UUID,
    decision: NativeDecision,
    user: User = Depends(require_interactive_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    try:
        display = await get_native_request(db, request_id, UUID(str(user.id)))
        if (
            decision.target_hash is None
            or decision.target_hash != display["target_hash"]
        ):
            raise NativeRequestConflict("Displayed native target changed")
        context = await native_request_context(db, request_id, UUID(str(user.id)))
        if context.organization_id != user.organization_id:
            raise IntegrationAccessDenied()
        await resolve_native_request(db, context, request_id, decision)
    except IntegrationAccessDenied as error:
        raise HTTPException(404, "Native request not found") from error
    except NativeRequestConflict as error:
        raise HTTPException(409, "Native request is no longer available") from error
    return Response(status_code=204)


async def _grant_context(
    db: AsyncSession, token: str, identity: dict[str, Any]
) -> IntegrationContext:
    """This socket's grant-level authority; any denial here closes it (4403)."""
    context = await resolve_integration_context(
        db, token, required_scope="harness:execute"
    )
    # A run needs one Collection: a project grant names it; an account pairing
    # grant takes each run's own (delivery._authorize). A workspace grant never
    # runs Codex.
    if context.binding_kind not in ("project", "account") or str(
        context.user_id
    ) != str(identity.get("sub")):
        raise IntegrationAccessDenied()
    return context


async def _bridge_organization(identity: dict[str, Any]) -> str | None:
    """The bridge user's organization, for the socket's tenant DB scope.

    Tenant row-level security (GOO-455): a WebSocket gets no scope from the
    tenancy middleware, and this socket reads and writes the user's runs,
    threads and messages. Read from ``users``, which has no tenant policy.
    Only looked up while the tenant DB context is on; off, nothing changes.
    """
    if not tenant_rls.is_installed():
        return None
    try:
        user_id = UUID(str(identity.get("sub")))
    except (TypeError, ValueError):
        return None
    async with AsyncSessionLocal() as db:
        organization_id = await db.scalar(
            select(User.organization_id).where(User.id == user_id)
        )
    return tenant_rls.org_id_or_none(organization_id)


@router.websocket("/connect")
async def connect(websocket: WebSocket) -> None:
    # Holds the socket's tenant DB scope, entered once the user is known.
    tenant_scope = ExitStack()
    try:
        # Loopback-only exception for a local dev backend (no TLS); mirrors the
        # bridge CLI, which also allows plain ws only to localhost.
        client = getattr(websocket, "client", None)
        loopback = (
            settings.ENVIRONMENT in {"development", "local"}
            and client is not None
            and client.host in ("127.0.0.1", "::1")
        )
        if websocket.url.scheme != "wss" and not loopback:
            raise IntegrationAccessDenied()
        identity = await WebSocketAuthenticator.authenticate(websocket)
        token = websocket.headers.get("x-nous-integration-grant", "")
        # Every session below acts for the bridge user's organization. The
        # per-frame re-authentication checks the same user (sub), and the
        # grant check rejects a token of another user.
        tenant_scope.enter_context(
            tenant_rls.db_tenant_scope(await _bridge_organization(identity))
        )
        async with AsyncSessionLocal() as db:
            await _grant_context(db, token, identity)
        await websocket.accept(
            subprotocol=WebSocketAuthenticator.get_subprotocol_response(websocket)
        )
        while True:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=45)
            if len(raw.encode()) > 16 * 1024:
                raise ValueError("frame too large")
            value = json.loads(raw)
            # Recheck access JWT and database grant on every action, including polls.
            identity = await WebSocketAuthenticator.authenticate(websocket)
            async with AsyncSessionLocal() as db:
                context = await _grant_context(db, token, identity)
                if (
                    isinstance(value, dict)
                    and set(value) == {"poll", "deviceId"}
                    and value["poll"] is True
                ):
                    commands = await lease_commands(
                        db, context, UUID(value["deviceId"])
                    )
                    grant = await db.get(
                        IntegrationGrant, context.grant_id, populate_existing=True
                    )
                    assert grant is not None
                    lease = {
                        "deviceId": str(grant.device_id),
                        "runs": await lease_runs(db, context, UUID(value["deviceId"])),
                        "expiresAt": grant.expires_at.replace(
                            tzinfo=timezone.utc
                        ).isoformat(),
                    }
                    # One bounded command per frame; a device may own many
                    # workspaces but cannot force a multi-megabyte replay frame.
                    if not commands:
                        await websocket.send_json({"commands": [], "lease": lease})
                    for command in commands:
                        await websocket.send_json(
                            {
                                "commands": [command.wire()],
                                "lease": lease,
                            }
                        )
                else:
                    event = BridgeEvent.model_validate(value)
                    try:
                        if isinstance(event.body, NativeRequest):
                            request_id, seq = await ingest_native_request(
                                db, context, event
                            )
                        elif isinstance(event.body, NativeResponseAck):
                            request_id = event.body.approvalRecordId
                            seq = await ingest_native_response_ack(db, context, event)
                        else:
                            request_id = None
                            seq = await ingest_bridge_event(db, context, event)
                    except IntegrationAccessDenied:
                        # The grant passed this frame's check, so the denial is
                        # about this run: its chat was deleted or linked to
                        # another project, its folder binding was removed, it
                        # belongs to a superseded consent, or, for a new native
                        # request, the session's recorded grant was renewed and
                        # has not yet been re-leased. The same exception
                        # also refuses a malformed or mismatched frame: an
                        # unknown run or commandId, a missing approval record,
                        # and, for a producer event or observation, a commandId
                        # of another run or generation, a deviceId, workspaceId
                        # or generation mismatch, or a ProducerEvent under a
                        # non-start command. So "run_access_denied" does not
                        # only mean access was lost. Authorization runs before
                        # the receipt lookup, so a replay of an event NOUS
                        # already stored can be refused too: a reject does not
                        # mean NOUS stored nothing for that run.
                        #
                        # Refuse the event and keep serving the device's other
                        # runs; a close starved them, because the bridge re-sends
                        # its oldest event first on every reconnect (BR-1). A
                        # renewal can revoke this socket's token mid-frame, so
                        # re-check the grant first: losing it still closes the
                        # socket with 4403.
                        await _grant_context(db, token, identity)
                        await websocket.send_json(
                            {
                                "reject": {
                                    "runId": str(event.runId),
                                    "sourceId": event.sourceId,
                                    "sourceSeq": event.sourceSeq,
                                    "generation": event.generation,
                                    "code": "run_access_denied",
                                }
                            }
                        )
                        continue
                    await websocket.send_json(
                        {
                            "ack": {
                                "runId": str(event.runId),
                                "sourceId": event.sourceId,
                                "sourceSeq": event.sourceSeq,
                                "generation": event.generation,
                                "canonicalSeq": seq,
                                **(
                                    {"approvalRecordId": str(request_id)}
                                    if request_id
                                    else {}
                                ),
                            }
                        }
                    )
    except WebSocketDisconnect:
        return
    except (IntegrationAccessDenied, WebSocketAuthError):
        await websocket.close(code=4403, reason="Bridge authorization denied")
    except (ValueError, NativeRequestConflict, ValidationError, asyncio.TimeoutError):
        await websocket.close(
            code=4400, reason="Invalid bridge frame or expired connection"
        )
    finally:
        tenant_scope.close()
