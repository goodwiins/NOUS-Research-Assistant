"""Celery tasks' tenant row-level security scope (GOO-455).

Pins: every exemption names a task Celery really registers (a typo would
silently leave a task unscoped and, once enforced, blind); the prerun signal
enters the exemption and postrun always leaves it, so a worker thread never
carries it into the next task; unlisted tasks run with no scope; and the
agent run task is not exempt, it scopes itself to the run owner.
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
    task = SimpleNamespace(name="src.tasks.retention_tasks.purge_soft_deleted_threads")
    tenant_db_scope._on_task_prerun(task_id="t-2", task=task)
    assert current_db_tenant_scope() is None
    tenant_db_scope._on_task_postrun(task_id="t-2")


def test_signals_are_connected_by_the_celery_app() -> None:
    from celery.signals import task_postrun, task_prerun

    import src.tasks.celery_app  # noqa: F401

    # Receivers are keyed by (dispatch_uid, sender id).
    assert any(key[0] == "tenant_rls_prerun" for key, _r in task_prerun.receivers)
    assert any(key[0] == "tenant_rls_postrun" for key, _r in task_postrun.receivers)
