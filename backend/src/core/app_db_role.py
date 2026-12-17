"""SQL for the non-owner application database role (GOO-454).

The API, the Celery workers and the migrations used to share one PostgreSQL
login, the one that owns every table. This module builds the SQL that lets the
API and workers run as a separate role that owns nothing, cannot create
objects, and is subject to row-level security, while the owner keeps running
migrations.

Two pieces:

* :func:`create_role_sql` creates the role ``NOLOGIN`` with every dangerous
  attribute off, idempotently. It never sets a password: the operator does
  that in ``psql`` (``\\password``) and then turns on ``LOGIN``, so no secret
  is ever in the repository, a command line or a log.
* :func:`sync_privileges_sql` grants what the application needs and nothing
  more, and is safe to run again and again. It is a no-op (one ``NOTICE``)
  when the role does not exist, and it refuses (``RAISE EXCEPTION``) when the
  role is unsafe: superuser, ``BYPASSRLS``, ``CREATEROLE``, ``CREATEDB``,
  ``REPLICATION``, a member of the owner, of any role with one of those
  attributes or of a predefined bypass role, an owner of anything in
  ``public``, or able to ``CREATE`` in ``public``.

What ``sync_privileges_sql`` grants, all in schema ``public``:

* ``CONNECT`` on the current database and ``USAGE`` on the schema;
* ``SELECT, INSERT, UPDATE, DELETE`` on every table and view, and
  ``USAGE, SELECT`` on every sequence;
* the same through ``ALTER DEFAULT PRIVILEGES`` for objects the running role
  (the owner) creates later, so a new migration needs no manual grant;
* read-only access to the migration bookkeeping tables (``alembic_version``
  and LangGraph's ``*_migrations``) that exist when it runs. A table created
  later inherits the default privileges (DML), so the sync must run again
  after LangGraph's ``setup()`` creates its tables: ``python -m
  src.services.agent.langgraph_schema`` does that when ``APP_DB_ROLE`` is
  set;
* a permissive ``FOR ALL ... USING (true)`` policy, scoped ``TO`` the role
  only, on every table that has row-level security enabled. Those tables have
  RLS on with no policies (to keep Supabase's ``anon``/``authenticated``
  roles out); the owner bypasses that, a non-owner role does not, so without
  this policy the role would read no row of ``agent_runs`` and dozens of
  other tables. The policy keeps today's behavior for the role and nothing
  else. GOO-455's organization policies (``src/core/tenant_rls_sql.py``) are
  RESTRICTIVE and narrow this permissive base where an operator switches
  them on; they need it to stay, so the sync keeps creating it everywhere.

The role name is the only input. It is validated against a strict pattern
and embedded as a literal, never taken from a request.

Running ``python3 backend/src/core/app_db_role.py <role>`` prints the sync SQL
(add ``--create-role`` to print the role creation first). The module uses the
standard library only, so it runs without the backend environment. It never
connects to a database.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from typing import Mapping, Optional, Sequence

APP_DB_ROLE_ENV = "APP_DB_ROLE"

# Lower-case identifier that needs no quoting. 48 characters leave room for
# the "_full_access" policy suffix inside PostgreSQL's 63-byte name limit.
_ROLE_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,47}$")

POLICY_SUFFIX = "_full_access"

# Bookkeeping tables the application must read but never write.
READ_ONLY_TABLES = (
    "alembic_version",
    "checkpoint_migrations",
    "store_migrations",
    "vector_migrations",
)

# Predefined or managed roles whose membership would undo the restriction,
# although they carry no dangerous attribute themselves. Membership in any
# role that is SUPERUSER, BYPASSRLS, CREATEROLE, CREATEDB or REPLICATION is
# refused separately, whatever its name. Missing ones (rds_superuser outside
# RDS) are skipped.
FORBIDDEN_MEMBERSHIPS = (
    "rds_superuser",
    "pg_write_all_data",
    "pg_read_all_data",
    "pg_execute_server_program",
    "pg_read_server_files",
    "pg_write_server_files",
)

# Names that already mean something else: PostgreSQL's own, Supabase's
# platform and API roles, PgBouncer's and RDS's managed roles. Keep in step
# with ``knowledge-graph-analytics.appDatabaseEnabled`` in the Helm chart's
# templates/_helpers.tpl.
RESERVED_ROLE_NAMES = frozenset(
    {
        "public",
        "postgres",
        "anon",
        "authenticated",
        "service_role",
        "authenticator",
        "supabase_admin",
        "supabase_auth_admin",
        "dashboard_user",
        "pgbouncer",
        "rdsadmin",
        "rds_superuser",
    }
)


def validate_role_name(name: str) -> str:
    """Return ``name`` when it is a safe, plain role identifier.

    Raises ``ValueError`` otherwise. Reserved names (``postgres``, ``public``,
    the Supabase, PgBouncer and RDS roles, anything ``pg_*``) are refused:
    they already mean something else.
    """
    if not isinstance(name, str) or not _ROLE_NAME_RE.fullmatch(name):
        raise ValueError(
            "application database role must match "
            f"{_ROLE_NAME_RE.pattern} (got {name!r})"
        )
    if name in RESERVED_ROLE_NAMES or name.startswith("pg_"):
        raise ValueError(f"application database role {name!r} is reserved")
    return name


def policy_name(role: str) -> str:
    """Name of the permissive RLS policy created for ``role``."""
    return validate_role_name(role) + POLICY_SUFFIX


def _sql_text_array(values: Sequence[str]) -> str:
    # Only module constants reach this; they contain no quote characters.
    return "ARRAY[" + ", ".join(f"'{value}'" for value in values) + "]"


def create_role_sql(role: str) -> str:
    """Idempotent ``CREATE ROLE ... NOLOGIN`` with every privilege off.

    Leaves an existing role untouched. The operator then sets the password
    with ``\\password <role>`` and runs ``ALTER ROLE <role> LOGIN``.
    """
    role = validate_role_name(role)
    return f"""DO $app_role_create$
DECLARE
    app_role constant text := '{role}';
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role) THEN
        RAISE NOTICE 'app_db_role: role % already exists; left unchanged', app_role;
        RETURN;
    END IF;
    EXECUTE format(
        'CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
        'NOINHERIT NOREPLICATION NOBYPASSRLS',
        app_role
    );
    RAISE NOTICE 'app_db_role: created role % (NOLOGIN, no password)', app_role;
END
$app_role_create$"""


def sync_privileges_sql(role: str) -> str:
    """Idempotent grants, default privileges and RLS policies for ``role``.

    Run it as the role that owns the schema objects (the migration login).
    """
    role = validate_role_name(role)
    policy = policy_name(role)
    read_only = _sql_text_array(READ_ONLY_TABLES)
    forbidden = _sql_text_array(FORBIDDEN_MEMBERSHIPS)
    return f"""DO $app_role_sync$
DECLARE
    app_role constant text := '{role}';
    app_policy constant text := '{policy}';
    role_row record;
    rel record;
    member_of record;
    bookkeeping text;
BEGIN
    SELECT * INTO role_row FROM pg_roles WHERE rolname = app_role;
    IF NOT FOUND THEN
        RAISE NOTICE 'app_db_role: role % does not exist; no privileges applied', app_role;
        RETURN;
    END IF;
    IF app_role = current_user THEN
        RAISE EXCEPTION 'app_db_role: run this as the schema owner, not as %', app_role;
    END IF;
    IF role_row.rolsuper OR role_row.rolbypassrls OR role_row.rolcreaterole
       OR role_row.rolcreatedb OR role_row.rolreplication THEN
        RAISE EXCEPTION 'app_db_role: role % must not have SUPERUSER, BYPASSRLS, '
            'CREATEROLE, CREATEDB or REPLICATION', app_role;
    END IF;
    IF pg_has_role(app_role, current_user, 'MEMBER') THEN
        RAISE EXCEPTION 'app_db_role: role % is a member of the owner role %',
            app_role, current_user;
    END IF;
    -- Any role the app role is a member of (directly or through another
    -- role), and so could switch to, that has a dangerous attribute,
    -- whatever its name: Supabase's service_role or supabase_admin, a
    -- managed superuser, the owner.
    FOR member_of IN
        SELECT r.rolname
        FROM pg_roles r
        WHERE (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb
               OR r.rolreplication)
          AND r.oid <> role_row.oid
          AND pg_has_role(role_row.oid, r.oid, 'MEMBER')
        ORDER BY r.rolname
    LOOP
        RAISE EXCEPTION 'app_db_role: role % is a member of %, which has SUPERUSER, '
            'BYPASSRLS, CREATEROLE, CREATEDB or REPLICATION', app_role, member_of.rolname;
    END LOOP;
    -- Predefined roles that bypass the restriction without such an
    -- attribute. Only the ones that exist are checked (no rds_superuser
    -- outside RDS), and pg_has_role gets an OID that exists.
    FOR member_of IN
        SELECT r.oid, r.rolname
        FROM pg_roles r
        WHERE r.rolname = ANY ({forbidden})
        ORDER BY r.rolname
    LOOP
        IF pg_has_role(role_row.oid, member_of.oid, 'MEMBER') THEN
            RAISE EXCEPTION 'app_db_role: role % is a member of %', app_role, member_of.rolname;
        END IF;
    END LOOP;
    IF EXISTS (
        SELECT 1 FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relowner = role_row.oid
    ) THEN
        RAISE EXCEPTION 'app_db_role: role % owns objects in schema public', app_role;
    END IF;

    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), app_role);
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', app_role);
    EXECUTE format('REVOKE CREATE ON SCHEMA public FROM %I', app_role);
    IF has_schema_privilege(app_role, 'public', 'CREATE') THEN
        RAISE EXCEPTION 'app_db_role: role % can still CREATE in schema public '
            '(granted to PUBLIC on PostgreSQL 14 and older); run '
            'REVOKE CREATE ON SCHEMA public FROM PUBLIC first', app_role;
    END IF;

    EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I',
        app_role
    );
    EXECUTE format(
        'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', app_role
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES IN SCHEMA public '
        'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
        app_role
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES IN SCHEMA public '
        'GRANT USAGE, SELECT ON SEQUENCES TO %I',
        app_role
    );
    FOREACH bookkeeping IN ARRAY {read_only} LOOP
        IF to_regclass(format('public.%I', bookkeeping)) IS NOT NULL THEN
            EXECUTE format(
                'REVOKE INSERT, UPDATE, DELETE ON TABLE public.%I FROM %I',
                bookkeeping, app_role
            );
        END IF;
    END LOOP;

    FOR rel IN
        SELECT c.oid, c.relname, c.relowner
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relkind IN ('r', 'p')
          AND c.relrowsecurity
        ORDER BY c.relname
    LOOP
        IF EXISTS (
            SELECT 1 FROM pg_policy p
            WHERE p.polrelid = rel.oid AND p.polname = app_policy
        ) THEN
            CONTINUE;
        END IF;
        IF NOT pg_has_role(current_user, rel.relowner, 'USAGE') THEN
            RAISE EXCEPTION 'app_db_role: table public.% has row-level security and '
                'is owned by %, so % cannot give % a policy on it',
                rel.relname, pg_get_userbyid(rel.relowner), current_user, app_role;
        END IF;
        EXECUTE format(
            'CREATE POLICY %I ON public.%I AS PERMISSIVE FOR ALL TO %I '
            'USING (true) WITH CHECK (true)',
            app_policy, rel.relname, app_role
        );
    END LOOP;
END
$app_role_sync$"""


def role_from_env(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Validated ``APP_DB_ROLE`` from ``environ``, or ``None`` when unset/blank."""
    env = os.environ if environ is None else environ
    raw = (env.get(APP_DB_ROLE_ENV) or "").strip()
    if not raw:
        return None
    return validate_role_name(raw)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Print the SQL that sets up the non-owner application database "
            "role. Pipe it into psql connected as the schema owner. Connects "
            "to nothing itself."
        )
    )
    parser.add_argument("role", help="application role name, e.g. nous_app")
    parser.add_argument(
        "--create-role",
        action="store_true",
        help="print the idempotent NOLOGIN role creation before the grants",
    )
    args = parser.parse_args(argv)
    try:
        statements = []
        if args.create_role:
            statements.append(create_role_sql(args.role))
        statements.append(sync_privileges_sql(args.role))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(";\n\n".join(statements) + ";\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
