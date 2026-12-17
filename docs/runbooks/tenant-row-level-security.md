# Tenant row-level security (GOO-455)

Status: current as of revision `tr01_tenant_org_rls`. Owner steps are below.

PostgreSQL row-level security (RLS) that hides other organizations' rows from
the application role. It is a backstop for the missing-filter bug class: a
query that forgets `organization_id` returns only the caller's organization's
rows instead of every organization's. The per-query `organization_id` filters
stay the primary control.

It needs the non-owner application role from
[app-database-role.md](app-database-role.md) (GOO-454). The owner and any
`BYPASSRLS` role skip every policy, so without that role this changes nothing.

## What ships, and what is off

| Piece | Where | Default |
| --- | --- | --- |
| Policy `tenant_org_isolation` on `documents` | Alembic `tr01_tenant_org_rls` | present, inert |
| Switch function `public.app_tenant_rls_enforced(tbl)` | same migration, created once | enforces no table |
| Helpers `app_tenant_org_id()`, `app_tenant_exempt()` | same migration | - |
| Per-transaction context (`app.org_id`, `app.tenant_exempt`) | `backend/src/core/tenant_rls.py` | off: `DB_TENANT_CONTEXT_ENABLED` unset |
| Celery exemptions | `backend/src/tasks/tenant_db_scope.py` | read only when the context is on |
| Operator SQL (`on`, `off`, `status`) | `backend/src/core/tenant_rls_sql.py` | - |

The migration enables RLS on no table. Enforcement needs three things at
once: RLS enabled on the table, the table listed in the switch function, and
the application role connected. The operator's `on` step does the first two.

### Off is the same as before

- With `DB_TENANT_CONTEXT_ENABLED` unset, no SQLAlchemy listener is installed,
  so not one statement changes (`test_off_installs_nothing_and_changes_no_statement`).
- With the switch empty, the policy predicate starts with
  `NOT public.app_tenant_rls_enforced('documents')`. The function is a `STABLE`
  SQL function the planner inlines, so the predicate folds to `true` and the
  plan has no filter at all
  (`test_switched_off_role_sees_every_row_and_plan_has_no_filter`).
- The migration does not enable RLS on `documents`, so until the operator's
  `on` step the policy is never consulted.

## The policy

```sql
CREATE POLICY tenant_org_isolation ON public.documents
AS RESTRICTIVE FOR ALL TO PUBLIC
USING (NOT public.app_tenant_rls_enforced('documents')
       OR (SELECT public.app_tenant_exempt())
       OR organization_id = (SELECT public.app_tenant_org_id()))
WITH CHECK (<the same predicate>);
```

- `RESTRICTIVE` means PostgreSQL ANDs it with the permissive policies. It can
  only remove rows. The GOO-454 sync keeps `nous_app_full_access`
  (permissive, `USING (true)`) on every RLS table, including `documents`; a
  restrictive policy needs at least one permissive one to pass anything.
  Because the tenant policy is restrictive, a re-created `full_access` policy
  cannot switch tenant isolation off.
- `app.org_id` unset or empty reads as `NULL`, and `organization_id = NULL`
  is never true: a transaction with no organization reads and writes no
  `documents` row.
- `WITH CHECK` stops an insert or update that would put a row in another
  organization.
- Foreign-key checks and `ON DELETE CASCADE` run as the table owner, so RLS
  does not affect them.

## How the backend sets the context

`tenant_rls.install()` (called from `backend/src/core/database.py` when
`DB_TENANT_CONTEXT_ENABLED` is true) adds one `after_begin` listener on
`sqlalchemy.orm.Session`. Every transaction of every session runs:

```sql
SELECT set_config('app.org_id', :org_id, true),
       set_config('app.tenant_exempt', :exempt, true)
```

- `true` makes both settings transaction-local. PostgreSQL clears them at
  COMMIT or ROLLBACK, so a pooled connection never carries them to its next
  user (`test_setting_does_not_outlive_its_transaction_on_a_pooled_connection`).
- The listener runs for each new transaction, after a commit too.
- It covers sync sessions (Celery), every `AsyncSession` (its inner sync
  session), `get_db`, `get_db_sync` and `tool_session`.
- The values come from a `ContextVar`, set by `db_tenant_scope(org)` or
  `tenant_rls_exempt(reason)`. No scope means empty values, which means deny.
- Not covered: raw `engine.connect()` connections and the LangGraph psycopg
  pool. None of them reads `documents` today (raw connections run `SELECT 1`
  or take an advisory lock; LangGraph uses its own checkpoint tables). A new
  raw-connection reader of `documents` sees nothing once enforcement is on.

Context reaches executor threads only when the callable is wrapped with
`run_in_current_context` (`ThreadPoolExecutor.submit` and
`loop.run_in_executor` do not copy context; `asyncio.to_thread`,
`run_in_threadpool`, `create_task` and `asyncio.run` do).

## Who acts for which organization

Every path that reads or writes `documents` must be in one of these lists.
A new path that is in none of them reads nothing once enforcement is on.
Search the code for `db_tenant_scope`, `tenant_rls_exempt`,
`run_in_current_context` and `CELERY_TENANT_RLS_EXEMPT_TASKS`.

### Scoped to one organization

| Path | Where the scope is entered |
| --- | --- |
| Every request through `MultiTenancyMiddleware` | `backend/src/middleware/multi_tenancy.py`, `tenant_context_manager` |
| `POST /api/v1/search/authenticated/hybrid` (API key, no middleware) | `backend/src/api/search/search.py`, the key's organization |
| Trigger-batch `POST .../process` and `GET .../jobs/{id}` (capability, no middleware) | `backend/src/api/documents/processing.py`, the capability's organization |
| alphaXiv `/live` websocket | `backend/src/api/compat/alphaxiv_live.py`, the actor's organization |
| Celery `run_agent_job` | `backend/src/tasks/agent_run_tasks.py`, the run owner's organization |
| Executor threads of hybrid search, research chat, retrieval diagnostics, research-run connectors, search-quality evaluation and the agent KG tools | `run_in_current_context` at each `submit` / `run_in_executor` |

### Exempt (all organizations), each with a reason

The Celery tasks in `CELERY_TENANT_RLS_EXEMPT_TASKS`
(`backend/src/tasks/tenant_db_scope.py`). A `task_prerun` signal enters the
exemption and `task_postrun` always leaves it. A unit test fails when a
listed name is not a registered task.

- Ingestion pipeline: `process_document_ingestion`, `extract_text_content`,
  `extract_entities`, `generate_embeddings`, `index_in_graph`,
  `kg_extract_entities_job`, `kg_merge_entities_job`,
  `document_processing_tasks.retry_failed_processing`. They load a document
  by id from a queued job; the job, not a request, carries the organization.
- Cross-tenant sweeps and beat jobs: `processing_tasks.sweep_stuck_processing_jobs`,
  `reconcile_jobs.reconcile_lost_processing_jobs`,
  `reconcile_tasks.reconcile_satellite_indexes`,
  `bedrock_sync_tasks.bedrock_kb_sync_tick`,
  `document_embedding_tasks.embed_documents`,
  `document_embedding_tasks.backfill_document_embeddings`,
  `document_processing_tasks.generate_processing_report`,
  `search_update_tasks.tick`, `arxiv_paper_tasks.import_recent`,
  `integration_action_tasks.drain_integration_actions`.
- Evaluation and research jobs that carry their organization in the payload:
  the four `evaluation_tasks.run_*_evaluation` tasks and
  `research_tasks.run_extraction_matrix`.

These keep their own `organization_id` filters; the exemption only stops the
backstop from hiding rows from them. Narrowing each one to its payload's
organization is follow-up work.

### Not affected

- Tasks and loops that read no `documents` row: the cleanup, health,
  retention, artifact, harness, deposit, summarize, research-run and
  stale-run sweeps, and the app lifespan.
- Middleware work before the organization is known (`ensure_user_and_org`):
  it touches `users` and `organizations` only.
- The mounted WebSocket API (`backend/src/api/realtime/websocket_v2.py`,
  `backend/src/services/websocket/`) reads `users`, threads and conversations,
  not `documents`. `document_realtime_service` starts with the app, but its
  `documents` reads run only from event handlers that nothing calls today.
  If a caller is added, it needs a scope or an exemption.

### Scripts

Maintenance scripts under `backend/scripts/` (backfills, KG repair, restores,
retrieval evals, storage reconcile, synthetic traffic) work across
organizations. Run them with the owner URL, never `nous_app`'s. As the owner
they bypass RLS.

## Behavior change when enforced

- A query that forgot its `organization_id` filter returns only the caller's
  organization's rows.
- Shared threads cross organizations (public workspaces, cross-org members;
  see [data-isolation-matrix.md](../engineering/data-isolation-matrix.md)).
  A citation or attachment that points at another organization's document no
  longer loads that document: presenters fall back to the stored title or
  nothing. This matches GOO-671's intent.
- Full-text search: the policy's functions are not leakproof, so PostgreSQL
  will not use a `tsvector` `@@` or `ILIKE` index ahead of the security
  predicate. Document full-text search then scans the organization's rows by
  the `organization_id` index and filters them. Measure it on a copy before
  enforcing on a large tenant.

## Tables without a policy, and why

- `threads`, `chat_messages`: access is by workspace membership and is
  cross-organization by design (public workspaces, cross-org members). An
  organization predicate would break legitimate reads.
- `agent_runs` (and `agent_run_events`, `agent_outbox`): read thread-wide,
  which can span organizations; read by cross-tenant beat sweeps
  (`sweep_stale_agent_runs`, harness dispatch, artifact drain); claimed by
  `run_agent_job` before the organization is known; and written with a `NULL`
  organization when a payload lacks one. A policy there would turn
  `_ensure_thread_idle`'s 409 into an integrity error and hide runs from the
  sweeps. It needs its own change.

## Query cost

- Off: none. The predicate folds to `true`; the plan is the owner's plan.
- On: two `InitPlan`s per statement (exemption and organization, evaluated
  once), plus a cheap per-row `OR` on `documents`. The `organization_id = $x`
  comparison is indexable. Non-leakproof user predicates (`@@`, `ILIKE`)
  lose their index use, as above.
- Switching on or off redefines the switch function. PostgreSQL drops cached
  plans that inlined it; the next statements re-plan.
- The migration's `CREATE POLICY` takes a brief `ACCESS EXCLUSIVE` lock on
  `documents`.

## Rollout

Prerequisite: GOO-454 is live, so the backend, worker and beat connect as
`nous_app`. Do each step on its own and check it before the next.

1. Deploy a build with this revision. `alembic upgrade heads` creates the
   policy, helpers and switch. Nothing changes. Check:

   ```sql
   SELECT public.app_tenant_rls_enforced('documents');  -- false
   ```

2. Set `DB_TENANT_CONTEXT_ENABLED=true` for the backend, worker and beat. On
   nous-home, add it to the env file (`NOUS_ENV_FILE`, read by all three) and
   deploy. The backend logs
   `Tenant DB context on: every transaction sets app.org_id and app.tenant_exempt`.
   Still nothing is enforced; the settings are only set.

3. Turn enforcement on, as the owner:

   ```sh
   python3 backend/src/core/tenant_rls_sql.py on nous_app documents > tenant_on.sql
   ```

   Read `tenant_on.sql`, then apply it (on nous-home with `nh_psql -T <
   tenant_on.sql`, see [app-database-role.md](app-database-role.md)). In one
   transaction it enables RLS on `documents`, re-runs the GOO-454 sync (which
   adds `nous_app_full_access` there), checks the restrictive policy exists,
   then lists `documents` in the switch. It fails and changes nothing if the
   policy is missing.

4. Verify:

   ```sh
   python3 backend/src/core/tenant_rls_sql.py status | nh_psql -T
   ```

   `documents` shows `rls_enabled`, `enforced` and `has_policy` all true.
   Then, as `nous_app` with no organization:

   ```sql
   BEGIN; SET LOCAL ROLE nous_app; SELECT count(*) FROM documents; ROLLBACK;  -- 0
   ```

   Then use the app: open a document, search, run an ingestion, run an agent
   turn that retrieves.

## Rollback

1. Switch enforcement off. It is instant and needs no deploy:

   ```sh
   python3 backend/src/core/tenant_rls_sql.py off | nh_psql -T
   ```

   The policy then folds to `true`. RLS stays enabled on `documents`, and
   `nous_app_full_access` keeps passing every row.
2. Then, if wanted, unset `DB_TENANT_CONTEXT_ENABLED` and deploy.
3. `alembic downgrade` past `tr01_tenant_org_rls` drops the policy and the
   three functions. Switch off first; it does not disable RLS.

## Known limits

- The application role can run `set_config` itself. A SQL injection that
  controls a whole statement can set `app.tenant_exempt` or another
  organization's id. This backstop targets the missing-filter bug class, not
  injection.
- Only `documents` has a policy. See the list above for the rest.
- Raw connections and the LangGraph pool get no context (see above).
