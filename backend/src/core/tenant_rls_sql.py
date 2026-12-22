"""SQL for organization row-level security on tenant tables (GOO-455).

Tenant isolation used to be a per-query convention only: one query without
its ``organization_id`` filter reached every tenant. This module builds the
SQL that lets PostgreSQL enforce the organization boundary itself for the
non-owner application role (GOO-454, ``src/core/app_db_role.py``).

How it fits together:

* The backend sets two transaction-local settings at the start of every
  transaction (``src/core/tenant_rls.py``): ``app.org_id`` (the caller's
  organization, or empty) and ``app.tenant_exempt`` (``on`` only inside an
  explicit, named exemption). Both reset at COMMIT and ROLLBACK, so a pooled
  connection never carries them to its next user.
* Each table in :data:`TENANT_POLICY_TABLES` gets one ``RESTRICTIVE`` policy
  :data:`POLICY_NAME`, ``TO PUBLIC``, with separate ``USING`` and
  ``WITH CHECK`` clauses. A restrictive policy only ever removes rows: it is
  ANDed with the permissive policies, so it can never widen access for any
  role, and the GOO-454 ``<role>_full_access`` permissive policy stays the
  base it narrows. Recreating that permissive policy (an older sync, a manual
  re-run) cannot switch enforcement off. Superusers and table owners bypass
  row-level security, so the policy binds only the application role (and the
  Supabase API roles, which have no permissive policy anyway).
* Enforcement is off until an operator turns it on, per table. The switch is
  the body of the owner-owned function :data:`SWITCH_FUNCTION`. While a table
  is not listed in it, the policy expression is ``NOT false OR ...``, which the
  planner folds to ``true`` and drops: query plans and results are what they
  were before. Turning it on lists the table; turning it off lists none.
  Redefining the function invalidates cached plans that inlined it.
* With enforcement on, a transaction with no organization and no exemption
  sees no row and can write no row of the table: ``app.org_id`` empty gives
  ``organization_id = NULL``, which is never true (fail closed). That holds
  for a public workspace's threads too: public admits any organization, not
  none.

What it does not protect against: the application role can itself call
``set_config``. A SQL injection that controls a whole statement can set
``app.tenant_exempt`` or another organization. The target is the
missing-filter bug class, not a compromised application role.

The module uses the standard library only and never connects to a database.
``python3 backend/src/core/tenant_rls_sql.py --help`` prints the operator
commands (see ``docs/runbooks/tenant-row-level-security.md``).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Mapping, Optional, Sequence

ORG_SETTING = "app.org_id"
EXEMPT_SETTING = "app.tenant_exempt"
EXEMPT_VALUE = "on"

POLICY_NAME = "tenant_org_isolation"
SWITCH_FUNCTION = "app_tenant_rls_enforced"
ORG_FUNCTION = "app_tenant_org_id"
EXEMPT_FUNCTION = "app_tenant_exempt"

# Tables that carry a tenant policy, and how a row's organization is found.
#
# * ``documents``: its own ``organization_id`` column (``tr01_tenant_org_rls``).
# * ``threads``, ``chat_messages``: they have no organization column, and
#   their access is membership-scoped, across organizations by design
#   (``services/threads/workspace_access.py``: owner, active member or public
#   workspace). Their policy admits a row when its workspace, reached through
#   ``conversations`` (and ``threads`` for a message), is *tied* to the
#   transaction's organization: the workspace is public, or records that
#   organization, or its owner or one of its active members belongs to it
#   (:func:`_workspace_admits`). That is the organization-level image of the
#   app's rule, so every legitimate reader is admitted: an owner or member
#   acts for their own ``users.organization_id``, which is what the tenancy
#   middleware puts in ``app.org_id``. It is coarser than the app's rule (a
#   same-organization non-member passes); the backstop narrows a missing
#   filter from every organization's threads to the ones tied to the
#   caller's organization.
# * ``agent_runs``: its own ``organization_id``, or the tie of its thread.
#   The thread arm keeps thread-wide reads (the single-writer guard in
#   ``agent_submission_service._ensure_thread_idle``, the branch guards in
#   ``message_branches``, a public or cross-organization member's view of
#   the run history) seeing every run of a thread the caller can reach, so
#   ``uq_agent_runs_active_thread`` still surfaces as the 409, not as an
#   integrity error behind a run the guard could not see.
#
# The values document the anchor; :func:`tenant_clause` builds the SQL
# (``tr02_tenant_rls_chat_runs`` froze it for the three later tables).
TENANT_POLICY_TABLES: Mapping[str, str] = {
    "agent_runs": "organization_id, or thread_id -> threads",
    "chat_messages": "thread_id -> threads -> conversations -> workspaces",
    "documents": "organization_id",
    "threads": "conversation_id -> conversations -> workspaces",
}

_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _ident(name: str) -> str:
    """Return ``name`` when it is a plain lower-case identifier."""
    if not isinstance(name, str) or not _IDENT_RE.fullmatch(name):
        raise ValueError(f"not a plain SQL identifier: {name!r}")
    return name


def _tables(tables: Sequence[str]) -> list[str]:
    unknown = [t for t in tables if t not in TENANT_POLICY_TABLES]
    if unknown:
        raise ValueError(
            f"no tenant policy for {unknown}; known: {sorted(TENANT_POLICY_TABLES)}"
        )
    return sorted(set(tables))


def helper_functions_sql(schema: str = "public") -> list[str]:
    """The two setting readers the policies call.

    Plain SQL functions without ``SET`` options or ``SECURITY DEFINER``, so
    the planner inlines them. Wrapped in a scalar subquery by the policy,
    each is evaluated once per statement, not once per row.
    """
    schema = _ident(schema)
    return [
        f"""CREATE OR REPLACE FUNCTION {schema}.{ORG_FUNCTION}() RETURNS uuid
LANGUAGE sql STABLE PARALLEL SAFE
AS $fn$ SELECT NULLIF(pg_catalog.current_setting('{ORG_SETTING}', true), '')::uuid $fn$""",
        f"""CREATE OR REPLACE FUNCTION {schema}.{EXEMPT_FUNCTION}() RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE
AS $fn$ SELECT COALESCE(pg_catalog.current_setting('{EXEMPT_SETTING}', true), '') = '{EXEMPT_VALUE}' $fn$""",
        f"GRANT EXECUTE ON FUNCTION {schema}.{ORG_FUNCTION}() TO PUBLIC",
        f"GRANT EXECUTE ON FUNCTION {schema}.{EXEMPT_FUNCTION}() TO PUBLIC",
    ]


def _switch_body(enforced: Sequence[str]) -> str:
    items = ", ".join(f"'{t}'" for t in _tables(enforced))
    return f"SELECT tbl = ANY (ARRAY[{items}]::text[])"


def switch_function_sql(enforced: Sequence[str], schema: str = "public") -> str:
    """Define the switch so that exactly ``enforced`` tables are enforced."""
    schema = _ident(schema)
    return f"""CREATE OR REPLACE FUNCTION {schema}.{SWITCH_FUNCTION}(tbl text) RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE
AS $fn$ {_switch_body(enforced)} $fn$"""


def initial_switch_sql(schema: str = "public") -> list[str]:
    """Create the switch with nothing enforced, never replacing an existing one.

    Re-running the migration must not turn enforcement off behind the
    operator's back, so an existing switch is left as it is.
    """
    schema = _ident(schema)
    create = switch_function_sql((), schema).replace("$fn$", "$sw$")
    return [
        f"""DO $tenant_switch$
BEGIN
    IF to_regprocedure('{schema}.{SWITCH_FUNCTION}(text)') IS NOT NULL THEN
        RAISE NOTICE 'tenant_rls: switch {schema}.{SWITCH_FUNCTION} exists; left unchanged';
        RETURN;
    END IF;
    EXECUTE $create${create}$create$;
END
$tenant_switch$""",
        f"GRANT EXECUTE ON FUNCTION {schema}.{SWITCH_FUNCTION}(text) TO PUBLIC",
    ]


def _session_org(schema: str) -> str:
    return f"(SELECT {schema}.{ORG_FUNCTION}())"


def _workspace_admits(schema: str, workspace: str, public: bool = True) -> str:
    """The workspace aliased ``workspace`` is tied to the session's organization.

    Public (when ``public``), or recording that organization
    (``workspaces.organization_id``, nullable on legacy personal workspaces),
    or owned by a user of it, or with an active (not soft-deleted) member who
    is a user of it. A public workspace admits every organization, as the app
    shows it to every authenticated user, but not a session with no
    organization: with none, every arm is false or NULL (fail closed).
    """
    org = _session_org(schema)
    public_arm = f"({org} IS NOT NULL AND {workspace}.is_public) OR " if public else ""
    return (
        f"({public_arm}{workspace}.organization_id = {org}"
        f" OR EXISTS (SELECT 1 FROM {schema}.users tenant_owner"
        f" WHERE tenant_owner.id = {workspace}.owner_id"
        f" AND tenant_owner.organization_id = {org})"
        f" OR EXISTS (SELECT 1 FROM {schema}.workspace_members tenant_member"
        f" JOIN {schema}.users tenant_member_user"
        f" ON tenant_member_user.id = tenant_member.user_id"
        f" WHERE tenant_member.workspace_id = {workspace}.id"
        f" AND NOT tenant_member.is_deleted"
        f" AND tenant_member_user.organization_id = {org}))"
    )


def _thread_admits(schema: str, thread_id: str, public: bool = True) -> str:
    """The thread whose id is the expression ``thread_id`` is tied (as above).

    Reads ``threads`` itself, so where that table is enforced too its own
    policy applies to this lookup as well; it admits the same threads (and,
    without ``public``, only those tied by organization, owner or member).
    """
    return (
        f"EXISTS (SELECT 1 FROM {schema}.threads tenant_thread"
        f" JOIN {schema}.conversations tenant_conversation"
        f" ON tenant_conversation.id = tenant_thread.conversation_id"
        f" JOIN {schema}.workspaces tenant_workspace"
        f" ON tenant_workspace.id = tenant_conversation.workspace_id"
        f" WHERE tenant_thread.id = {thread_id}"
        f" AND {_workspace_admits(schema, 'tenant_workspace', public)})"
    )


def tenant_clause(table: str, schema: str = "public") -> str:
    """The row-is-the-session-organization's part of ``table``'s predicate.

    Columns of the policy's own table are qualified with its name, so no
    subquery alias can capture them.
    """
    schema, table = _ident(schema), _ident(table)
    org = _session_org(schema)
    if table == "documents":
        # Unqualified, as frozen in tr01_tenant_org_rls.
        return f"organization_id = {org}"
    if table == "threads":
        return (
            f"EXISTS (SELECT 1 FROM {schema}.conversations tenant_conversation"
            f" JOIN {schema}.workspaces tenant_workspace"
            f" ON tenant_workspace.id = tenant_conversation.workspace_id"
            f" WHERE tenant_conversation.id = threads.conversation_id"
            f" AND {_workspace_admits(schema, 'tenant_workspace')})"
        )
    if table == "chat_messages":
        return _thread_admits(schema, "chat_messages.thread_id")
    if table == "agent_runs":
        # No public arm: a run's request, tool executions and result are its
        # starter's working state, not the transcript a public workspace
        # shows. Every run reader filters by user and organization, and the
        # thread-wide guards run for editors, which the member arm admits.
        return (
            f"(agent_runs.organization_id = {org}"
            f" OR {_thread_admits(schema, 'agent_runs.thread_id', public=False)})"
        )
    raise ValueError(f"no tenant policy for {table!r}")


def policy_predicate(table: str, schema: str = "public") -> str:
    """Row predicate: not enforced, or exempt, or the row is the session org's.

    The switch test comes first: while ``table`` is not enforced it is the
    constant ``true`` and the planner drops the whole predicate, subqueries
    included.
    """
    schema, table = _ident(schema), _ident(table)
    return (
        f"(NOT {schema}.{SWITCH_FUNCTION}('{table}')"
        f" OR (SELECT {schema}.{EXEMPT_FUNCTION}())"
        f" OR {tenant_clause(table, schema)})"
    )


def policy_sql(table: str, schema: str = "public") -> list[str]:
    """Idempotent restrictive tenant policy on ``table``."""
    if table not in TENANT_POLICY_TABLES:
        raise ValueError(f"no tenant policy for {table!r}")
    schema, table = _ident(schema), _ident(table)
    predicate = policy_predicate(table, schema)
    return [
        f"DROP POLICY IF EXISTS {POLICY_NAME} ON {schema}.{table}",
        f"CREATE POLICY {POLICY_NAME} ON {schema}.{table} "
        f"AS RESTRICTIVE FOR ALL TO PUBLIC "
        f"USING {predicate} "
        f"WITH CHECK {predicate}",
    ]


def install_sql(schema: str = "public") -> list[str]:
    """Everything the migration creates: dormant until a table is switched on.

    It does not enable row-level security on any table, so on a table where
    RLS is off the policy is not even consulted.
    """
    statements = helper_functions_sql(schema) + initial_switch_sql(schema)
    for table in sorted(TENANT_POLICY_TABLES):
        statements += policy_sql(table, schema)
    return statements


def enforce_sql(role: str, tables: Sequence[str]) -> str:
    """Operator SQL that turns enforcement on for exactly ``tables``.

    One transaction, run as the owner: enable row-level security on each
    table (a no-op where it is on), re-run the GOO-454 privilege sync so the
    application role has its permissive base policy there, then set the
    switch. Tables not listed are switched off.
    """
    tables = _tables(tables)
    if not tables:
        raise ValueError("name at least one table; use 'off' to enforce none")
    parts = ["BEGIN"]
    parts += [f"ALTER TABLE public.{t} ENABLE ROW LEVEL SECURITY" for t in tables]
    parts.append(_sync_privileges_sql(role))
    parts.append(_require_policies_sql(tables))
    parts.append(switch_function_sql(tables))
    parts.append("COMMIT")
    return ";\n\n".join(parts) + ";\n"


def _sync_privileges_sql(role: str) -> str:
    """GOO-454's grant sync, imported so this file also runs standalone."""
    try:
        from src.core import app_db_role
    except ImportError:  # run as a script: only this directory is on the path
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import app_db_role  # type: ignore[import-not-found,no-redef]
    return str(app_db_role.sync_privileges_sql(role))


def disable_sql() -> str:
    """Operator SQL that switches enforcement off on every table."""
    return switch_function_sql(()) + ";\n"


def _require_policies_sql(tables: Sequence[str]) -> str:
    checks = "\n".join(f"""    IF NOT EXISTS (
        SELECT 1 FROM pg_policy p
        WHERE p.polrelid = 'public.{t}'::regclass AND p.polname = '{POLICY_NAME}'
          AND NOT p.polpermissive
    ) THEN
        RAISE EXCEPTION 'tenant_rls: public.{t} has no restrictive {POLICY_NAME} policy; run alembic upgrade first';
    END IF;""" for t in tables)
    return f"""DO $tenant_check$
BEGIN
{checks}
END
$tenant_check$"""


STATUS_SQL = f"""SELECT c.relname AS table_name,
       c.relrowsecurity AS rls_enabled,
       public.{SWITCH_FUNCTION}(c.relname) AS enforced,
       EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid
               AND p.polname = '{POLICY_NAME}' AND NOT p.polpermissive) AS has_policy
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relname IN ({", ".join(f"'{t}'" for t in sorted(TENANT_POLICY_TABLES))})
ORDER BY c.relname;
"""


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Print the SQL that switches organization row-level security on "
            "or off. Pipe it into psql connected as the schema owner. "
            "Connects to nothing itself."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)
    on = sub.add_parser("on", help="enforce the named tables (others off)")
    on.add_argument("role", help="application role name, e.g. nous_app")
    on.add_argument("tables", nargs="+", choices=sorted(TENANT_POLICY_TABLES))
    sub.add_parser("off", help="enforce no table")
    sub.add_parser("status", help="query showing what is enforced")
    args = parser.parse_args(argv)
    try:
        if args.command == "on":
            sql = enforce_sql(args.role, args.tables)
        elif args.command == "off":
            sql = disable_sql()
        else:
            sql = STATUS_SQL
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(sql)
    return 0


if __name__ == "__main__":
    sys.exit(main())
