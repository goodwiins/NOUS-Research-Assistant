"""organization row-level security policy on documents, switched off

GOO-455. Creates, in schema ``public``:

* ``app_tenant_org_id()`` and ``app_tenant_exempt()``, which read the
  transaction-local settings ``app.org_id`` and ``app.tenant_exempt`` that
  the backend sets when ``DB_TENANT_CONTEXT_ENABLED`` is on;
* the switch ``app_tenant_rls_enforced(text)``, created enforcing no table
  and never replaced by this revision once it exists (so re-running it cannot
  undo an operator's switch);
* ``tenant_org_isolation``, a RESTRICTIVE policy ``TO PUBLIC`` on
  ``documents`` with separate USING and WITH CHECK clauses.

It enables row-level security on no table and grants nothing. While the
switch lists no table the policy folds to ``true``; on a table without RLS it
is not consulted at all. Superusers and table owners bypass RLS. So this
revision changes no query result and no plan for any deployment until an
operator runs ``python3 backend/src/core/tenant_rls_sql.py on <role>
documents`` (``docs/runbooks/tenant-row-level-security.md``). No application
role is needed: a restrictive policy can only remove rows, never grant them.

The SQL is frozen text, imported from nowhere, so a later change to
``src/core/tenant_rls_sql.py`` cannot change what this revision does.
``tests/unit/core/test_tenant_rls_sql.py`` fails when that builder's output
drifts from this text: change the policy in a new revision instead.

Revision ID: tr01_tenant_org_rls
Revises: mx01_matrix_extraction_ledger
Create Date: 2026-12-16
"""

from alembic import op  # type: ignore[attr-defined]

revision = "tr01_tenant_org_rls"
down_revision = "mx01_matrix_extraction_ledger"
branch_labels = None
depends_on = None

_PREDICATE = (
    "(NOT public.app_tenant_rls_enforced('documents')"
    " OR (SELECT public.app_tenant_exempt())"
    " OR organization_id = (SELECT public.app_tenant_org_id()))"
)

UPGRADE_STATEMENTS = (
    "CREATE OR REPLACE FUNCTION public.app_tenant_org_id() RETURNS uuid\n"
    "LANGUAGE sql STABLE PARALLEL SAFE\n"
    "AS $fn$ SELECT NULLIF(pg_catalog.current_setting('app.org_id', true), '')"
    "::uuid $fn$",
    "CREATE OR REPLACE FUNCTION public.app_tenant_exempt() RETURNS boolean\n"
    "LANGUAGE sql STABLE PARALLEL SAFE\n"
    "AS $fn$ SELECT COALESCE(pg_catalog.current_setting('app.tenant_exempt', "
    "true), '') = 'on' $fn$",
    "GRANT EXECUTE ON FUNCTION public.app_tenant_org_id() TO PUBLIC",
    "GRANT EXECUTE ON FUNCTION public.app_tenant_exempt() TO PUBLIC",
    "DO $tenant_switch$\n"
    "BEGIN\n"
    "    IF to_regprocedure('public.app_tenant_rls_enforced(text)') IS NOT NULL"
    " THEN\n"
    "        RAISE NOTICE 'tenant_rls: switch public.app_tenant_rls_enforced"
    " exists; left unchanged';\n"
    "        RETURN;\n"
    "    END IF;\n"
    "    EXECUTE $create$CREATE OR REPLACE FUNCTION"
    " public.app_tenant_rls_enforced(tbl text) RETURNS boolean\n"
    "LANGUAGE sql STABLE PARALLEL SAFE\n"
    "AS $sw$ SELECT tbl = ANY (ARRAY[]::text[]) $sw$$create$;\n"
    "END\n"
    "$tenant_switch$",
    "GRANT EXECUTE ON FUNCTION public.app_tenant_rls_enforced(text) TO PUBLIC",
    "DROP POLICY IF EXISTS tenant_org_isolation ON public.documents",
    "CREATE POLICY tenant_org_isolation ON public.documents"
    " AS RESTRICTIVE FOR ALL TO PUBLIC"
    f" USING {_PREDICATE} WITH CHECK {_PREDICATE}",
)

# Dropping the restrictive policy can only give the application role back
# rows it already had before this revision; the permissive GOO-454 policy (if
# any) and the table's RLS flag are left as they are.
DOWNGRADE_STATEMENTS = (
    "DROP POLICY IF EXISTS tenant_org_isolation ON public.documents",
    "DROP FUNCTION IF EXISTS public.app_tenant_rls_enforced(text)",
    "DROP FUNCTION IF EXISTS public.app_tenant_exempt()",
    "DROP FUNCTION IF EXISTS public.app_tenant_org_id()",
)


# DROP/CREATE POLICY takes ACCESS EXCLUSIVE on documents. Behind a long
# ingestion transaction it would otherwise queue every documents read for as
# long as it waits; give up instead and let the deploy retry. SET LOCAL ends
# with the transaction, so a failed run leaves no setting behind.
_LOCK_TIMEOUT = "30s"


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
