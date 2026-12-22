# Frontend realtime transport rule

Status: accepted (2026-07-11)
Audit: C8 (P5.3) — dead frontend WebSocket clients.

## Amendment (2026-12-22)

The July decision below records the original design. Its client inventory and
migration plan are historical. In #1497 (`92a67d5e8`) the frontend removed
`WebSocketManager`, `realtimeWebSocketService.ts`, `useRealtimeProcessing` and
their consumers. [Document processing](../../frontend/src/services/README.md#websocket-auth)
now polls for status. Agent chat still streams over SSE.

The monitoring components were removed in #2452. With no monitoring UI or
route left to consume the feed, #2611 removes `monitoringWebsocketService.ts`,
`stores/monitoringStore.ts`, `types/monitoring.ts` and the store test.
There is no replacement monitoring subscription or Query cache.

The analytics cleanup in #2561 removes the unused `/ws/analytics` client
and its `stores/analytics/` chain. The separate
[`useRealTimeMetrics` hook](../../frontend/src/hooks/useAnalytics.ts)
still opens `/analytics/metrics`. It writes incoming metrics with
`setQueryData` to the same `['real-time-metrics']` TanStack Query entry
that polling updates. The top-level `stores/analyticsStore.ts` holds UI state.

## Historical context (July 2026)

The `frontend/src/services/` layer accumulated several overlapping WebSocket
implementations. Two of them — `enhancedWebSocket.ts` (`EnhancedWebSocketService`)
and `websocket-client.ts` (`WebSocketClient`) — had **zero non-test production
importers** and no tests. Their own file headers already pointed callers
elsewhere, and the services `README.md` mislabelled `websocket-client.ts` as
"used by monitoring and diagnostics" when monitoring then ran on its own
`MonitoringWebSocketClient` (`monitoringWebsocketService.ts`). Both dead files
were deleted in the C8 remediation PR.

## Original rule (July 2026)

1. **One WebSocket client stack.** New realtime push features go through the
   canonical client, not a new bespoke socket wrapper. Do not add another
   `*WebSocket*` service module for a use case an existing client already covers.

2. **Canonical client = `@/services/websocket` (`WebSocketManager`).** This is
   the client the **live document / processing flows actually use**, via the
   `useWebSocket` hook (`@/hooks/useWebSocket.ts`) and its
   `useDocumentProcessingUpdates` helper — consumed by document upload
   (`hooks/upload/useDocumentUpload.ts`), the processing dashboard, and the
   realtime metrics cards. The `RealtimeProcessingProvider`
   (`components/realtime/RealtimeProcessingProvider.tsx`) constructs the
   `WebSocketManager` from the authenticated Supabase session token +
   `organization_id`, and the `useWebSocket` hook resolves that shared instance
   (`getWebSocketManager()`). Authentication uses the `Sec-WebSocket-Protocol`
   header (`['auth', token]`), never a URL query param.

3. **Topic subscription, not per-connection sockets.** Consumers subscribe to
   typed event topics (e.g. document-processing updates, query-status updates)
   on the shared connection and unsubscribe on unmount. Do not open a fresh
   socket per component or per topic.

4. **REST polling is a fallback only.** Prefer the WebSocket push path for
   realtime state. Fall back to REST polling (e.g. document status polling in
   `documentService.ts`) only when a socket is unavailable or the flow is not
   latency-sensitive.

5. **Agent chat is SSE, not WebSocket.** The LangGraph agent flow streams over
   Server-Sent Events (`agentChatService.ts` / `streamingService.ts`,
   `POST /api/v1/agent/stream`). It is intentionally outside the WebSocket
   stack; do not migrate it onto a socket client.

## Specialised clients at the time of the decision

Both of these services had importers in July. Both have since been removed.

- `monitoringWebsocketService.ts` — admin monitoring feed (`MonitoringWebSocketClient`).
- `realtimeWebSocketService.ts` — workspace realtime service (`useRealtimeProcessing`, `ConnectionManager`).

## Convergence history

- **Prior C8 remediation** — deleted `enhancedWebSocket.ts` and
  `websocket-client.ts` (zero importers, no tests).
- **Phase 1 (2026-07-12)** — deleted two more fully-dead parallel stacks, each
  with zero live (non-excluded) importers and no tests. Both were already
  quarantined in the tsconfig `exclude` list:
  - `realtime-websocket-service.ts` — its only consumer was `store/realtime-store.ts`,
    whose only consumer was the unmounted duplicate
    `app/components/realtime/RealtimeStatusDashboard.tsx`. All three removed.
    The separate `realtimeWebSocketService.ts` remained until #1497.
    This corrected an earlier inaccuracy in this doc, which had listed
    `realtime-websocket-service.ts` under "leave as-is (real importers)" — it had
    none.
  - `websocketService.ts` — an already-`@deprecated` standalone graph-updates
    socket that never touched `WebSocketManager`; its only consumer was the
    unmounted `components/graph/GraphWebSocketProvider.tsx`. Both removed.
