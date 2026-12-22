"""organization row-level security policies on threads, chat_messages and agent_runs, switched off

GOO-455, second half. ``tr01_tenant_org_rls`` put the restrictive policy
``tenant_org_isolation`` on ``documents`` and created the helpers and the
switch ``app_tenant_rls_enforced(text)``. This revision adds the same policy,
RESTRICTIVE ``TO PUBLIC`` with separate USING and WITH CHECK clauses, on:

* ``threads``: the row's workspace, through ``conversations``, is tied to the
  session's organization;
* ``chat_messages``: the row's thread is tied, through ``threads``,
  ``conversations`` and ``workspaces``;
* ``agent_runs``: the row's ``organization_id`` is the session's, or its
  thread is tied by organization, owner or member. Unlike the transcript, a
  public workspace does not expose its runs to every organization.

A workspace is tied to an organization when it is public (and the session has
an organization), records that organization, or its owner or an active member
is a user of it. Threads and messages are membership-scoped across
organizations by design, so a plain ``organization_id`` predicate would hide
rows from legitimate cross-organization members and public-workspace readers;
the tie admits every one of them. See ``src/core/tenant_rls_sql.py``
(``TENANT_POLICY_TABLES``) and ``docs/runbooks/tenant-row-level-security.md``.

Like tr01 it enables row-level security on no table, grants nothing and never
touches the switch. While the switch does not list a table its predicate
folds to ``true``, and on a table without RLS the policy is not consulted at
all. So this revision changes no query result and no plan until an operator
runs ``python3 backend/src/core/tenant_rls_sql.py on <role> <tables>``.

The policies reference ``conversations``, ``workspaces``, ``workspace_members``
and ``users`` (and ``threads`` from the other two). PostgreSQL records those
dependencies: a later revision that drops or retypes a referenced column
(for example ``workspace_members.is_deleted`` or ``users.organization_id``)
must drop and recreate these policies around it.

The SQL is frozen text built from the fragments below, imported from nowhere.
``tests/unit/core/test_tenant_rls_sql.py`` fails when the builder in
``src/core/tenant_rls_sql.py`` drifts from it: change a policy in a new
revision instead.

Revision ID: tr02_tenant_rls_chat_runs
Revises: tr01_tenant_org_rls
Create Date: 2026-12-20
"""

from alembic import op  # type: ignore[attr-defined]

revision = "tr02_tenant_rls_chat_runs"
down_revision = "tr01_tenant_org_rls"
branch_labels = None
depends_on = None

_ORG = "(SELECT public.app_tenant_org_id())"

# tenant_workspace is tied to the session's organization, by organization,
# owner or active member. agent_runs stops there; threads and chat_messages
# also admit any organization's session to a public workspace.
_WORKSPACE_TIED = (
    f"tenant_workspace.organization_id = {_ORG}"
    " OR EXISTS (SELECT 1 FROM public.users tenant_owner"
    " WHERE tenant_owner.id = tenant_workspace.owner_id"
    f" AND tenant_owner.organization_id = {_ORG})"
    " OR EXISTS (SELECT 1 FROM public.workspace_members tenant_member"
    " JOIN public.users tenant_member_user"
    " ON tenant_member_user.id = tenant_member.user_id"
    " WHERE tenant_member.workspace_id = tenant_workspace.id"
    " AND NOT tenant_member.is_deleted"
    f" AND tenant_member_user.organization_id = {_ORG})"
)
_WORKSPACE_ADMITS = (
    f"(({_ORG} IS NOT NULL AND tenant_workspace.is_public) OR {_WORKSPACE_TIED})"
)


def _thread_admits(thread_id: str, workspace_admits: str = _WORKSPACE_ADMITS) -> str:
    return (
        "EXISTS (SELECT 1 FROM public.threads tenant_thread"
        " JOIN public.conversations tenant_conversation"
        " ON tenant_conversation.id = tenant_thread.conversation_id"
        " JOIN public.workspaces tenant_workspace"
        " ON tenant_workspace.id = tenant_conversation.workspace_id"
        f" WHERE tenant_thread.id = {thread_id}"
        f" AND {workspace_admits})"
    )


_CLAUSES = {
    "threads": (
        "EXISTS (SELECT 1 FROM public.conversations tenant_conversation"
        " JOIN public.workspaces tenant_workspace"
        " ON tenant_workspace.id = tenant_conversation.workspace_id"
        " WHERE tenant_conversation.id = threads.conversation_id"
        f" AND {_WORKSPACE_ADMITS})"
    ),
    "chat_messages": _thread_admits("chat_messages.thread_id"),
    "agent_runs": (
        f"(agent_runs.organization_id = {_ORG}"
        f" OR {_thread_admits('agent_runs.thread_id', f'({_WORKSPACE_TIED})')})"
    ),
}

TABLES = ("threads", "chat_messages", "agent_runs")


def _predicate(table: str) -> str:
    return (
        f"(NOT public.app_tenant_rls_enforced('{table}')"
        " OR (SELECT public.app_tenant_exempt())"
        f" OR {_CLAUSES[table]})"
    )


UPGRADE_STATEMENTS = tuple(
    statement
    for table in TABLES
    for statement in (
        f"DROP POLICY IF EXISTS tenant_org_isolation ON public.{table}",
        f"CREATE POLICY tenant_org_isolation ON public.{table}"
        " AS RESTRICTIVE FOR ALL TO PUBLIC"
        f" USING {_predicate(table)} WITH CHECK {_predicate(table)}",
    )
)

# Dropping a restrictive policy can only give the application role back rows
# it had before this revision. The table's RLS flag, the GOO-454 permissive
# policy and the switch are left as they are: switch these tables off first
# (``tenant_rls_sql.py off``) so the switch names no table without a policy.
DOWNGRADE_STATEMENTS = tuple(
    f"DROP POLICY IF EXISTS tenant_org_isolation ON public.{table}"
    for table in reversed(TABLES)
)


# DROP/CREATE POLICY takes ACCESS EXCLUSIVE on each table, and these are the
# chat hot path. The upgrade runs in one transaction, so the lock on threads
# is held while it waits for chat_messages, then for agent_runs: every read of
# threads queues behind it for up to three waits. lock_timeout bounds each
# wait, not their sum, so keep it short; on timeout (or a deadlock with a
# transaction that locked chat_messages first) the upgrade fails, rolls back
# whole and can be rerun. SET LOCAL ends with the transaction.
_LOCK_TIMEOUT = "5s"


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)
    op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    for statement in DOWNGRADE_STATEMENTS:
        op.execute(statement)
    op.execute("RESET lock_timeout")
