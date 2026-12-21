"""Celery tasks' tenant row-level security scope (GOO-455).

Pins: every exemption names a task Celery really registers (a typo would
silently leave a task unscoped and, once enforced, blind); the prerun signal
enters the exemption and postrun always leaves it, so a worker thread never
carries it into the next task; unlisted tasks run with no scope; and the
agent run task is not exempt, it scopes itself to the run owner.

For threads, chat messages and agent runs (tr02) it also pins the beat
sweeps and queue tasks that read them across organizations as exempt, the
agent run's claim and fail writes as exempt blocks, the realtime
WebSocket's channel check as acting for the connection's organization, the
harness socket's organization lookup as skipped while the context is off,
and, while on, the harness socket's sessions as acting for the bridge user's
organization, with the scope reset when the socket fails after auth.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

from src.core.tenant_rls import current_db_tenant_scope, tenant_settings
from src.tasks import tenant_db_scope
from src.tasks.tenant_db_scope import CELERY_TENANT_RLS_EXEMPT_TASKS

pytestmark = pytest.mark.unit


def _registered_task_names() -> set[str]:
    """Names of the task objects the worker's modules define.

    Read from the task objects, not ``celery_app.tasks``: some modules
    register on ``celery.current_app``, which an earlier test that builds its
    own Celery app can replace.
    """
    from celery.app.task import Task

    from src.tasks.celery_app import celery_app

    names = set(celery_app.tasks.keys())
    for module_name in celery_app.conf.include:
        module = importlib.import_module(module_name)
        names.update(
            value.name for value in vars(module).values() if isinstance(value, Task)
        )
    return names


def test_every_exemption_names_a_registered_task() -> None:
    missing = set(CELERY_TENANT_RLS_EXEMPT_TASKS) - _registered_task_names()
    assert not missing, f"exemptions for unknown tasks: {sorted(missing)}"


def test_every_exemption_has_a_reason() -> None:
    for name, reason in CELERY_TENANT_RLS_EXEMPT_TASKS.items():
        assert reason.strip(), name


def test_agent_run_task_is_not_exempt() -> None:
    assert (
        "src.tasks.agent_run_tasks.run_agent_job" not in CELERY_TENANT_RLS_EXEMPT_TASKS
    )


def test_prerun_enters_and_postrun_leaves_the_exemption() -> None:
    task = SimpleNamespace(name="src.tasks.reconcile_tasks.reconcile_satellite_indexes")
    tenant_db_scope._on_task_prerun(task_id="t-1", task=task)
    try:
        assert tenant_settings() == {"org_id": "", "exempt": "on"}
        scope = current_db_tenant_scope()
        assert scope is not None and "reconcile_satellite_indexes" in (
            scope.exempt_reason or ""
        )
    finally:
        tenant_db_scope._on_task_postrun(task_id="t-1")
    assert current_db_tenant_scope() is None
    assert "t-1" not in tenant_db_scope._tokens


def test_unlisted_task_gets_no_scope() -> None:
    task = SimpleNamespace(name="src.tasks.retention_tasks.purge_synthetic_threads")
    tenant_db_scope._on_task_prerun(task_id="t-2", task=task)
    assert current_db_tenant_scope() is None
    tenant_db_scope._on_task_postrun(task_id="t-2")


def test_signals_are_connected_by_the_celery_app() -> None:
    from celery.signals import task_postrun, task_prerun

    import src.tasks.celery_app  # noqa: F401

    # Receivers are keyed by (dispatch_uid, sender id).
    assert any(key[0] == "tenant_rls_prerun" for key, _r in task_prerun.receivers)
    assert any(key[0] == "tenant_rls_postrun" for key, _r in task_postrun.receivers)


# --- threads, chat_messages, agent_runs (tr02_tenant_rls_chat_runs) ---------


@pytest.mark.parametrize(
    "name",
    [
        "src.tasks.agent_run_tasks.sweep_stale_agent_runs",
        "src.tasks.harness_dispatch.dispatch_harness",
        "src.tasks.artifact_tasks.drain_artifacts",
        "src.tasks.retention_tasks.purge_soft_deleted_threads",
        "tasks.summarize_thread",
    ],
)
def test_cross_tenant_chat_and_run_tasks_are_exempt(name: str) -> None:
    """Each reads threads, messages or runs of every organization (or of a
    queued id) with no request; unscoped, it would see none once enforced."""
    assert name in CELERY_TENANT_RLS_EXEMPT_TASKS


async def test_agent_run_fail_write_runs_exempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.services.agent import agent_run_service, job_store
    from src.tasks import agent_run_tasks

    seen: list[dict[str, str]] = []

    async def get_job(job_id: str) -> None:
        seen.append(tenant_settings())

    async def set_job(job_id: str, payload: dict) -> None:
        seen.append(tenant_settings())

    async def record_job_status(job_id: str, payload: dict) -> None:
        seen.append(tenant_settings())

    monkeypatch.setattr(job_store, "get_job", get_job)
    monkeypatch.setattr(job_store, "set_job", set_job)
    monkeypatch.setattr(agent_run_service, "record_job_status", record_job_status)

    await agent_run_tasks._fail_job_record("job-1", "failed", user_id="u")

    assert seen == [{"org_id": "", "exempt": "on"}] * 3
    assert current_db_tenant_scope() is None  # left on the way out


async def test_agent_run_claim_runs_exempt_and_the_scope_ends_with_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.services.agent import agent_run_service
    from src.tasks import agent_run_tasks

    seen: list[dict[str, str]] = []

    async def claim(job_id: str, **_kwargs: object) -> str:
        seen.append(tenant_settings())
        return "duplicate"

    monkeypatch.setattr(agent_run_service, "claim_execution_safe", claim)

    result = await agent_run_tasks._execute_agent_job(
        "job-1", {}, "user-1", lease_owner="test"
    )

    assert result["outcome"] == "duplicate-noop"
    assert seen == [{"org_id": "", "exempt": "on"}]
    assert current_db_tenant_scope() is None


async def test_websocket_channel_check_acts_for_the_connection_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid
    from contextlib import asynccontextmanager
    from typing import AsyncIterator

    from src.services.threads import workspace_access
    from src.services.websocket import websocket_manager

    org = str(uuid.uuid4())
    seen: list[dict[str, str]] = []

    @asynccontextmanager
    async def session() -> AsyncIterator[object]:
        seen.append(tenant_settings())
        yield object()

    async def get_thread_lean(db: object, thread_id: object, user_id: object) -> None:
        return None

    monkeypatch.setattr(websocket_manager, "get_async_session", session)
    monkeypatch.setattr(workspace_access, "get_thread_lean", get_thread_lean)

    allowed = await websocket_manager._may_subscribe_to_resource_channel(
        str(uuid.uuid4()), f"thread:{uuid.uuid4()}", org
    )

    assert allowed is False
    assert seen == [{"org_id": org, "exempt": ""}]
    assert current_db_tenant_scope() is None


async def test_harness_socket_organization_lookup_is_skipped_while_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.api import harness
    from src.core import tenant_rls

    def no_session() -> None:
        raise AssertionError("no database read while the tenant context is off")

    monkeypatch.setattr(tenant_rls, "is_installed", lambda: False)
    monkeypatch.setattr(harness, "AsyncSessionLocal", no_session)

    assert await harness._bridge_organization({"sub": "not-read"}) is None


async def test_harness_socket_acts_for_the_bridge_user_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On: the socket's sessions run for the user's organization; an error
    after authentication still resets the scope."""
    import uuid
    from typing import Any

    from src.api import harness
    from src.core import tenant_rls
    from src.services.integrations.context import IntegrationAccessDenied

    org, user = uuid.uuid4(), uuid.uuid4()
    lookups: list[dict[str, str]] = []
    grants: list[dict[str, str]] = []

    class Session:
        async def __aenter__(self) -> "Session":
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def scalar(self, _statement: object) -> uuid.UUID:
            lookups.append(tenant_settings())
            return org

    async def authenticate(_websocket: object) -> dict[str, str]:
        return {"sub": str(user)}

    async def grant_context(_db: object, _token: str, _identity: object) -> None:
        grants.append(tenant_settings())
        raise IntegrationAccessDenied()

    closed: list[Any] = []

    class Socket:
        url = SimpleNamespace(scheme="wss")
        client = SimpleNamespace(host="203.0.113.7")
        headers: dict[str, str] = {}

        async def close(self, code: int, reason: str) -> None:
            closed.append(code)

    monkeypatch.setattr(tenant_rls, "is_installed", lambda: True)
    monkeypatch.setattr(harness, "AsyncSessionLocal", Session)
    monkeypatch.setattr(
        harness.WebSocketAuthenticator, "authenticate", staticmethod(authenticate)
    )
    monkeypatch.setattr(harness, "_grant_context", grant_context)

    await harness.connect(Socket())  # type: ignore[arg-type]

    # The organization lookup itself runs unscoped (users has no policy).
    assert lookups == [{"org_id": "", "exempt": ""}]
    assert grants == [{"org_id": str(org), "exempt": ""}]
    assert closed == [4403]
    assert current_db_tenant_scope() is None
