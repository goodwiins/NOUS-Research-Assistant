"""SQL builder for the non-owner application database role (GOO-454).

These tests read the generated SQL; none connects to a database. What they
pin: the role name is the only input and is strictly validated, the grants
are exactly DML plus sequence use (never DDL, TRUNCATE, ownership or
BYPASSRLS), the role is refused when it is privileged, every RLS table gets a
policy scoped to the role only, and the SQL survives SQLAlchemy ``text()``
(the path ``alembic/env.py`` uses) without turning into bind parameters.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

import pytest
from sqlalchemy import text

from src.core import app_db_role
from src.core.app_db_role import (
    create_role_sql,
    main,
    policy_name,
    role_from_env,
    sync_privileges_sql,
    validate_role_name,
)

pytestmark = pytest.mark.unit

BACKEND_ROOT = Path(__file__).resolve().parents[3]
# Any one-revision range works: offline mode only needs something to apply.
_RANGE = "jp01_agent_poll_thread_binding:mx01_matrix_extraction_ledger"


@pytest.mark.parametrize(
    "name",
    ["nous_app", "app", "_x", "a" * 48, "nous_app_2"],
)
def test_valid_role_names_are_accepted(name: str) -> None:
    assert validate_role_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "Nous_App",  # would need quoting
        "nous-app",
        "nous app",
        "nous_app;drop table users",
        "nous_app'",
        'nous"app',
        "1app",
        "a" * 49,  # policy name would exceed 63 bytes
        "postgres",
        "public",
        "anon",
        "authenticated",
        "service_role",
        "pg_write_all_data",
        "authenticator",
        "supabase_admin",
        "supabase_auth_admin",
        "dashboard_user",
        "pgbouncer",
        "rdsadmin",
        "rds_superuser",
    ],
)
def test_unsafe_or_reserved_role_names_are_refused(name: str) -> None:
    with pytest.raises(ValueError):
        validate_role_name(name)
    with pytest.raises(ValueError):
        sync_privileges_sql(name)
    with pytest.raises(ValueError):
        create_role_sql(name)


def test_policy_name_fits_postgres_identifier_limit() -> None:
    assert policy_name("nous_app") == "nous_app_full_access"
    assert len(policy_name("a" * 48).encode()) <= 63


def test_create_role_is_nologin_with_every_privilege_off_and_no_password() -> None:
    sql = create_role_sql("nous_app")
    assert "app_role constant text := 'nous_app'" in sql
    for attribute in (
        "NOLOGIN",
        "NOSUPERUSER",
        "NOCREATEDB",
        "NOCREATEROLE",
        "NOINHERIT",
        "NOREPLICATION",
        "NOBYPASSRLS",
    ):
        assert attribute in sql
    assert not re.search(r"PASSWORD\s+'", sql, re.IGNORECASE)
    # Idempotent: an existing role is left as it is.
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role)" in sql


def test_sync_grants_only_dml_and_sequence_use() -> None:
    sql = sync_privileges_sql("nous_app")
    statements = " ".join(sql.split())
    assert "'GRANT CONNECT ON DATABASE %I TO %I', current_database(), app_role" in (
        statements
    )
    assert "'GRANT USAGE ON SCHEMA public TO %I'" in statements
    assert "'REVOKE CREATE ON SCHEMA public FROM %I'" in statements
    assert (
        "'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I'"
        in statements
    )
    assert "'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I'" in (
        statements
    )
    assert (
        "'ALTER DEFAULT PRIVILEGES IN SCHEMA public ' "
        "'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I'" in statements
    )
    assert (
        "'ALTER DEFAULT PRIVILEGES IN SCHEMA public ' "
        "'GRANT USAGE, SELECT ON SEQUENCES TO %I'" in statements
    )
    upper = statements.upper()
    for forbidden in (
        "TRUNCATE",
        "GRANT ALL",
        "GRANT CREATE",
        "WITH GRANT OPTION",
        "OWNER TO",
        "ALTER ROLE",
        "SET ROLE",
        "REFERENCES",
        " TRIGGER ON",
    ):
        assert forbidden not in upper, forbidden
    # BYPASSRLS only appears in the refusal check, never in a grant.
    assert "role_row.rolbypassrls" in statements


def test_sync_skips_cleanly_when_role_is_absent() -> None:
    sql = sync_privileges_sql("nous_app")
    absent = sql.index("IF NOT FOUND THEN")
    first_grant = sql.index("GRANT CONNECT")
    assert absent < first_grant
    assert "RAISE NOTICE 'app_db_role: role % does not exist" in sql
    assert "RETURN;" in sql[absent:first_grant]


def test_sync_refuses_a_privileged_role_before_granting() -> None:
    sql = sync_privileges_sql("nous_app")
    first_grant = sql.index("GRANT CONNECT")
    checks = sql[:first_grant]
    for attribute in (
        "rolsuper",
        "rolbypassrls",
        "rolcreaterole",
        "rolcreatedb",
        "rolreplication",
    ):
        assert f"role_row.{attribute}" in checks
    assert "pg_has_role(app_role, current_user, 'MEMBER')" in checks
    for role in app_db_role.FORBIDDEN_MEMBERSHIPS:
        assert f"'{role}'" in checks
    assert "c.relowner = role_row.oid" in checks
    assert checks.count("RAISE EXCEPTION") >= 6
    # CREATE through PUBLIC (PostgreSQL <= 14) is refused, not ignored.
    assert "has_schema_privilege(app_role, 'public', 'CREATE')" in sql


def test_sync_refuses_membership_in_any_privileged_role() -> None:
    # Not only the owner and the named roles: any role the app role is a
    # member of (so could switch to) that has a dangerous attribute, such as
    # Supabase's service_role (BYPASSRLS).
    sql = sync_privileges_sql("nous_app")
    checks = " ".join(sql[: sql.index("GRANT CONNECT")].split())
    assert (
        "WHERE (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb "
        "OR r.rolreplication) AND r.oid <> role_row.oid "
        "AND pg_has_role(role_row.oid, r.oid, 'MEMBER')" in checks
    )
    member_check = checks.index("pg_has_role(role_row.oid, r.oid, 'MEMBER')")
    assert "RAISE EXCEPTION" in checks[member_check:]


def test_named_role_check_only_tests_roles_that_exist() -> None:
    # pg_has_role on a missing name raises, and PostgreSQL does not promise
    # to evaluate "EXISTS (...) AND pg_has_role(...)" left to right: the loop
    # runs over pg_roles rows and passes their OIDs.
    sql = sync_privileges_sql("nous_app")
    statements = " ".join(sql.split())
    forbidden = ", ".join(f"'{r}'" for r in app_db_role.FORBIDDEN_MEMBERSHIPS)
    assert f"WHERE r.rolname = ANY (ARRAY[{forbidden}])" in statements
    assert "IF pg_has_role(role_row.oid, member_of.oid, 'MEMBER') THEN" in statements
    assert "pg_has_role(app_role, privileged" not in statements
    assert not re.search(r"EXISTS \([^)]*\) AND pg_has_role", statements)


def test_bookkeeping_tables_are_read_only() -> None:
    sql = sync_privileges_sql("nous_app")
    for table in (
        "alembic_version",
        "checkpoint_migrations",
        "store_migrations",
        "vector_migrations",
    ):
        assert f"'{table}'" in sql
    assert "'REVOKE INSERT, UPDATE, DELETE ON TABLE public.%I FROM %I'" in sql
    # The revoke runs after the blanket table grant.
    assert sql.index("REVOKE INSERT, UPDATE, DELETE") > sql.index(
        "ON ALL TABLES IN SCHEMA public"
    )


def test_every_rls_table_gets_a_policy_scoped_to_the_role_only() -> None:
    sql = sync_privileges_sql("nous_app")
    statements = " ".join(sql.split())
    assert "app_policy constant text := 'nous_app_full_access'" in sql
    assert "c.relrowsecurity" in sql
    assert "c.relkind IN ('r', 'p')" in sql
    assert (
        "'CREATE POLICY %I ON public.%I AS PERMISSIVE FOR ALL TO %I ' "
        "'USING (true) WITH CHECK (true)', app_policy, rel.relname, app_role"
        in statements
    )
    assert statements.count("CREATE POLICY") == 1
    assert not re.search(r"POLICY[^;]*TO PUBLIC", statements, re.IGNORECASE)
    # Idempotent: an existing policy of that name is left alone.
    assert "p.polname = app_policy" in sql
    # A table the runner does not own fails loudly instead of silently
    # leaving the role denied.
    assert "pg_has_role(current_user, rel.relowner, 'USAGE')" in sql


@pytest.mark.parametrize("builder", [create_role_sql, sync_privileges_sql])
def test_sql_survives_sqlalchemy_text_without_bind_params(
    builder: Callable[[str], str],
) -> None:
    clause = text(builder("nous_app"))
    assert clause._bindparams == {}


@pytest.mark.parametrize("builder", [create_role_sql, sync_privileges_sql])
def test_raise_placeholders_match_their_arguments(
    builder: Callable[[str], str],
) -> None:
    sql = builder("nous_app")
    for match in re.finditer(
        r"RAISE (?:NOTICE|EXCEPTION)\s+((?:'[^']*'\s*)+)((?:,[^;]*)?);", sql
    ):
        message = "".join(re.findall(r"'([^']*)'", match.group(1)))
        args = [a for a in match.group(2).split(",") if a.strip()]
        assert message.count("%") == len(args), match.group(0)


def test_role_from_env() -> None:
    assert role_from_env({}) is None
    assert role_from_env({"APP_DB_ROLE": "  "}) is None
    assert role_from_env({"APP_DB_ROLE": " nous_app "}) == "nous_app"
    with pytest.raises(ValueError):
        role_from_env({"APP_DB_ROLE": "nous_app; drop"})


def test_cli_prints_sql_and_rejects_bad_names(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["nous_app"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("DO $app_role_sync$")
    assert out.rstrip().endswith("$app_role_sync$;")

    assert main(["nous_app", "--create-role"]) == 0
    out = capsys.readouterr().out
    assert out.index("$app_role_create$") < out.index("$app_role_sync$")

    assert main(["Bad-Name"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error:" in captured.err


def _offline_upgrade(app_db_role: str | None) -> subprocess.CompletedProcess[str]:
    """``alembic upgrade <range> --sql`` in a child process; connects to nothing.

    A child process, never ``alembic.config`` in this one: other migration
    tests stub ``sys.modules["alembic"]`` (see test_workspace_grants_migration).
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("SUPABASE_DB_URL", "APP_DB_ROLE")
    }
    env["DATABASE_URL"] = "postgresql://offline.invalid/nous"
    if app_db_role is not None:
        env["APP_DB_ROLE"] = app_db_role
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", _RANGE, "--sql"],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def test_alembic_without_app_db_role_emits_no_role_sql() -> None:
    done = _offline_upgrade(None)
    assert done.returncode == 0, done.stderr
    assert "app_role" not in done.stdout


def test_alembic_with_app_db_role_resyncs_after_the_migration() -> None:
    done = _offline_upgrade("nous_app")
    assert done.returncode == 0, done.stderr
    out = done.stdout
    assert out.count("DO $app_role_sync$") == 1
    assert "app_role constant text := 'nous_app'" in out
    # After the revision's own DDL and its version bump, inside the
    # same transaction.
    assert out.index("UPDATE alembic_version") < out.index("$app_role_sync$")
    assert out.index("$app_role_sync$") < out.rindex("COMMIT")


def test_alembic_with_unsafe_app_db_role_fails_before_migrating() -> None:
    done = _offline_upgrade("nous_app; drop table users")
    assert done.returncode != 0
    assert "UPDATE alembic_version" not in done.stdout
    assert "application database role must match" in done.stderr


def test_alembic_current_ignores_app_db_role(tmp_path: Path) -> None:
    """A read-only command never builds the sync, so a bad role name cannot
    fail ``alembic current`` (deploy.sh reads the revision with it). An
    empty SQLite file stands in for the database: nothing is migrated."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("SUPABASE_DB_URL", "APP_DB_ROLE")
    }
    env["DATABASE_URL"] = f"sqlite:///{tmp_path / 'current.db'}"
    env["APP_DB_ROLE"] = "nous_app; drop table users"
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "current"],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "application database role" not in done.stderr
