# Frontend standards

## Chat state ownership

Three owners, deliberately different, on the chat surface:

- **TanStack Query** — not the owner of any chat data. `useChatStreaming`
  only reaches for `useQueryClient()` to invalidate project-data caches
  after a tool call finishes; it holds no chat state of its own.
- **Zustand (`@/store/chat-store`)** — canonical server-shaped chat state:
  workspaces/conversations/threads/messages, pagination, freshness, the
  streaming slice, and the request-identity coordinator.
  `frontend/src/store/chat-store.ts` is the **stable facade**: it creates
  the persisted store, combines the per-domain slices under
  `frontend/src/store/chat/` (`types.ts`, `initialState.ts`,
  `requestCoordinator.ts`, `recordIndex.ts`, `selectors.ts`,
  `slices/{selection,workspace,conversation,thread,message,streaming}Slice.ts`),
  and re-exports every selector/type an existing caller already imports.
  **Always import from `@/store/chat-store`** — never reach into
  `./chat/*` from outside the store itself.
- **Component/hook state** — transient, per-render UI concerns live in the
  focused hooks under `frontend/src/hooks/chat/` (`useChatSession`,
  `useChatStreaming`, `useChatThreadActions`, `useSlashCommands`,
  `useCitationPanel`, `useChatDrawer`, `useChatComposerActions`), composed
  by the route (`app/(dashboard)/chat/page.tsx`, a composition root — no
  service imports, no business logic) into `ChatSurface`/
  `ChatTranscriptState`.

Enforced by
`frontend/src/test/architecture/__tests__/maintenanceContracts.test.ts`:
the chat route imports no `@/services/*` module directly, and
`chat-store.ts` stays under its line-count ceiling and only composes slice
creators (no new state or a `create...Slice` defined inline).

## Server-state ownership

One cache owner per server entity. Server state is request-backed data the
backend owns; each entity has exactly **one** client-side cache, never two.

- **TanStack Query owns request-backed server state** — documents, analytics,
  workspace-data reads. If it comes from an endpoint and isn't the chat
  transcript or the `/auth/me` profile, Query caches it.
- **The chat store and `authStore` are the sanctioned owners outside
  Query.** The chat Zustand store (`@/store/chat-store`) is the
  server-canonical owner of the chat transcript
  (workspaces/conversations/threads/messages); the backend is still the
  writer, the store is the client cache. `authStore`
  (`store/authStore.ts`) owns the session and the `/auth/me` profile
  (`user`, `organization`). `agentChatStore` shares the chat store's status
  for the global agent widget's transcript (see its verdict below). Going
  forward no other store may add a server entity outside Query. Other
  stores (`projectStore`, `projectChatStore`, `pipelineStore`) predate
  this rule and already hold server-derived state; they are grandfathered,
  not a license to add more. See [Chat state ownership](#chat-state-ownership)
  and the verdicts under "Legacy server-state stores" below.
- **Never dual-cache the same entity** in Query and the store. If some future
  need genuinely requires both, it demands an explicit written reconciliation
  contract (who wins, when each invalidates) — not two caches drifting apart.
- **Server Actions must not become a third cache.** If Next Server Actions are
  ever adopted for reads/writes, each carries its own authz check and
  participates in coordinated revalidation — it does not shadow-cache what
  Query or the store already owns.
- **A persisted user-scoped key carries its owner or gets cleared.** Anything
  user-scoped written to `localStorage`/`sessionStorage` must either carry
  `ownerUserId` and be checked against the verified user before it is read
  (`chat-storage` via `store/chat/persistedSelection.ts`,
  `default-workspace-object` in `services/workspaceService.ts`), or be
  removed in `clearUserScopedClientState` (`store/authStore.ts`). The
  origin-level stamp (`lib/client-owner.ts`) only decides whether a load
  clears everything; it cannot vouch for a payload another tab wrote later.
  Storage access in that path is best-effort: a refused write or removal
  must never abort the clear. Enforced by
  `src/store/__tests__/auth-client-owner.test.ts` and
  `src/store/__tests__/auth-store-storage-failures.test.ts`.

## Canonical writer + terminal reconciliation

- The backend is the sole persisted-chat writer. A hook that already
  delegates persistence to `useChatStreaming`/the store (e.g.
  `useChatComposerActions`) must never call a second create-message
  endpoint of its own.
- Terminal reconciliation (settling a turn's final state) is owned by
  `chat-store`'s `refreshMessages`: a request-identity guard (the
  module-scope `newestPageRequests` map, deliberately kept outside Immer
  state so an `AbortController` is never proxied/persisted) rejects a stale
  response after a fast thread switch, and `expectationMet` keeps
  `messageFreshness` at `'stale'` — preserving the optimistic overlay —
  until the expected persisted/runtime message id actually appears in the
  fetched page. See `docs/testing/chat-mutation-checks.md` for the guard's
  exact file:line and the mutation-verified proof it actually gates
  something.

## Legacy server-state stores — audit verdicts & contracts

All Zustand stores live in `frontend/src/store/` (GOO-566 merged the old
plural `stores` directory into it). Several hold server entities outside
TanStack Query (see "Server-state ownership"). Most predate the
one-cache-owner rule; `authStore` is a sanctioned owner, not a
grandfathered one (recorded 2026-12). The table below is the per-store
audit (2026-12, GOO-566); the internal `chat/` slices count as part of
`chat-store`. "Dual cache" names a second client copy of the same entity,
with its Query key when Query holds it. A follow-up other than `none` is a filed issue named by that title.

| Store file | Server data | Entity and source | Dual cache | Follow-up |
|---|---|---|---|---|
| `chat-store.ts` (+ `chat/`) | yes | Chat workspaces, conversations, threads and messages (`/api/v2/workspaces`, `/api/v2/conversations`, `/api/v2/threads`, `/api/v2/messages` and the chat SSE stream) | yes, three partial copies of thread records. (1) `useThreadSearch` caches sidebar search hits (thread ids, titles, previews from `POST /api/v2/search/threads`) in Query under `['chat-thread-search', workspaceId, term]`; no thread mutation invalidates that key, so a thread deleted or renamed from the results stays in them until the query refetches. (2) `agentChatStore` holds the same `Thread` rows and their messages, see its row. (3) `projectChatStore` links copy thread titles and counts, and its `startChatFromProject` creates threads that chat-store's lists do not pick up until they reload, see its row | chat-store: reconcile thread copies in search, the agent widget and project links |
| `agentChatStore.ts` | yes | Global agent widget threads and messages (`/agent/threads`, `/agent/execute`, `/agent/stream`, `/agent/confirm`) | yes: `/agent/threads` returns the caller's agent threads, which are the same backend `Thread` rows (same ids, `conversation_id`, titles) that chat-store loads from the workspace feed, and `/agent/threads/{id}/messages` returns the same persisted messages. Neither store reconciles with the other, so a thread deleted or renamed in `/chat` can stay in the open widget | chat-store: reconcile thread copies in search, the agent widget and project links |
| `agentActivityStore.ts` | yes | Live run progress (plan, tool steps, stream cursor, AgentRun id) derived from the chat SSE stream; ephemeral, never fetched | in-flight only: the same SSE `plan` event also fills chat-store `streamingPlan` (the inline transcript), while this store feeds the progress rail; the persisted plan lives on the chat-store message | none |
| `projectStore.ts` | yes | Projects, current project, project documents and notes, bibliography (`/projects`, `/projects/{id}/documents`, `/projects/{id}/notes`, `/projects/{id}/bibliography`) | yes: documents and notes are also in Query under `['project', id, 'documents' \| 'notes']` (`useProjectWorkingFolders`; `ScreeningQueuePanel` reads the same documents key). The invalidation contract below covers the store's own mutations, the upload wizard's document linking and agent tools, but not every writer: `projectChatStore.saveThreadToNote` (`POST /projects/{id}/chat/save-to-note`) creates a note without refreshing `projectNotes` or invalidating `['project', id, 'notes']`; project records also sit in Query under `['projects', 'research-engine-link-options']` (`listWorkflowLinkOptions` pages the same `/projects` list for `CreateProjectModal` and `LegacyProjectRedirect`), which no store mutation invalidates | projectStore: move project documents and notes reads to Query |
| `projectChatStore.ts` | yes | Project ↔ thread links (`/projects/{id}/chat/threads`); it also writes threads (`startChatFromProject`) and project notes (`saveThreadToNote`), which other caches hold (see the chat-store and projectStore rows) | the chat-store binding mirror, reconciled by `threadBindingTokens`; each link also copies the thread's `thread_title`, `message_count` and `last_message_at` from the chat thread, refreshed only by `fetchProjectThreads`, so a rename or delete in `/chat` shows on the project page only after that refetch | chat-store: reconcile thread copies in search, the agent widget and project links |
| `pipelineStore.ts` | yes | Research pipeline state (`/research/projects/{id}/pipeline`) | none | none |
| `research-engine-store.ts` | yes | Research-engine projects (`/api/v1/research-engine/projects`), the active run and its steps (`/runs/{id}`, `/runs/{id}/steps`, SSE `/runs/{id}/stream`) and the pending review (`/runs/{id}/reviews/pending`), written by `ResearchDashboard` and `RunView` | none | research-engine-store: move projects and run reads to Query |
| `authStore.ts` | yes | Signed-in user and organization profile (`/auth/me`) plus the Supabase session flags; the sanctioned owner of the profile (see its verdict below) | none | none |
| `citationStore.ts` | yes | Citations per chat message (`/citations?message_id=`) | yes, in effect: chat-store messages carry the same citations in `message.citations` (message payload and SSE); the store itself has no reader (only `authStore` clears it) | citationStore: remove the unused citation cache |
| `analyticsStore.ts` | no | Analytics dashboard UI state: time range, filters, selected metrics, chart view and refresh settings (client only). The RAG triad real-time metrics live only in Query `['real-time-metrics']` (`useRealTimeMetrics`) | — | none |
| `analytics/analyticsStore.ts` | yes | Analytics reports (`/analytics/reports/{id}/generate`); metrics, graph data, dashboards and alert rules only through setters nobody calls | none; no runtime importer outside the `analytics/` barrel | analytics stores: remove the unused analytics/ store chain |
| `analytics/realtimeStore.ts` | yes | Live analytics metrics from the `/ws/analytics` WebSocket, written by `services/analytics/websocketService.ts` | none; the WebSocket service has no runtime caller | analytics stores: remove the unused analytics/ store chain |
| `analytics/graphStore.ts` | no | Graph view settings, viewport, selection and undo history (client only) | — | none |
| `monitoringStore.ts` | yes | System health, performance, business and infrastructure metrics, alerts (triggered, resolved, updated), user analytics and real-time updates, pushed by `services/monitoringWebsocketService.ts`; `integrations` has no runtime writer (nothing calls `updateIntegrations`) | none; the WebSocket service has no runtime importer (the `components/monitoring` UI that read the store is deleted) | monitoringStore: retire or re-own the monitoring WebSocket cache |
| `notificationStore.ts` | no | In-app notifications built client-side from `agentChatStore` events (`useNotificationBridge`) | — | none |
| `artifactPanelStore.ts` | no | Which artifact the chat panel shows; content is fetched by Query keyed on artifact identity | — | none |
| `sidebar-store.ts` | no | Sidebar layout (persisted to localStorage) | — | none |
| `llm-chat-store.ts` | no | Legacy chat UI chrome (shortcuts dialog, copied message id) | — | none |

On analytics, the "Server-state ownership" claim holds only in part:
`services/analytics/analyticsApi.ts` imports types from `@/store/analytics`
but writes no store, and `useRealTimeMetrics` keeps its metrics in Query
only, but `websocketService.ts` writes `analytics/realtimeStore`. That
WebSocket service has no runtime caller today.

The verdicts for the four stores audited in 2026-07 and for `authStore`
(recorded 2026-12) stand, with the GOO-566 additions noted inline:

- **`projectStore`** — *the* dual-cache: `projectDocuments`/`projectNotes`
  are also Query-cached by `useProjectWorkingFolders` under
  `['project', id, 'documents' | 'notes']` (5-min staleTime).
  **Reconciliation contract:** the Query side is read-only (queries only,
  no Query mutations); writers invalidate the Query keys — store
  mutations (`addDocument`/`removeDocument`/note CRUD) via
  `src/lib/query-client.ts`'s registered client, the project page's
  upload-wizard linking (`handleUploadComplete` in
  `app/(dashboard)/projects/[id]/page.tsx`, invalidates
  `['project', id, 'documents']` once when at least one link succeeds) via
  the same client, agent tools via `useChatStreaming` (/chat) and
  `agentChatStore` (global widget). One writer breaks the contract
  (GOO-566 audit): `projectChatStore`'s `saveThreadToNote` creates a note
  but neither refreshes `projectNotes` nor invalidates
  `['project', id, 'notes']`, so the Notes tab and a warm Working Folders
  query miss the note until their next refetch. The
  store side refetches through its own actions (page effects +
  `projectDataVersion`). `currentProject` and `bibliography` have no Query
  duplicate. `projects` has one partial duplicate: the workflow-link
  options list, `['projects', 'research-engine-link-options']`, built from
  the same `/projects` pages. No store mutation invalidates it, so a rename
  or archive through the store shows there only after a refetch (GOO-566
  audit; see the follow-up in the table). New consumers of project
  documents/notes/drafts should use the Query keys, not new store fields.
- **`agentChatStore`** — sanctioned transcript owner, same status as the
  chat store: server-canonical cache of the global agent widget's threads
  and messages (`/api/v1/agent/*`), which no Query cache duplicates. Those
  threads are the same backend `Thread` rows the chat store loads, so the
  two stores hold overlapping copies with no reconciliation (GOO-566
  audit; see the table). Its outbound obligation is the invalidation
  above whenever a project-mutating tool completes.
- **`projectChatStore`** — exemption: `linkedThreads` has no Query
  duplicate. Its link copy is the chat store's thread→project binding
  mirror, reconciled by the in-file `threadBindingTokens` contract (most
  recent link/unlink per thread wins). Each link also copies display
  fields of the chat thread (`thread_title`, `message_count`,
  `last_message_at`), refreshed only when the project's links refetch
  (GOO-566 audit; see the table).
- **`pipelineStore`** — exemption: `PipelineState` has a single consumer
  (`ResearchPipeline`), no Query duplicate, and per-project supersession
  tokens; migrating it to Query would fix no live hazard.
- **`authStore`** (`store/authStore.ts`) — sanctioned session and profile
  owner: the server-canonical cache of the `GET /auth/me` profile (`user`,
  `organization`) plus the session flags. It also runs sign-in, sign-up,
  sign-out, rejected-session invalidation (`invalidateRejectedSession`) and
  user-scoped clearing (`clearUserScopedClientState`), and no Query cache
  duplicates the profile. **Contract:** the profile has one cache, the
  store; profile reads go through the store (`useAuth` in
  `hooks/useAuth.tsx`, or `useAuthStore`). A Query cache of `/auth/me`
  (for example `['auth', 'me']`) must not be added unless this contract is
  extended first.

Don't add a second cache for any of these entities; if one becomes
necessary, extend the contract here first.

## Generated vs. hand-authored HTTP types

- `frontend/src/types/generated/api.d.ts` is generated from
  `backend/openapi.json` via `pnpm --dir frontend generate:api-types` —
  never hand-edited. See [api-contracts.md](api-contracts.md).
- **Adopt-on-touch**, not all-at-once: touching a file that owns an HTTP
  request/response shape is the trigger to alias it from
  `components['schemas'][...]` (see
  `frontend/src/types/api/workspace-contract.ts`) instead of re-typing it
  by hand. `frontend/src/types/README.md` tracks current adopters.
- Presentation components under `components/chat` don't import
  `types/generated/api.d.ts` directly when a domain adapter already exists
  (`workspace-contract.ts`, `services/workspaceService.ts`) — go through
  the adapter. Enforced by `maintenanceContracts.test.ts`.

## Ratchets

- **Blocking**: `pnpm --dir frontend lint:changed` (ESLint JSON +
  `scripts/ci/check_frontend_quality.mjs` against
  `frontend/quality-baseline.json` — no new errors in changed files, no
  growth of the global error/warning totals, and no growth of the global
  `@typescript-eslint/no-explicit-any`, `as unknown as` and
  `eslint-disable` counts capped in its `rules` object; casts count only in
  code, and `eslint-disable` or inline `/* eslint <rule>: ... */` config
  comments count, never strings) and
  `pnpm --dir frontend quality:exclusions`
  (`scripts/ci/check_tsconfig_exclusions.py` — no new `tsconfig.json`
  production exclusion without an explicit, reviewed baseline update).
- **Coverage**: `pnpm --dir frontend test:coverage --
  --coverage.reporter=json-summary` then
  `node scripts/ci/check_frontend_coverage.mjs
  frontend/coverage/coverage-summary.json` — fails if any global metric
  (lines/branches/functions/statements) drops below the floor committed in
  `frontend/quality-baseline.json`. The measured roots are `app/`,
  `src/components`, `src/hooks`, `src/services`, `src/store`, `src/utils`,
  `src/lib`, `src/contexts` and `src/page-components`
  (`coverage.include` in `frontend/vitest.config.mts`). CI retries a failing
  Vitest test up to twice; `src/test/reporters/retry-reporter.ts` reports
  every retried pass as a `::warning::` line and in a "Vitest retries"
  section of the job summary.
- Full `pnpm --dir frontend lint` and the full-tree type-check stay
  advisory until their debt reaches zero — see [testing.md](testing.md) for
  how to move a floor.

## Endpoint configuration

Browser services consume `getPublicApiOrigin()`, `getPublicApiBaseUrl()` and
`getPublicWebSocketOrigin()` from `frontend/src/utils/publicEndpoints.ts`.
`API_CONFIG.BASE_URL` delegates to that same resolver with `preferLocalProxy`
enabled, retaining same-origin Next.js routing when a local UI is configured
with a remote backend. Direct streaming callers keep the default local-origin
policy. `NEXT_PUBLIC_API_BASE_URL`
takes precedence for versioned API calls; `NEXT_PUBLIC_API_URL` supplies the
origin when no explicit base is set. WebSocket configuration accepts
`NEXT_PUBLIC_WS_URL` and its legacy `NEXT_PUBLIC_WEBSOCKET_URL` alias, otherwise
deriving the protocol and origin from the API. Versioned URLs retain their
version once, and relative API bases stay relative.

Local pages ignore baked remote origins and remote pages ignore loopback
origins. Only the resolver supplies local development defaults. Without a
browser or configured origin, HTTP calls retain `/api/v1` and the WebSocket
origin stays unset. The unreferenced legacy `graphService.ts` and
`graphAnalyticsService.ts` clients for standalone ports 8003/8009/8010 have
been removed after checking repository callers. Historical migration documents
retain their earlier design; they do not establish deployed endpoints.

Both Next.js configurations use `frontend/config/resolveBackendUrl.js` for
server rewrites. Production builds require an explicit `BACKEND_URL`,
`NEXT_PUBLIC_API_URL`, or absolute `NEXT_PUBLIC_API_BASE_URL`; a local
production build may set an intentional local backend. Missing public
variables remain unset instead of becoming localhost strings in the bundle.
SSR/proxy authentication requires a configured Supabase URL and anon key;
`SUPABASE_SERVER_URL` remains the server-only override for container networks.

The `nous/no-loopback-runtime-urls` ESLint rule rejects loopback HTTP/WebSocket
URL literals and template text in runtime `frontend/src` files. Colocated
tests, `src/test`, comments, and the shared resolver's intentional development
defaults are exempt. Endpoint and caller regression tests live in
`src/utils/__tests__` and `src/services/__tests__/publicEndpoints.integration.test.ts`.

## Toolchain

- Node 24, `pnpm@10.18.2` (root `packageManager` + `.nvmrc`); root
  `pnpm-lock.yaml` is the **only** JS lockfile (no nested
  `frontend/pnpm-lock.yaml`). No `npm run`/`npm install` fallback in any
  active script or Dockerfile — enforced by
  `backend/tests/unit/ci/test_toolchain_contract.py`.
- Local-to-CI parity: `pnpm install --frozen-lockfile`,
  `pnpm --dir frontend lint`, `pnpm --dir frontend type-check`,
  `pnpm --dir frontend test` are the exact commands CI's
  `lint-frontend`/`frontend-tests` jobs run.
- The root `vercel.json` is the only Vercel config. The Vercel project Root
  Directory is the repo root (confirmed by the owner on 2026-12-01), so the
  deploy installs with `pnpm install --frozen-lockfile` from there; there is
  no `vercel.json` under `frontend/`. Enforced by
  `frontend/src/test/architecture/__tests__/vercelInstall.test.ts`.

## Commands

```sh
pnpm install --frozen-lockfile
pnpm --dir frontend lint
pnpm --dir frontend lint:changed
pnpm --dir frontend quality:exclusions
pnpm --dir frontend type-check
pnpm --dir frontend test
pnpm --dir frontend validate   # lint + type-check + test in one gate
pnpm --dir frontend test:coverage -- --coverage.reporter=json-summary
node scripts/ci/check_frontend_coverage.mjs frontend/coverage/coverage-summary.json
```
