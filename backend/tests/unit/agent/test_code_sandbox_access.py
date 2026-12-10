"""GOO-928: a shared thread never shares a stateful E2B box across actors."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.models.user import User
from src.services.agent import code_sandbox_access as access
from src.services.agent import tools_impl
from src.services.sandbox import e2b_sandbox_manager as sandbox

pytestmark = pytest.mark.unit


def _actor(user_id: Any, org_id: Any) -> User:
    return cast(User, SimpleNamespace(id=user_id, organization_id=org_id))


@pytest.mark.asyncio
async def test_shared_thread_uses_distinct_boxes_and_same_actor_keeps_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread_id, org_id = uuid4(), uuid4()
    alice, bob = _actor(uuid4(), org_id), _actor(uuid4(), org_id)
    state: dict[str, dict[str, str]] = {}
    seen: list[str] = []

    class Manager:
        is_available = True

        async def execute(
            self, *, thread_id: str, code: str, language: str, timeout: int
        ) -> sandbox.ExecutionResult:
            seen.append(thread_id)
            box = state.setdefault(thread_id, {})
            if code.startswith("secret="):
                box["secret"] = code.partition("=")[2]
            return sandbox.ExecutionResult(
                stdout=box.get("secret", ""),
                stderr="",
                exit_code=0,
                execution_time_ms=1,
            )

        async def cleanup(self, thread_id: str) -> None:
            state.pop(thread_id, None)

    manager = Manager()
    monkeypatch.setattr(sandbox, "get_sandbox_manager", lambda: manager)
    monkeypatch.setattr(access, "_has_live_access", AsyncMock(return_value=True))

    first = await tools_impl._tool_execute_code(
        {"code": "secret=alice-value"}, str(thread_id), alice
    )
    other = await tools_impl._tool_execute_code({"code": "pass"}, str(thread_id), bob)
    again = await tools_impl._tool_execute_code({"code": "pass"}, str(thread_id), alice)

    assert first["stdout"] == "alice-value"
    assert other["stdout"] == ""
    assert again["stdout"] == "alice-value"
    assert seen[0] == seen[2] != seen[1]
    assert str(alice.id) in seen[0] and str(bob.id) in seen[1]
    assert str(org_id) in seen[0]


@pytest.mark.asyncio
async def test_canonical_workspace_grant_and_live_actor_are_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid, tid, oid = uuid4(), uuid4(), uuid4()
    scope = access.SandboxScope(str(oid), str(uid), str(tid))
    membership = {
        "live": True,
        "visible": True,
        "trusted": True,
        "document_allowed": True,
    }
    db = object()
    calls: list[tuple] = []

    @asynccontextmanager
    async def session() -> AsyncIterator[object]:
        yield db

    async def resolve(actual_db: Any, user_id: str, org_id: str) -> Any:
        calls.append((actual_db, user_id, org_id))
        return _actor(uid, oid) if membership["live"] else None

    async def get(
        actual_db: Any,
        thread_id: Any,
        user_id: Any,
        *,
        include_messages: bool,
        authorize_bound_document: bool,
    ) -> Any:
        calls.append(
            (
                actual_db,
                thread_id,
                user_id,
                include_messages,
                authorize_bound_document,
            )
        )
        return (
            object()
            if membership["visible"]
            and (not authorize_bound_document or membership["document_allowed"])
            else None
        )

    monkeypatch.setattr(access, "tool_session", session)
    monkeypatch.setattr(access, "resolve_tool_user", resolve)
    monkeypatch.setattr(access, "get_thread", get)
    monkeypatch.setattr(
        access, "thread_viewer_is_trusted", lambda *_: membership["trusted"]
    )

    assert await access._has_live_access(scope)
    assert calls == [(db, str(uid), str(oid)), (db, tid, uid, False, True)]
    # A public workspace can be read, but public-only viewers cannot run code.
    membership["trusted"] = False
    assert not await access._has_live_access(scope)
    membership["trusted"] = True
    membership["visible"] = False
    assert not await access._has_live_access(scope)
    membership["visible"] = True
    # The workspace grant remains, but the branch's bound PDF was revoked.
    membership["document_allowed"] = False
    assert not await access._has_live_access(scope)
    membership["document_allowed"] = True
    membership["live"] = False
    assert not await access._has_live_access(scope)
    assert not await access._has_live_access(
        access.SandboxScope(str(oid), str(uid), "bad")
    )

    membership["live"] = True

    async def database_error(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(access, "get_thread", database_error)
    assert not await access._has_live_access(scope)


@pytest.mark.asyncio
async def test_revocation_during_cell_cancels_and_discards_box(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = access.SandboxScope(str(uuid4()), str(uuid4()), str(uuid4()))
    started = asyncio.Event()
    cancelled = asyncio.Event()
    grant = {"allowed": True}

    async def live(_scope: access.SandboxScope) -> bool:
        return grant["allowed"]

    async def operation() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    manager = SimpleNamespace(cleanup=AsyncMock())
    monkeypatch.setattr(access, "_has_live_access", live)
    monkeypatch.setattr(access, "ACCESS_CHECK_INTERVAL_SECONDS", 0.01)

    running = asyncio.create_task(
        access.run_sandbox_operation(scope, operation, manager=manager)
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    grant["allowed"] = False
    with pytest.raises(access.SandboxAccessDenied):
        await asyncio.wait_for(running, timeout=1)
    assert cancelled.is_set()
    manager.cleanup.assert_awaited_once_with(scope.key)


@pytest.mark.asyncio
async def test_revoked_before_effect_never_calls_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = access.SandboxScope(str(uuid4()), str(uuid4()), str(uuid4()))
    manager = SimpleNamespace(cleanup=AsyncMock())
    effect = AsyncMock()
    monkeypatch.setattr(access, "_has_live_access", AsyncMock(return_value=False))
    with pytest.raises(access.SandboxAccessDenied):
        await access.run_sandbox_operation(scope, effect, manager=manager)
    effect.assert_not_awaited()
    manager.cleanup.assert_awaited_once_with(scope.key)


@pytest.mark.asyncio
async def test_revoked_during_install_never_runs_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _actor(uuid4(), uuid4())
    thread_id = str(uuid4())
    grant = {"allowed": True}

    async def live(_scope: access.SandboxScope) -> bool:
        return grant["allowed"]

    class Manager:
        is_available = True

        def __init__(self) -> None:
            self.execute = AsyncMock()
            self.cleanup = AsyncMock()

        async def install_packages(
            self, *_args: Any, **_kwargs: Any
        ) -> sandbox.ExecutionResult:
            grant["allowed"] = False
            return sandbox.ExecutionResult("", "", 0, 1)

    manager = Manager()
    monkeypatch.setattr(access, "_has_live_access", live)
    monkeypatch.setattr(sandbox, "get_sandbox_manager", lambda: manager)
    result = await tools_impl._tool_execute_code(
        {"code": "print('secret')", "packages": ["numpy"]}, thread_id, user
    )
    assert result == {"error": "Code execution access revoked"}
    manager.execute.assert_not_awaited()
    manager.cleanup.assert_awaited_once()
