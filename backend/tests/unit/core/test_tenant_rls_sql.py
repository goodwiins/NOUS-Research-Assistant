"""Generated SQL for organization row-level security (GOO-455).

Reads the SQL only; nothing connects to a database. What it pins: the
policy is RESTRICTIVE (it can only remove rows) with separate USING and
WITH CHECK clauses; an unset organization compares to NULL (deny); the switch
starts with no table and the migration never replaces an existing switch;
the operator "on" SQL enables RLS, re-syncs the role's permissive base and
checks the policy before it flips the switch; the migration enables RLS on
nothing; every statement survives SQLAlchemy ``text()`` and offline
``alembic --sql``.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import text

from src.core import tenant_rls_sql as sql
from src.core.app_db_role import sync_privileges_sql

pytestmark = pytest.mark.unit

BACKEND_ROOT = Path(__file__).resolve().parents[3]
MIGRATION = BACKEND_ROOT / "alembic" / "versions" / "tr01_tenant_org_rls.py"


def _policy() -> str:
    statements = sql.policy_sql("documents")
    assert (
        statements[0]
        == "DROP POLICY IF EXISTS tenant_org_isolation ON public.documents"
    )
    return statements[1]


def test_policy_is_restrictive_for_all_with_separate_using_and_check() -> None:
    policy = _policy()
    assert policy.startswith(
        "CREATE POLICY tenant_org_isolation ON public.documents "
        "AS RESTRICTIVE FOR ALL TO PUBLIC USING "
    )
    using, check = policy.split(" USING ", 1)[1].split(" WITH CHECK ")
    predicate = sql.policy_predicate("documents", "organization_id")
    assert using == predicate and check == predicate
    assert "PERMISSIVE" not in policy


def test_predicate_is_switch_or_exemption_or_own_organization() -> None:
    assert sql.policy_predicate("documents", "organization_id") == (
        "(NOT public.app_tenant_rls_enforced('documents')"
        " OR (SELECT public.app_tenant_exempt())"
        " OR organization_id = (SELECT public.app_tenant_org_id()))"
    )


def test_unset_settings_read_as_null_org_and_no_exemption() -> None:
    org_fn, exempt_fn, *_grants = sql.helper_functions_sql()
    # An unset or emptied setting is NULL; organization_id = NULL is never
    # true, so a transaction without an organization sees no row.
    assert "NULLIF(pg_catalog.current_setting('app.org_id', true), '')::uuid" in org_fn
    assert (
        "COALESCE(pg_catalog.current_setting('app.tenant_exempt', true), '') = 'on'"
        in exempt_fn
    )
    for fn in (org_fn, exempt_fn):
        # Inlinable: no SECURITY DEFINER, no SET clause.
        assert "SECURITY DEFINER" not in fn and " SET " not in fn
        assert "LANGUAGE sql STABLE" in fn


def test_switch_lists_exactly_the_enforced_tables() -> None:
    assert "ARRAY[]::text[]" in sql.switch_function_sql(())
    assert "ARRAY['documents']::text[]" in sql.switch_function_sql(["documents"])
    with pytest.raises(ValueError):
        sql.switch_function_sql(["threads"])
    with pytest.raises(ValueError):
        sql.switch_function_sql(["documents; DROP TABLE users"])


def test_initial_switch_never_replaces_an_existing_one() -> None:
    create, grant = sql.initial_switch_sql()
    assert (
        "IF to_regprocedure('public.app_tenant_rls_enforced(text)') IS NOT NULL"
        in create
    )
    assert create.index("RETURN;") < create.index("EXECUTE $create$")
    assert "ARRAY[]::text[]" in create
    assert (
        grant
        == "GRANT EXECUTE ON FUNCTION public.app_tenant_rls_enforced(text) TO PUBLIC"
    )


def test_only_documents_has_a_tenant_policy() -> None:
    # threads / chat_messages are membership-scoped across organizations by
    # design and agent_runs is read thread-wide; see the runbook.
    assert dict(sql.TENANT_POLICY_TABLES) == {"documents": "organization_id"}
    for table in ("threads", "chat_messages", "agent_runs"):
        with pytest.raises(ValueError):
            sql.policy_sql(table)


def test_enforce_sql_order() -> None:
    out = sql.enforce_sql("nous_app", ["documents"])
    steps = [
        "BEGIN;",
        "ALTER TABLE public.documents ENABLE ROW LEVEL SECURITY;",
        sync_privileges_sql("nous_app"),
        "$tenant_check$",
        "ARRAY['documents']::text[]",
        "COMMIT;",
    ]
    positions = [out.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "NOT p.polpermissive" in out


def test_enforce_sql_validates_inputs() -> None:
    with pytest.raises(ValueError):
        sql.enforce_sql("nous_app", [])
    with pytest.raises(ValueError):
        sql.enforce_sql("postgres", ["documents"])
    with pytest.raises(ValueError):
        sql.enforce_sql("nous_app", ["agent_runs"])


def test_disable_sql_enforces_nothing_and_touches_nothing_else() -> None:
    out = sql.disable_sql()
    assert "ARRAY[]::text[]" in out
    assert "DROP" not in out and "ROW LEVEL SECURITY" not in out


_ALL_STATEMENTS = sql.install_sql() + [
    sql.enforce_sql("nous_app", ["documents"]),
    sql.disable_sql(),
    sql.STATUS_SQL,
]


@pytest.mark.parametrize(
    "statement",
    _ALL_STATEMENTS,
    ids=[f"statement-{i}" for i in range(len(_ALL_STATEMENTS))],
)
def test_statements_survive_sqlalchemy_text(statement: str) -> None:
    assert text(statement)._bindparams == {}


def test_install_sql_enables_rls_nowhere() -> None:
    assert not any("ROW LEVEL SECURITY" in s for s in sql.install_sql())


def test_cli_runs_standalone() -> None:
    script = BACKEND_ROOT / "src" / "core" / "tenant_rls_sql.py"
    for args, expect in (
        (["on", "nous_app", "documents"], "ENABLE ROW LEVEL SECURITY"),
        (["off"], "ARRAY[]::text[]"),
        (["status"], "relrowsecurity"),
    ):
        done = subprocess.run(
            [sys.executable, "-I", str(script), *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        assert expect in done.stdout
    bad = subprocess.run(
        [sys.executable, "-I", str(script), "on", "nous_app", "threads"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert bad.returncode != 0


def test_migration_identity() -> None:
    source = MIGRATION.read_text()
    assert re.search(r'^revision = "tr01_tenant_org_rls"$', source, re.M)
    assert re.search(r'^down_revision = "mx01_matrix_extraction_ledger"$', source, re.M)
    assert len("tr01_tenant_org_rls") <= 32


def _frozen_revision() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tr01_frozen_under_test", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_imports_no_application_code() -> None:
    source = MIGRATION.read_text()
    assert not re.search(r"^\s*(from|import)\s+src\b", source, re.M)


def test_frozen_revision_matches_the_builder() -> None:
    """Fails when ``tenant_rls_sql`` drifts from ``tr01_tenant_org_rls``.

    The revision's SQL is frozen text. If this fails after a builder change,
    add a new revision that applies the change; never edit tr01.
    """
    revision = _frozen_revision()
    built = sql.helper_functions_sql() + sql.initial_switch_sql()
    built += sql.policy_sql("documents")
    assert list(revision.UPGRADE_STATEMENTS) == built
    assert list(revision.DOWNGRADE_STATEMENTS) == [
        f"DROP POLICY IF EXISTS {sql.POLICY_NAME} ON public.documents",
        f"DROP FUNCTION IF EXISTS public.{sql.SWITCH_FUNCTION}(text)",
        f"DROP FUNCTION IF EXISTS public.{sql.EXEMPT_FUNCTION}()",
        f"DROP FUNCTION IF EXISTS public.{sql.ORG_FUNCTION}()",
    ]
    assert dict(sql.TENANT_POLICY_TABLES) == {"documents": "organization_id"}


def test_migration_offline_sql() -> None:
    """``alembic upgrade --sql`` for this revision, in a child process."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("SUPABASE_DB_URL", "APP_DB_ROLE")
    }
    env["DATABASE_URL"] = "postgresql://offline.invalid/nous"
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "upgrade",
            "mx01_matrix_extraction_ledger:tr01_tenant_org_rls",
            "--sql",
        ],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    out = done.stdout
    assert "AS RESTRICTIVE FOR ALL TO PUBLIC" in out
    assert "ENABLE ROW LEVEL SECURITY" not in out
    assert "app_role" not in out  # no role needed, none named
    assert out.index("app_tenant_rls_enforced(tbl text)") < out.index("CREATE POLICY")
    # The policy swap waits at most lock_timeout for documents, then gives up.
    assert out.index("SET LOCAL lock_timeout = '30s'") < out.index("DROP POLICY")
    assert out.index("CREATE POLICY") < out.index("RESET lock_timeout")
