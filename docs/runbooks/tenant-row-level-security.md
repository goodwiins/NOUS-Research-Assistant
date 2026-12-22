# Tenant row-level security (GOO-455)

Status: current as of revision `tr02_tenant_rls_chat_runs`. Owner steps are
below. `tr01_tenant_org_rls` covers `documents`; `tr02_tenant_rls_chat_runs`
adds `threads`, `chat_messages` and `agent_runs`. Each table is switched on
on its own.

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
| Policy `tenant_org_isolation` on `threads`, `chat_messages`, `agent_runs` | Alembic `tr02_tenant_rls_chat_runs` | present, inert |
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
- The same holds for `threads`, `chat_messages` and `agent_runs`: the switch
  test comes first in each predicate, so off folds the whole predicate,
  subqueries included
  (`test_chat_tables_switched_off_see_every_row_and_plan_has_no_filter`).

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

### Threads, chat messages and agent runs

`threads` and `chat_messages` have no `organization_id`, and their access is
membership-scoped, across organizations by design (owner, active member or
public workspace; see
[data-isolation-matrix.md](../engineering/data-isolation-matrix.md)). A plain
organization predicate would hide rows from cross-organization members and
public-workspace readers, so their policy checks that the row's workspace is
**tied** to the transaction's organization `O`:

```sql
-- tenant_workspace is tied to O = (SELECT public.app_tenant_org_id())
(O IS NOT NULL AND tenant_workspace.is_public)
OR tenant_workspace.organization_id = O
OR EXISTS (owner of tenant_workspace in users with organization_id = O)
OR EXISTS (active member of tenant_workspace in users with organization_id = O)
```

| Table | Row admitted when |
| --- | --- |
| `threads` | its conversation's workspace is tied |
| `chat_messages` | its thread's workspace is tied (`threads` -> `conversations` -> `workspaces`) |
| `agent_runs` | `organization_id = O`, or its thread's workspace is tied by organization, owner or member (not by being public) |

The exact SQL is `tenant_clause()` in `backend/src/core/tenant_rls_sql.py`,
frozen in `tr02_tenant_rls_chat_runs`. Same shape as `documents`: restrictive,
`TO PUBLIC`, switch first, then the exemption, the same predicate in `USING`
and `WITH CHECK`.

Why this is correct for every legitimate reader: an owner or member acts for
their own `users.organization_id`, which is exactly what the tenancy
middleware puts in `app.org_id`. So owner, member and public access all pass.

- It is coarser than the app's rule. A same-organization non-member passes,
  and `WITH CHECK` lets any tied organization write (the app limits writes to
  members and editors). The backstop narrows a missing filter from every
  organization's threads to those tied to the caller's organization.
- The `agent_runs` thread arm keeps thread-wide reads whole. The single-writer
  guard (`agent_submission_service._ensure_thread_idle`) and the branch guards
  (`services/threads/message_branches.py`) read every run of a thread,
  whoever started it. A run is hidden only when its thread is not tied, and
  then the caller cannot reach the thread at all. So
  `uq_agent_runs_active_thread` still surfaces as the 409.
- A soft-deleted member no longer ties the workspace. An agent turn of a member
  removed mid-run then fails its message writes; the run row itself passes by
  its own organization.
- A public workspace shows every organization its threads and messages, not
  its runs. A run holds its starter's request, tool executions and result;
  every run reader filters by user and organization, and the thread-wide
  guards run for editors, whom the member arm admits.
- No organization admits nothing, a public workspace included.
- Proof: `test_chat_tables_*` and
  `test_cross_organization_member_and_legacy_owner_are_admitted` in
  `backend/tests/integration/two_account/test_tenant_rls_postgres.py`.

The policies reference `conversations`, `workspaces`, `workspace_members` and
`users` (and `threads`, from the other two). PostgreSQL records that: a later
migration that drops or retypes a referenced column
(`workspace_members.is_deleted`, `users.organization_id`,
`workspaces.is_public`, ...) must drop and recreate these policies around it.
The subqueries run as the caller, so they need the GOO-454 permissive policy
on any of those tables that has RLS enabled (the sync adds it to all of
them). If one of them ever gets a restrictive tenant policy of its own, this
lookup is filtered by it too.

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
  pool. None of them reads a policy table today (raw connections run
  `SELECT 1` or take an advisory lock; LangGraph uses its own checkpoint
  tables). A new raw-connection reader of one sees nothing once that table is
  enforced.

Context reaches executor threads only when the callable is wrapped with
`run_in_current_context` (`ThreadPoolExecutor.submit` and
`loop.run_in_executor` do not copy context; `asyncio.to_thread`,
`run_in_threadpool`, `create_task` and `asyncio.run` do).

## Who acts for which organization

Every path that reads or writes a policy table (`documents`, `threads`,
`chat_messages`, `agent_runs`) must be in one of these lists. A new path that
is in none of them reads nothing once that table is enforced.
Search the code for `db_tenant_scope`, `tenant_rls_exempt`,
`run_in_current_context` and `CELERY_TENANT_RLS_EXEMPT_TASKS`.

### Scoped to one organization

| Path | Where the scope is entered |
| --- | --- |
| Every request through `MultiTenancyMiddleware` | `backend/src/middleware/multi_tenancy.py`, `tenant_context_manager` |
| `POST /api/v1/search/authenticated/hybrid` (API key, no middleware) | `backend/src/api/search/search.py`, the key's organization |
| Trigger-batch `POST .../process` and `GET .../jobs/{id}` (capability, no middleware) | `backend/src/api/documents/processing.py`, the capability's organization |
| alphaXiv `/live` websocket | `backend/src/api/compat/alphaxiv_live.py`, the actor's organization |
| Harness bridge websocket `/api/v1/harness/connect` (runs, threads, messages of the bridge user) | `backend/src/api/harness.py`, the bridge user's organization, looked up once per socket while the context is on |
| Realtime websocket mid-session `subscribe` to a `thread:` / `conversation:` channel | `_may_subscribe_to_resource_channel` in `backend/src/services/websocket/websocket_manager.py`, the connection's organization |
| Celery `run_agent_job` | `backend/src/tasks/agent_run_tasks.py`, the run owner's organization. Its claim and its fail writes run before that scope exists or after it ends, so each runs in its own `tenant_rls_exempt` block (`_JOB_ID_EXEMPTION`); they touch only the run their `job_id` names |
| Requests' detached work: `BackgroundTasks`, streaming bodies, `asyncio.create_task` in a route (agent run projection, the alphaXiv chat producer), `asyncio.to_thread` (thread summarize route) | inherits the request's scope (context copied at creation) |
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
- Threads, messages and runs of every organization (`tr02`):
  `agent_run_tasks.sweep_stale_agent_runs` (beat: reaps stale runs),
  `harness_dispatch.dispatch_harness` (beat: claims, reconciles and projects
  harness runs, writing their assistant message and thread),
  `artifact_tasks.drain_artifacts` (beat: artifact outbox, appends run
  events), `retention_tasks.purge_soft_deleted_threads` (daily purge) and
  `tasks.summarize_thread` (the one thread its payload names; a shared
  thread's organization is not the payload's to choose).

These keep their own `organization_id` filters; the exemption only stops the
backstop from hiding rows from them. Narrowing each one to its payload's
organization is follow-up work.

### Not affected

- Tasks and loops that read no policy-table row: the cleanup, health,
  artifact-upload sweep, deposit, research-run and synthetic/append-only
  retention purges, and the app lifespan.
- Middleware work before the organization is known (`ensure_user_and_org`):
  it touches `users` and `organizations` only.
- The realtime WebSocket's connect step (`backend/src/api/realtime/websocket_v2.py`)
  reads `users` only; its thread reads are the scoped `subscribe` check above.
  `document_realtime_service` starts with the app, but its `documents` reads
  run only from event handlers that nothing calls today. If a caller is
  added, it needs a scope or an exemption.

### Scripts

Maintenance scripts under `backend/scripts/` (backfills, KG repair, restores,
retrieval evals, storage reconcile, synthetic traffic,
`neutralize_cross_org_message_citations.py`, which joins `chat_messages` and
`threads` across organizations) work across organizations. Run them with the
owner URL, never `nous_app`'s. As the owner they bypass RLS.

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
  enforcing on a large tenant. Thread and message full-text search are
  affected the same way once `threads` / `chat_messages` are enforced.
- With `threads`, `chat_messages` and `agent_runs` enforced, a query that
  forgot its membership filter returns the threads, messages and runs of
  workspaces tied to the caller's organization (see the policy section), not
  every organization's. Membership, public and owner reads are unchanged.
- An `agent_runs` row with `organization_id` `NULL` and no thread passes for
  no organization. A run without an organization of its own passes only
  through its thread.

## Tables without a policy, and why

- `conversations`, `workspaces`, `workspace_members`: the policies above read
  them to find a row's tie, and they are membership-scoped the same way. A
  policy of their own is follow-up work; it would also filter the tie lookup.
- `agent_run_events`, `agent_outbox`, `agent_runtime_snapshots`: keyed by
  run. They hold run content (`agent_run_events` replays the stream). A policy
  through `agent_runs` (an `EXISTS` on the parent run) is follow-up work. Note
  that `run_event_store.append_event` locks and bumps the parent `agent_runs`
  row, so once `agent_runs` is enforced an unscoped appender finds no run.

## Query cost

- Off: none. The predicate folds to `true`; the plan is the owner's plan.
- On: two `InitPlan`s per statement (exemption and organization, evaluated
  once), plus a cheap per-row `OR` on `documents`. The `organization_id = $x`
  comparison is indexable. Non-leakproof user predicates (`@@`, `ILIKE`)
  lose their index use, as above.
- On, `threads` / `chat_messages` / `agent_runs`: a correlated `EXISTS` per
  row through `conversations` and `workspaces` by primary key, then the owner
  and member lookups by index. For `chat_messages` the inner `threads` lookup
  is itself filtered by the `threads` policy when that table is enforced, so
  the tie is checked twice. Local measurement (PostgreSQL 14, laptop, 2
  organizations, 1,000 workspaces, 4,000 threads, 200,000 messages, warm
  cache, best of 5, non-owner role): messages of one thread (50 rows)
  0.015 ms off, 0.18 to 0.40 ms on; threads of one conversation 0.007 ms off,
  0.05 ms on; the active-run guard 0.003 ms off, 0.09 ms on; an unfiltered
  `count(*)` over `chat_messages` 10 ms off, 21 ms on. Not measured on a
  deployment database; measure on a copy before enforcing on a large tenant.
- Switching on or off redefines the switch function. PostgreSQL drops cached
  plans that inlined it; the next statements re-plan.
- The migrations' `CREATE POLICY` takes a brief `ACCESS EXCLUSIVE` lock on
  each table (`documents`, bounded by `lock_timeout = 30s`; then `threads`,
  `chat_messages`, `agent_runs` in one transaction, each wait bounded by
  `lock_timeout = 5s`). tr02 holds `threads` while it waits for the next
  table, so reads of `threads` can queue for up to about 15 s. A timeout or
  deadlock fails the upgrade whole; rerun the deploy.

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

5. Later, and only after `documents` has run cleanly: threads, messages and
   runs. `on` enforces exactly the tables it names and switches every other
   table off, so name `documents` again:

   ```sh
   python3 backend/src/core/tenant_rls_sql.py on nous_app documents threads chat_messages agent_runs > tenant_on.sql
   ```

   Read it and apply it as in step 3. The deployed build must include
   `tr02_tenant_rls_chat_runs` and the scopes and exemptions listed above
   for these tables; with an older backend, `sweep_stale_agent_runs`,
   harness dispatch, the artifact drain, the thread purge, the summarizer,
   the bridge socket and the `run_agent_job` claim would see no row. Verify
   with `status` (all four rows true), then as `nous_app` with no
   organization:

   ```sql
   BEGIN; SET LOCAL ROLE nous_app; SELECT count(*) FROM threads; ROLLBACK;  -- 0
   ```

   Then use the app: open your own thread, a public workspace's thread and a
   thread of a workspace another organization invited you to; send a turn
   (Celery agent run), branch a message, let the stale-run sweep and the
   harness dispatch tick, and watch the worker log for empty-result warnings.

## Rollback

1. Switch enforcement off. It is instant and needs no deploy:

   ```sh
   python3 backend/src/core/tenant_rls_sql.py off | nh_psql -T
   ```

   The policy then folds to `true`. RLS stays enabled on `documents`, and
   `nous_app_full_access` keeps passing every row. To drop only the chat
   tables, re-run `on nous_app documents` instead: it switches the others off.
2. Then, if wanted, unset `DB_TENANT_CONTEXT_ENABLED` and deploy.
3. `alembic downgrade` past `tr02_tenant_rls_chat_runs` drops the three chat
   policies only; past `tr01_tenant_org_rls`, the `documents` policy and the
   three functions. Switch off first; neither disables RLS.

## Known limits

- The application role can run `set_config` itself. A SQL injection that
  controls a whole statement can set `app.tenant_exempt` or another
  organization's id. This backstop targets the missing-filter bug class, not
  injection.
- Only `documents`, `threads`, `chat_messages` and `agent_runs` have a
  policy. See the list above for the rest.
- The chat-table policies are an organization-level approximation of
  membership: a same-organization non-member passes, and a tied organization
  can write where the app only lets members write.
- Raw connections and the LangGraph pool get no context (see above).
