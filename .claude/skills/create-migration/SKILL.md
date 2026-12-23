---
name: create-migration
description: Create a new Alembic migration for the NOUS backend, following the repo's conventions, tenant-scope rules and a safe local verification loop.
disable-model-invocation: true
argument-hint: <what the migration changes>
---

# Create an Alembic migration

Migration to create: $ARGUMENTS

Canonical rules: the "Database & environment" section of
`docs/engineering/gotchas.md`. Read it first; it wins over this skill if they
disagree.

## Safety first

`backend/alembic/env.py` reads `SUPABASE_DB_URL` **before** `DATABASE_URL`.
If `SUPABASE_DB_URL` is set in your shell or `.env`, every Alembic command
that connects goes to that database, not your local one. Never run
`alembic upgrade`, `downgrade`, `stamp` or `revision --autogenerate` against
a shared database. Prefix every Alembic command that connects with
`env -u SUPABASE_DB_URL` and set `DATABASE_URL` to a local database you own.
Do not guess its credentials; read them from your own environment.

If no local database is available, write the migration by hand, skip the
database steps, and report them as `NOT RUN`.

## Steps

1. Branch from a fresh `origin/develop` and find the current head. This
   needs no database:

   ```bash
   git fetch origin develop
   (cd backend && .venv/bin/python ../scripts/ci/check_alembic.py)
   ```

   It must report exactly one head. Migration-bearing PRs land one at a
   time: if another open PR adds a migration, tell the user before you
   start, because the two would fork the chain once both merge.

2. Create the file:

   ```bash
   (cd backend && .venv/bin/alembic revision -m "<short imperative summary>")
   ```

   The revision id must be 32 characters or fewer
   (`alembic_version.version_num` is `VARCHAR(32)`).

3. Fill it in following the existing files (for example
   `backend/alembic/versions/u3v4w5x6y7z8_add_chat_messages_reasoning_summary.py`):
   - Module docstring: one-line summary, `Revision ID`, `Revises`,
     `Create Date`, then a short paragraph on why and on what happens to
     existing rows.
   - `import sqlalchemy as sa` and `from alembic import op`.
   - A real `downgrade()` that undoes `upgrade()` exactly. Never `pass`.
   - Additive changes are nullable or have a server default, so existing
     rows and the running app keep working. Backfills are separate and
     batched.

4. Data rules:
   - A new table that holds organization-scoped data (documents, dedup,
     search suggestions and the like) gets `organization_id` (NOT NULL,
     foreign key, indexed). Queries on it must filter by it.
   - Collections have no `owner_id`; ownership goes through
     `Workspace.owner_id`. Do not add an `owner_id` shortcut.
   - Every foreign key into `threads`, `chat_messages`, or any table a
     thread delete cascades into, needs `ondelete="CASCADE"` or
     `"SET NULL"` in both the model and the migration (SET NULL needs a
     nullable column). Write it into the migration by hand: no test checks
     the migration's rule. Then add the model to `_MODELS` in
     `backend/tests/integration/test_retention_thread_purge_postgres.py`,
     with a row in `_bind_everything`.
   - Sort and filter columns exposed to the API use the validated enums in
     `backend/src/shared/enums.py`.

5. Update the SQLAlchemy model in `backend/src/models/` to match.

6. Add a unit test `backend/tests/unit/test_<name>_migration.py` modelled on
   `backend/tests/unit/test_agent_run_events_tenant_scope_migration.py`, and
   run it with the related architecture tests:

   ```bash
   backend/.venv/bin/python -m pytest -q backend/tests/unit/test_<name>_migration.py backend/tests/unit/architecture
   ```

7. Round-trip on your local database only (see Safety first). The commands
   are chained with `&&` so each runs only if the previous one succeeded: if
   the new `upgrade head` fails, the database is still at the previous head,
   and a `downgrade -1` would revert the previous migration instead of the
   new one.

   ```bash
   (cd backend \
     && env -u SUPABASE_DB_URL DATABASE_URL=<local url> .venv/bin/alembic upgrade head \
     && env -u SUPABASE_DB_URL DATABASE_URL=<local url> .venv/bin/alembic downgrade -1 \
     && env -u SUPABASE_DB_URL DATABASE_URL=<local url> .venv/bin/alembic upgrade head \
     && .venv/bin/python ../scripts/ci/check_alembic.py)
   ```

   If any step fails, stop and report it. Check the current revision with
   `env -u SUPABASE_DB_URL DATABASE_URL=<local url> .venv/bin/alembic current`
   (from `backend/`) before running anything else. `check_alembic.py` must
   pass with one head: the new revision.

## Report

List the file created, its `revision` and `down_revision`, the model change,
the test results, and the round-trip result or `NOT RUN` with the reason. Do
not commit unless the user asks.
