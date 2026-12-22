"""Actor-scoped E2B identity and live workspace authorization."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, Protocol, TypeVar
from uuid import UUID

from src.services.agent.tool_session import resolve_tool_user, tool_session
from src.services.threads.workspace_access import get_thread, thread_viewer_is_trusted

logger = logging.getLogger(__name__)
T = TypeVar("T")
ACCESS_CHECK_INTERVAL_SECONDS = 0.5


class _SandboxManager(Protocol):
    async def cleanup(self, thread_id: str) -> None: ...


class SandboxAccessDenied(Exception):
    """The actor no longer has permission to use this thread's sandbox."""


@dataclass(frozen=True)
class SandboxScope:
    organization_id: str | None
    user_id: str
    thread_id: str

    @property
    def key(self) -> str:
        # UUIDs are canonicalized before any manager call. A null organization
        # is explicit; user and thread still isolate users in that case.
        org = self.organization_id or "none"
        return f"org:{org}:user:{self.user_id}:thread:{self.thread_id}"


async def _has_live_access(scope: SandboxScope) -> bool:
    """Reload the actor and canonical workspace grant in a fresh transaction."""
    try:
        uid = UUID(scope.user_id)
        tid = UUID(scope.thread_id)
        org = UUID(scope.organization_id) if scope.organization_id else None
        async with tool_session() as db:
            actor = await resolve_tool_user(db, str(uid), str(org) if org else None)
            if actor is None or actor.organization_id != org:
                return False
            thread = await get_thread(
                db,
                tid,
                uid,
                include_messages=False,
                authorize_bound_document=True,
            )
            return thread is not None and thread_viewer_is_trusted(thread, uid)
    except (ValueError, TypeError):
        return False
    except Exception:
        logger.warning("E2B authorization check failed", exc_info=True)
        return False


async def run_sandbox_operation(
    scope: SandboxScope,
    operation: Callable[[], Awaitable[T]],
    *,
    manager: _SandboxManager,
) -> T:
    """Check before, during, and after an E2B effect; discard on revocation.

    Cancellation reaches SandboxManager.execute, which kills an in-flight box
    rather than leaving remote user code running after a membership removal.
    """
    if not await _has_live_access(scope):
        await manager.cleanup(scope.key)
        raise SandboxAccessDenied

    task = asyncio.ensure_future(operation())
    try:
        while not task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(task), timeout=ACCESS_CHECK_INTERVAL_SECONDS
                )
            except asyncio.TimeoutError:
                if not await _has_live_access(scope):
                    raise SandboxAccessDenied
        result = await task
        if not await _has_live_access(scope):
            raise SandboxAccessDenied
        return result
    except SandboxAccessDenied:
        task.cancel()
        try:
            await task
        except (Exception, asyncio.CancelledError):
            pass
        # A completed operation could have mutated a box just before the
        # final check. Revoke its cached state as well.
        await manager.cleanup(scope.key)
        raise
    except asyncio.CancelledError:
        task.cancel()
        try:
            await task
        except (Exception, asyncio.CancelledError):
            pass
        raise
