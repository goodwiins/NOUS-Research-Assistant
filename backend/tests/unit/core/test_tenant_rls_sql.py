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
    predicate = sql.policy_predicate("documents")
    assert using == predicate and check == predicate
    assert "PERMISSIVE" not in policy


def test_predicate_is_switch_or_exemption_or_own_organization() -> None:
    assert sql.policy_predicate("documents") == (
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
        sql.switch_function_sql(["users"])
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


CHAT_TABLES = ("threads", "chat_messages", "agent_runs")


def test_policy_tables_are_documents_and_the_chat_tables() -> None:
    assert sorted(sql.TENANT_POLICY_TABLES) == sorted(("documents", *CHAT_TABLES))
    for table in ("users", "workspaces", "agent_run_events"):
        with pytest.raises(ValueError):
            sql.policy_sql(table)
        with pytest.raises(ValueError):
            sql.tenant_clause(table)


@pytest.mark.parametrize("table", CHAT_TABLES)
def test_chat_policy_is_restrictive_switch_first_and_ties_the_workspace(
    table: str,
) -> None:
    drop, create = sql.policy_sql(table)
    assert drop == f"DROP POLICY IF EXISTS tenant_org_isolation ON public.{table}"
    assert create.startswith(
        f"CREATE POLICY tenant_org_isolation ON public.{table} "
        "AS RESTRICTIVE FOR ALL TO PUBLIC USING "
    )
    using, check = create.split(" USING ", 1)[1].split(" WITH CHECK ")
    predicate = sql.policy_predicate(table)
    assert using == predicate and check == predicate
    # Switch first, so that off folds the predicate, subqueries and all.
    assert predicate.startswith(
        f"(NOT public.app_tenant_rls_enforced('{table}')"
        " OR (SELECT public.app_tenant_exempt()) OR "
    )
    clause = sql.tenant_clause(table)
    # The outer row's columns are qualified with the policy table's name, so a
    # subquery alias cannot capture them.
    outer = {
        "threads": "threads.conversation_id",
        "chat_messages": "chat_messages.thread_id",
        "agent_runs": "agent_runs.thread_id",
    }[table]
    assert f"= {outer}" in clause
    org = "(SELECT public.app_tenant_org_id())"
    # Public admits an organization, never none, and never to a run; a member
    # must be active.
    public = f"(({org} IS NOT NULL AND tenant_workspace.is_public) OR " in clause
    assert public == (table != "agent_runs")
    assert "is_public" not in clause or table != "agent_runs"
    assert f"tenant_workspace.organization_id = {org}" in clause
    assert f"tenant_owner.organization_id = {org}" in clause
    assert "AND NOT tenant_member.is_deleted" in clause
    assert f"tenant_member_user.organization_id = {org}" in clause


def test_agent_run_policy_admits_its_own_organization_or_its_thread() -> None:
    clause = sql.tenant_clause("agent_runs")
    org = "(SELECT public.app_tenant_org_id())"
    assert clause.startswith(f"(agent_runs.organization_id = {org} OR EXISTS (")
    assert "WHERE tenant_thread.id = agent_runs.thread_id" in clause


def test_chat_message_and_run_policies_tie_through_the_same_thread_lookup() -> None:
    """The run's thread arm is the message policy less its public arm."""
    org = "(SELECT public.app_tenant_org_id())"
    message = sql.tenant_clause("chat_messages")
    run = sql.tenant_clause("agent_runs")
    public_arm = f"({org} IS NOT NULL AND tenant_workspace.is_public) OR "
    assert public_arm in message
    assert message.replace("chat_messages.thread_id", "X").replace(
        public_arm, ""
    ) in run.replace("agent_runs.thread_id", "X")


def test_enforce_sql_accepts_the_chat_tables() -> None:
    out = sql.enforce_sql("nous_app", list(CHAT_TABLES))
    for table in CHAT_TABLES:
        assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY;" in out
        assert f"'public.{table}'::regclass" in out
    assert "ARRAY['agent_runs', 'chat_messages', 'threads']::text[]" in out
    assert "documents" not in out.split("$tenant_check$")[-1]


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
        sql.enforce_sql("nous_app", ["users"])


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
        [sys.executable, "-I", str(script), "on", "nous_app", "users"],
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


# --- tr02_tenant_rls_chat_runs: threads, chat_messages, agent_runs ----------

MIGRATION_TR02 = BACKEND_ROOT / "alembic" / "versions" / "tr02_tenant_rls_chat_runs.py"


def _frozen_tr02() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "tr02_frozen_under_test", MIGRATION_TR02
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tr02_identity_and_no_application_imports() -> None:
    source = MIGRATION_TR02.read_text()
    assert re.search(r'^revision = "tr02_tenant_rls_chat_runs"$', source, re.M)
    assert re.search(r'^down_revision = "tr01_tenant_org_rls"$', source, re.M)
    assert len("tr02_tenant_rls_chat_runs") <= 32
    assert not re.search(r"^\s*(from|import)\s+src\b", source, re.M)


def test_tr02_frozen_revision_matches_the_builder() -> None:
    """Fails when ``tenant_rls_sql`` drifts from ``tr02_tenant_rls_chat_runs``.

    Add a new revision for a policy change; never edit tr02.
    """
    revision = _frozen_tr02()
    built = [s for table in CHAT_TABLES for s in sql.policy_sql(table)]
    assert list(revision.UPGRADE_STATEMENTS) == built
    assert list(revision.DOWNGRADE_STATEMENTS) == [
        f"DROP POLICY IF EXISTS {sql.POLICY_NAME} ON public.{table}"
        for table in reversed(CHAT_TABLES)
    ]


def test_tr02_touches_no_switch_function_or_rls_flag() -> None:
    revision = _frozen_tr02()
    for statement in revision.UPGRADE_STATEMENTS + revision.DOWNGRADE_STATEMENTS:
        assert "ROW LEVEL SECURITY" not in statement
        assert "FUNCTION" not in statement
        assert "GRANT" not in statement
        assert text(statement)._bindparams == {}


def test_tr02_offline_sql() -> None:
    """``alembic upgrade --sql`` for tr02 alone, in a child process."""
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
            "tr01_tenant_org_rls:tr02_tenant_rls_chat_runs",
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
    for table in CHAT_TABLES:
        assert f"CREATE POLICY tenant_org_isolation ON public.{table}" in out
    assert "ENABLE ROW LEVEL SECURITY" not in out
    assert "app_tenant_rls_enforced(tbl text)" not in out  # tr01 owns the switch
    assert out.index("SET LOCAL lock_timeout = '5s'") < out.index("DROP POLICY")
    assert out.rindex("CREATE POLICY") < out.index("RESET lock_timeout")
