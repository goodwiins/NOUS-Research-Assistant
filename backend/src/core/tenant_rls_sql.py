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
  ``organization_id = NULL``, which is never true (fail closed).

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

# Tables that carry a tenant policy, and the column that holds the row's
# organization. Considered and deliberately left without one (see the
# runbook): ``threads`` and ``chat_messages`` are membership-scoped and
# readable across organizations by design (workspace members from other
# organizations, public workspaces); ``agent_runs`` is read thread-wide by
# the single-writer and branch guards and in cross-tenant beat batches.
TENANT_POLICY_TABLES: Mapping[str, str] = {"documents": "organization_id"}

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


def policy_predicate(table: str, org_column: str, schema: str = "public") -> str:
    """Row predicate: not enforced, or exempt, or the row's org is the session's."""
    schema, table, org_column = _ident(schema), _ident(table), _ident(org_column)
    return (
        f"(NOT {schema}.{SWITCH_FUNCTION}('{table}')"
        f" OR (SELECT {schema}.{EXEMPT_FUNCTION}())"
        f" OR {org_column} = (SELECT {schema}.{ORG_FUNCTION}()))"
    )


def policy_sql(table: str, schema: str = "public") -> list[str]:
    """Idempotent restrictive tenant policy on ``table``."""
    if table not in TENANT_POLICY_TABLES:
        raise ValueError(f"no tenant policy for {table!r}")
    schema, table = _ident(schema), _ident(table)
    predicate = policy_predicate(table, TENANT_POLICY_TABLES[table], schema)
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
