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

All Zustand stores now live in `frontend/src/store/`. The GOO-566 inventory
below reflects the 2026-12-22 integration. It omits the retired graph,
monitoring and analytics chains. The chat and research entries reflect the
ownership changes since the initial audit. The contracts below govern how
writers reconcile cached data.

| Store file | Server data | Entity and source | Dual cache | Follow-up |
|---|---|---|---|---|
| `chat-store.ts` (+ `chat/`) | yes | Chat workspaces, conversations, threads and messages from the workspace API and chat SSE | Search, widget and project link copies follow the reconciliation contract below | none |
| `agentChatStore.ts` | yes | Widget threads and messages from the agent API | The thread slice reconciles the widget copy | none |
| `agentActivityStore.ts` | yes | Live run progress (plan, tool steps, stream cursor, AgentRun id) derived from the chat SSE stream; ephemeral, never fetched | in-flight only: the same SSE `plan` event also fills chat-store `streamingPlan` (the inline transcript), while this store feeds the progress rail; the persisted plan lives on the chat-store message | none |
| `projectStore.ts` | yes | Projects, current project, documents, notes and bibliography from the projects API | Query also caches documents and notes under the project id | projectStore: move project documents and notes reads to Query |
| `projectChatStore.ts` | yes | Project links from `/projects/{id}/chat/threads` | Thread titles and counts follow the reconciliation contract below | none |
| `pipelineStore.ts` | yes | Research pipeline state (`/research/projects/{id}/pipeline`) | none | none |
| `research-engine-store.ts` | selection only | `activeProject` and `activeRunId` | Query owns project and run reads through `useResearchEngine` | none |
| `authStore.ts` | yes | Signed-in user and organization profile (`/auth/me`) plus the Supabase session flags; the sanctioned owner of the profile (see its verdict below) | none | none |
| `analyticsStore.ts` | no | Analytics dashboard UI state: time range, filters, selected metrics, chart view and refresh settings (client only). The RAG triad real-time metrics live only in Query `['real-time-metrics']` (`useRealTimeMetrics`) | — | none |
| `notificationStore.ts` | no | In-app notifications built client-side from `agentChatStore` events (`useNotificationBridge`) | — | none |
| `artifactPanelStore.ts` | no | Which artifact the chat panel shows; content is fetched by Query keyed on artifact identity | — | none |
| `sidebar-store.ts` | no | Sidebar layout (persisted to localStorage) | — | none |
| `llm-chat-store.ts` | no | Legacy chat UI chrome (shortcuts dialog, copied message id) | — | none |

- **`projectStore`** — *the* dual-cache: `projectDocuments`/`projectNotes`
  are also Query-cached by `useProjectWorkingFolders` under
  `['project', id, 'documents' | 'notes']` (5-min staleTime).
  **Reconciliation contract:** the Query side is read-only (queries only,
  no Query mutations); every writer invalidates the Query keys — store
  mutations (`addDocument`/`removeDocument`/note CRUD) via
  `src/lib/query-client.ts`'s registered client, the project page's
  upload-wizard linking (`handleUploadComplete` in
  `app/(dashboard)/projects/[id]/page.tsx`, invalidates
  `['project', id, 'documents']` once when at least one link succeeds) via
  the same client, agent tools via `useChatStreaming` (/chat) and
  `agentChatStore` (global widget). The
  store side refetches through its own actions (page effects +
  `projectDataVersion`). `currentProject`/`projects`/`bibliography` have no
  Query duplicate. New consumers of project documents/notes/drafts should
  use the Query keys, not new store fields.
- **`agentChatStore`** — sanctioned transcript owner for the global agent
  widget's messages (`/api/v1/agent/*`). Its `threads` list is a second
  copy of the chat thread rows the chat store owns (`GET /agent/threads`
  returns the same backend rows), reconciled by the chat-thread contract
  below through its `reconcileChatThread` action. Its other outbound
  obligation is the invalidation above whenever a project-mutating tool
  completes.
- **`projectChatStore`** — exemption: `linkedThreads` has no Query
  duplicate. Each link copies `thread_title`, `message_count` and
  `last_message_at` from a chat thread row, reconciled by the chat-thread
  contract below through its `reconcileThreadLinks` action. The chat
  store's thread→project binding mirror is reconciled by the in-file
  `threadBindingTokens` contract (most recent link/unlink per thread wins).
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

`research-engine-store` is not one of them: research-engine projects and
runs are Query-owned (`src/hooks/useResearchEngine.ts`) under
`['research-engine', 'projects']` and `['research-engine', 'run', runId]`,
with the run's `'steps'`, `'pending-review'` and `'final-status'` keys
below it. `RunView` applies each SSE event to those keys with
`queryClient.setQueryData`, and the store holds only the selection,
`activeProject` and `activeRunId`.

**Chat-thread copies contract.** The chat store owns chat thread rows.
Three other copies exist: thread search's Query cache
(`['chat-thread-search', workspaceId, term]` in
`hooks/chat/useThreadSearch.ts`), the agent widget's `threads`, and the
project links. `reconcileThreadCopies(change)` in
`store/chat/slices/threadSlice.ts` (re-exported by `@/store/chat-store`) is
the only place that reconciles them. Each owning store applies the change
through its own action; the thread slice never writes their state.

- Every change invalidates the `['chat-thread-search']` prefix (every
  workspace and term) through `src/lib/query-client.ts`.
- `updated` (`updateThread`, so also `resolveThread`, `reopenThread` and
  rename; each successful result with a thread from `bulkResolveThreads`
  and `bulkArchiveThreads`): the agent thread with that id gets `title`
  (`?? 'Untitled'`), `messageCount` and `updatedAt`, and is never added
  when the widget does not hold it. Every matching project link gets
  `message_count` and `last_message_at`, and `thread_title` unless the row's
  title is null.
- `deleted` (`deleteThread`, each successful result of
  `bulkDeleteThreads`): the agent widget drops the thread and only its
  pending confirmation. When it is the active thread, the widget aborts the
  generation and empties the transcript but keeps `inputValue`. Every
  project link for the thread is removed.
- `created` (`createThread`, search only): invalidates search, and reloads
  the conversation's thread list with `loadThreads` only when the chat store
  already holds that list.
- Outside creators call it through `@/store/chat-store`:
  `projectChatStore.startChatFromProject` on success (with the returned
  `conversation_id`), and the agent widget's `onTrace` when a send starts a
  new thread (search only).
- A failed mutation, or one whose chat session changed, reconciles nothing.
- Only mutations through the chat store reconcile. The chat page's rename
  dialog (`commitRename` in `hooks/chat/useChatThreadActions.ts`) calls
  `workspaceService.updateThread` directly, so its renames do not reach the
  copies yet; a follow-up issue routes it through the store.
- It is not ordering-safe: a concurrent list load, a reload, pagination, a
  delayed mutation response, or a confirmation stream of a deleted active
  thread that settles after the delete can still restore an older copy. A
  follow-up issue tracks those races.
- Longer term, the agent widget should read its threads through chat-store
  selectors instead of keeping its own copy.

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
- **Coverage**. Run `pnpm --dir frontend test:coverage` then
  `node scripts/ci/check_frontend_coverage.mjs
  frontend/coverage/coverage-summary.json`. Each global metric must meet
  its floor in `frontend/quality-baseline.json`. Vitest uses AST-aware V8
  remapping. For files matching `coverage.include` and **not** matching
  `coverage.exclude` in `frontend/vitest.config.mts`, executable code that
  no test loads contributes zero covered statements, functions and branches.
  Excluded files such as `src/components/ui/**` and barrel `index.ts` files
  contribute nothing to the totals.

  GOO-757 recalibrated the four metrics once on 2026-12-22 using the same
  568 files and 4,901 tests on `develop` at `68a1520`. The old remapper
  counted synthetic functions in unloaded files and missed branches inside
  uncalled functions. The corrected denominators change the percentages.
  The margin for intervening merges tightened from 0.61–0.83 percentage
  points to 0.50 for each metric. Keep the [ratchet](testing.md) moving
  only upward on this measurement basis. Recheck the dynamic route paths
  and remapping option when upgrading Vitest.

  CI retries a failing Vitest test up to twice. `src/test/reporters/retry-reporter.ts`
  reports every retried pass as a `::warning::` line and in the job summary.
- **Bundle budget**. The `e2e-tests` job copies `.next/static` out of the
  production frontend image and runs `scripts/ci/check_frontend_bundle.mjs`
  on it. The gzipped total JS, total CSS and largest single JS chunk must
  each stay at or below their ceiling, in bytes, under `bundle` in
  `frontend/quality-baseline.json`. `scripts/ci/run_local_ci.sh --frontend`
  does not run this gate, because it does not build the app. After a
  production build (`pnpm --dir frontend build`), run
  `node scripts/ci/check_frontend_bundle.mjs frontend/.next/static`.
  Build-time variables affect the output, so CI's numbers decide.

  A ceiling may be raised, unlike the other floors: edit it in the PR that
  needs the room and give the reason in the PR description. Try lazy loading
  or a smaller dependency first. `--emit-baseline` prints ceilings with 2%
  headroom, rounded up to a whole KiB. Re-measure when upgrading Next, which
  can change how chunks are split.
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

## Animation

- The app loads framer-motion through `<LazyMotion strict>` in
  `frontend/app/providers.tsx`, which wraps every route. Its features load
  asynchronously from `frontend/src/lib/motion-features.ts` (`domAnimation`)
  through `loadMotionFeatures` in `src/lib/motion-loader.ts`, so they stay out
  of each route's first-load chunk. `providers.tsx` preloads them when the
  module evaluates, so the chunk downloads alongside the route's JavaScript.
- Without features an `m.*` element keeps the `initial` style it mounted
  with, such as `opacity: 0`. `createFeatureLoader` retries a failed import
  twice (after 250 ms and 1 s). If every attempt fails, or none has succeeded
  5 s after the load started (a request that stalls without failing), it logs
  it and resolves with `staticFeatures` (`src/lib/motion-fallback.ts`). A
  chunk that arrives after that deadline is not used. That renderer
  writes each element's `animate` target to the DOM in place, on mount and on
  every update, so content shows and follows its props without animating.
  Nothing remounts, and client state survives. Gestures do nothing, exits
  finish at once, and an element driven by `useAnimation()` controls keeps
  its current style.
- Components render `m.*` (`import { m } from 'framer-motion'`), never
  `motion.*`. `AnimatePresence`, `useAnimation`, `useReducedMotion` and types
  import from `framer-motion` as before.
- `strict` throws in dev and tests when a `motion.*` component renders inside
  `LazyMotion`. `src/test/motion/__tests__/lazyMotion.test.tsx` also fails on
  any production import of `motion`, and on a static import of a feature
  bundle (`domAnimation`, `domMax`, `domMin`) outside the two lazy
  `motion-features*.ts` modules.
- A feature beyond `domAnimation` (`layout`, `layoutId`, drag) needs `domMax`.
  Wrap that subtree in `<LazyMotion features={loadMaxMotionFeatures} strict>`
  and call `preloadFeatures(loadMaxMotionFeatures)` in its module, as
  `src/components/ui/agent-plan.tsx` and `new-chat-dialog.tsx` do for
  their `layout` animations. That loads
  `src/lib/motion-features-max.ts` asynchronously, after the app-wide
  features. If the app-wide load fell back to `staticFeatures`, the subtree
  uses it too; if only the `domMax` chunk fails, the subtree keeps
  `domAnimation` and loses only its layout animations.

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
pnpm --dir frontend test:coverage
node scripts/ci/check_frontend_coverage.mjs frontend/coverage/coverage-summary.json
```
