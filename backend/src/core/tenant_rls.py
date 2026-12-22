"""Per-transaction tenant context for PostgreSQL row-level security (GOO-455).

The organization policies built by ``src/core/tenant_rls_sql.py`` read two
transaction-local settings, ``app.org_id`` and ``app.tenant_exempt``. This
module sets them, on every transaction, from a ContextVar:

* :func:`db_tenant_scope` names the organization the code acts for. The
  HTTP tenancy middleware enters it for every authenticated request
  (``tenant_context_manager``); a few non-request entry points enter it
  themselves (the Celery agent run, the API-key search route, the
  Trigger.dev batch routes, the alphaXiv ``/live`` and harness bridge
  WebSockets, and the realtime WebSocket's channel-subscribe check).
* :func:`tenant_rls_exempt` marks a block that legitimately spans
  organizations (a Celery sweep over every tenant's documents). It needs a
  reason, and every use is greppable: ``tenant_rls_exempt(`` in ``src`` and
  ``CELERY_TENANT_RLS_EXEMPT_TASKS`` in ``src/tasks/tenant_db_scope.py``.
* Code with neither runs with an empty organization. Once a table is switched
  on in the database, such a transaction reads and writes none of its rows.

How the settings reach every transaction: one SQLAlchemy ``after_begin``
listener on :class:`sqlalchemy.orm.Session`, which every sync session and the
sync session inside every ``AsyncSession`` fire when they begin a transaction
on a connection, including the transaction a session starts again after a
commit. It runs ``set_config(..., true)``, so the values are local to that
transaction: PostgreSQL drops them at COMMIT or ROLLBACK and a pooled
connection never hands them to its next user. ``get_db``, ``get_db_sync``,
``tool_session``, ``AsyncSessionLocal()`` and ``SessionLocal()`` are all
covered without any change at the call sites. Plain ``engine.connect()``
users are not; none of them reads a tenant table (see the runbook).

The scope is read when the transaction begins, so enter it before the first
statement of a transaction. ContextVars follow ``asyncio`` tasks,
``asyncio.to_thread`` and Starlette's threadpool, but not
``ThreadPoolExecutor.submit`` or ``loop.run_in_executor``: wrap those
callables with :func:`run_in_current_context`.

Off by default. Unless ``DB_TENANT_CONTEXT_ENABLED`` is true when
``src.core.database`` is imported, no listener is installed and no statement
changes. See ``docs/runbooks/tenant-row-level-security.md`` for the rollout.
"""

from __future__ import annotations

import contextvars
import functools
import logging
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, TypeVar

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, SessionTransaction

from src.core.tenant_rls_sql import EXEMPT_SETTING, EXEMPT_VALUE, ORG_SETTING

logger = logging.getLogger(__name__)

ENABLED_ENV = "DB_TENANT_CONTEXT_ENABLED"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})

# Only PostgreSQL has set_config; the SQLite test databases are left alone.
_DIALECTS = frozenset({"postgresql"})

T = TypeVar("T")


@dataclass(frozen=True)
class DbTenantScope:
    """Who the current code acts for, as the database will be told."""

    organization_id: Optional[str] = None
    exempt_reason: Optional[str] = None


_scope: contextvars.ContextVar[Optional[DbTenantScope]] = contextvars.ContextVar(
    "db_tenant_scope", default=None
)

SET_TENANT_SQL = text(
    f"SELECT set_config('{ORG_SETTING}', :org_id, true), "
    f"set_config('{EXEMPT_SETTING}', :exempt, true)"
)


def current_db_tenant_scope() -> Optional[DbTenantScope]:
    return _scope.get()


def _canonical_org(organization_id: Any) -> Optional[str]:
    if organization_id is None or organization_id == "":
        return None
    return str(uuid.UUID(str(organization_id)))


def org_id_or_none(organization_id: Any) -> Optional[str]:
    """Canonical UUID text, or ``None`` (no organization) when not a UUID."""
    try:
        return _canonical_org(organization_id)
    except (ValueError, TypeError, AttributeError):
        return None


@contextmanager
def db_tenant_scope(organization_id: Any) -> Iterator[DbTenantScope]:
    """Act for ``organization_id`` in every transaction begun inside the block.

    ``None`` or ``""`` is an explicit "no organization": enforced tables then
    show no rows. A value that is not a UUID raises ``ValueError`` before any
    query runs. The scope replaces any outer one, exemption included.
    """
    scope = DbTenantScope(organization_id=_canonical_org(organization_id))
    token = _scope.set(scope)
    try:
        yield scope
    finally:
        _scope.reset(token)


@contextmanager
def tenant_rls_exempt(reason: str) -> Iterator[DbTenantScope]:
    """Let the block read and write every organization's rows.

    Only for code that legitimately spans organizations. ``reason`` is
    mandatory and logged at debug level; keep it specific.
    """
    token = enter_tenant_rls_exempt(reason)
    try:
        yield _scope.get()  # type: ignore[misc]
    finally:
        _scope.reset(token)


def enter_tenant_rls_exempt(
    reason: str,
) -> contextvars.Token[Optional[DbTenantScope]]:
    """Token-returning form of :func:`tenant_rls_exempt` for signal pairs."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("tenant_rls_exempt needs a reason")
    logger.debug("tenant RLS exemption entered: %s", reason)
    return _scope.set(DbTenantScope(exempt_reason=reason.strip()))


def reset_db_tenant_scope(token: contextvars.Token[Optional[DbTenantScope]]) -> None:
    """Undo an :func:`enter_tenant_rls_exempt`; never leaves an exemption on.

    A token created in another context cannot be reset here; the scope is
    then cleared rather than left in place for the next task on the thread.
    """
    try:
        _scope.reset(token)
    except ValueError:
        logger.warning("tenant scope token from another context; scope cleared")
        _scope.set(None)


def tenant_settings(scope: Optional[DbTenantScope] = None) -> Dict[str, str]:
    """Bind values for :data:`SET_TENANT_SQL`; empty strings mean "none"."""
    if scope is None:
        scope = _scope.get()
    if scope is None:
        return {"org_id": "", "exempt": ""}
    return {
        "org_id": scope.organization_id or "",
        "exempt": EXEMPT_VALUE if scope.exempt_reason else "",
    }


def _set_tenant_on_begin(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    if connection.dialect.name not in _DIALECTS:
        return
    connection.execute(SET_TENANT_SQL, tenant_settings())


def enabled_from_env(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return (env.get(ENABLED_ENV) or "").strip().lower() in _TRUE_VALUES


def is_installed() -> bool:
    return bool(event.contains(Session, "after_begin", _set_tenant_on_begin))


def install(enabled: Optional[bool] = None) -> bool:
    """Install the per-transaction listener when enabled; return whether it is."""
    if enabled is None:
        enabled = enabled_from_env()
    if not enabled:
        return is_installed()
    if not is_installed():
        event.listen(Session, "after_begin", _set_tenant_on_begin)
        logger.info(
            "Tenant DB context on: every transaction sets %s and %s",
            ORG_SETTING,
            EXEMPT_SETTING,
        )
    return True


def uninstall() -> None:
    """Remove the listener (tests only)."""
    if is_installed():
        event.remove(Session, "after_begin", _set_tenant_on_begin)


def run_in_current_context(
    fn: Callable[..., T], *args: Any, **kwargs: Any
) -> Callable[[], T]:
    """Bind ``fn`` to a copy of the caller's context for an executor thread.

    ``ThreadPoolExecutor.submit`` and ``loop.run_in_executor`` run the callable
    in the worker thread's own context, which has no tenant scope.

    The caller's context is copied only while the per-transaction listener is
    installed. Otherwise ``fn`` runs in the worker thread's own context, exactly
    as ``submit(fn, *args)`` did before, so the off state changes nothing.
    """
    if not is_installed():
        return functools.partial(fn, *args, **kwargs)
    return functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)


__all__ = [
    "DbTenantScope",
    "ENABLED_ENV",
    "SET_TENANT_SQL",
    "current_db_tenant_scope",
    "db_tenant_scope",
    "enabled_from_env",
    "enter_tenant_rls_exempt",
    "install",
    "is_installed",
    "org_id_or_none",
    "reset_db_tenant_scope",
    "run_in_current_context",
    "tenant_rls_exempt",
    "tenant_settings",
    "uninstall",
]
