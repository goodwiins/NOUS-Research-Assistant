import { create } from 'zustand';
import { immer } from 'zustand/middleware/immer';
import { toolLabel } from '@/components/context-rail/toolLabels';
import { getAppQueryClient } from '@/lib/query-client';
import { reconcileThreadCopies } from '@/store/chat-store';
import type {
  AgentErrorCategory,
  AgentExecuteRequest,
  AgentStreamCallbacks,
} from '@/services/agentChatService';
import type {
  AgentChatState,
  AgentChatActions,
  AgentMessage,
  AgentThread,
  PageContext,
  ToolExecution,
} from '@/types/agent-chat';
import { PROJECT_MUTATING_TOOLS } from '@/lib/agent-tools';

// Callbacks that fire without the backend having accepted the run: auth
// retries happen before the request lands, and onError covers HTTP-level
// rejections that never created a run.
const NON_ACCEPTANCE_CALLBACKS = new Set<string>([
  'onError',
  'onAuthRefreshAttempt',
  'onAuthRefreshSuccess',
  'onConnectionLost',
]);
// Frames the backend sends as soon as it accepts a run, before any token.
const ACCEPTANCE_FRAME_CALLBACKS = [
  'onRunId',
  'onStreamId',
  'onSeq',
  'onStatus',
  'onHeartbeat',
] as const;

/**
 * A4-AG3: wrap stream callbacks so `onAccepted` fires on the first frame
 * the backend sent for this run. Once a run is accepted, a dropped SSE
 * transport must not start a second durable run from the same payload.
 * The backend treats the hang-up as a stop (streaming.py
 * cancel_current_stream) and persists the partial answer with
 * stopped=True, so the turn is settled, not still running; re-running it
 * would duplicate the turn.
 */
export function trackStreamAcceptance(
  callbacks: AgentStreamCallbacks,
  onAccepted: () => void
): AgentStreamCallbacks {
  const wrapped: Record<string, unknown> = { ...callbacks };
  for (const key of ACCEPTANCE_FRAME_CALLBACKS) {
    if (typeof wrapped[key] !== 'function') wrapped[key] = () => {};
  }
  for (const [key, value] of Object.entries(wrapped)) {
    if (typeof value !== 'function' || NON_ACCEPTANCE_CALLBACKS.has(key)) {
      continue;
    }
    const fn = value as (...args: unknown[]) => unknown;
    wrapped[key] = (...args: unknown[]) => {
      onAccepted();
      return fn(...args);
    };
  }
  return wrapped as AgentStreamCallbacks;
}

export const STREAM_INTERRUPTED_NOTE =
  'Connection lost — this answer stopped partway. Send your message again to retry.';

/**
 * Consecutive failed status polls a durable loop tolerates before it gives
 * up. One dropped request used to end a ten-minute poll as an error even
 * though the run was still going (GOO-666 FL2D-2).
 */
export const MAX_DURABLE_POLL_FAILURES = 3;

/** Thrown inside confirmAction to route a durable confirmation past SSE. */
class SkipStreamConfirm extends Error {}

/**
 * A tokenless durable card was clicked while its run is still awaiting a
 * confirmation but has not published the wait token yet.
 */
class DurableTokenPending extends Error {}

/** The re-read hit a network error or a 5xx, which may clear on retry. */
class DurableReadUnavailable extends Error {}

/** The user stopped or switched threads while the card's run was re-read. */
class DurableReadAborted extends Error {}

/**
 * The run is no longer awaiting this card: it was already answered, or the
 * run moved past the step without a new confirmation.
 */
class DurableConfirmationMovedOn extends Error {}

/** The re-read got a 404 or 403: the run is gone or not this user's. */
class DurableConfirmationGone extends Error {}

/** The re-read failed in a way that is neither terminal nor transient. */
class DurableConfirmationCheckFailed extends Error {}

/** completeDurableConfirmation rejected, so the decision was not delivered. */
class DurableConfirmationSendFailed extends Error {}

const isNonEmptyString = (value: unknown): value is string =>
  typeof value === 'string' && value !== '';

/**
 * The card no longer matches what its run is asking, so it must not approve
 * anything. Causes: the run parked a confirmation with a different approval id
 * (GOO-748 F1: an earlier click went through, its response was lost, and the
 * run moved on to a new step); the card's or the run's approval id is missing
 * or empty, so neither identifies the step (GOO-758); or a tokenless run has
 * already parked a different step (GOO-800). A run that is no longer awaiting
 * any confirmation is DurableConfirmationMovedOn instead.
 */
class DurableConfirmationChanged extends Error {}

/** Shown in place of a stale durable card whose run asks something new. */
export const DURABLE_CONFIRMATION_CHANGED_NOTICE =
  'This step has changed since it was shown. Reload the chat to review the new request.';

/** Shown on a restored durable card whose wait token has not landed yet. */
export const DURABLE_TOKEN_PENDING_NOTICE =
  'Still preparing this step — try again in a moment.';

/** Shown in place of a durable card whose run is gone or not readable. */
export const DURABLE_CONFIRMATION_GONE_NOTICE =
  'This confirmation is no longer available.';

/**
 * Shown in place of a durable card whose run is no longer awaiting it: the
 * step was already answered (perhaps in another tab) or the run moved on.
 */
export const DURABLE_CONFIRMATION_MOVED_ON_NOTICE =
  'This step was already answered or has moved on. Reload the chat to see the latest.';

/** Shown on a restored durable card whose run could not be reached. */
export const DURABLE_CONFIRMATION_UNREACHABLE_NOTICE =
  "Couldn't reach the server. Try again in a moment.";

/** Shown on a restored durable card whose run could not be checked. */
export const DURABLE_CONFIRMATION_CHECK_FAILED_NOTICE =
  "Couldn't check this step. Try again, or reload the chat.";

/** Shown on a restored durable card whose decision could not be sent. */
export const DURABLE_CONFIRMATION_SEND_FAILED_NOTICE =
  "Your answer couldn't be sent. Try again.";

/**
 * Trigger.dev run statuses that end a run without a successful completion.
 * A run in any of these never changes again, so a durable-run poll must stop.
 */
const DURABLE_RUN_FAILURE_STATUSES = new Set([
  'CANCELED',
  'FAILED',
  'CRASHED',
  'INTERRUPTED',
  'SYSTEM_FAILURE',
  'EXPIRED',
  'TIMED_OUT',
]);

/**
 * Classify a polled Trigger.dev run status. `null` means the run can still
 * change, so keep polling. The pollers used to hand-list COMPLETED-with-output,
 * FAILED and CRASHED, and spun for the full ten-minute budget on a canceled,
 * timed-out or expired run, or one that completed with no output (GOO-601).
 */
export function durableRunOutcome(
  status: string | null | undefined
): 'completed' | 'failed' | null {
  if (status === 'COMPLETED') return 'completed';
  if (status && DURABLE_RUN_FAILURE_STATUSES.has(status)) return 'failed';
  return null;
}

function durableRunFailureMessage(
  run: { status: string; error: unknown },
  fallback: string
): string {
  if (typeof run.error === 'string' && run.error) return run.error;
  if (run.status === 'CANCELED') return 'This request was cancelled.';
  return fallback;
}

/**
 * The text for a durable run Trigger.dev reports as COMPLETED. The task's
 * output wraps the backend job: `result.message` is an AgentMessage object
 * ({role, content}), not a string, and a backend failure, timeout or missing
 * job still ends the Trigger run as COMPLETED with output.status set to
 * 'failed', 'timeout' or 'not_found'.
 */
function durableCompletedRunText(output: unknown): {
  content: string;
  isError: boolean;
} {
  const out = (output ?? {}) as Record<string, unknown>;
  const result = (out.result ?? {}) as Record<string, unknown>;
  if (typeof out.status === 'string' && out.status !== 'completed') {
    return {
      content: isNonEmptyString(result.error) ? result.error : 'Action failed.',
      isError: true,
    };
  }
  const message = result.message;
  if (isNonEmptyString(message)) return { content: message, isError: false };
  const messageContent = (message as { content?: unknown } | null | undefined)
    ?.content;
  if (isNonEmptyString(messageContent)) {
    return { content: messageContent, isError: false };
  }
  return { content: 'Done', isError: false };
}

/** The message shown on a confirmation card that confirmAction restored. */
function restoredCardNotice(error: unknown): string {
  if (error instanceof DurableTokenPending) {
    return DURABLE_TOKEN_PENDING_NOTICE;
  }
  if (error instanceof DurableReadUnavailable) {
    return DURABLE_CONFIRMATION_UNREACHABLE_NOTICE;
  }
  if (error instanceof DurableConfirmationCheckFailed) {
    return DURABLE_CONFIRMATION_CHECK_FAILED_NOTICE;
  }
  if (error instanceof DurableConfirmationSendFailed) {
    return DURABLE_CONFIRMATION_SEND_FAILED_NOTICE;
  }
  return 'Waiting for your confirmation...';
}

const DEFAULT_PAGE_CONTEXT: PageContext = {
  type: 'unknown',
  label: 'Dashboard',
};

export function projectIdFromToolResult(result: unknown): string | undefined {
  try {
    const parsed: unknown =
      typeof result === 'string' ? JSON.parse(result) : result;
    if (!parsed || typeof parsed !== 'object') return undefined;
    const projectId = (parsed as Record<string, unknown>).project_id;
    return typeof projectId === 'string' && projectId ? projectId : undefined;
  } catch {
    return undefined;
  }
}

// Dual-cache reconciliation (docs/engineering/frontend.md, "Legacy
// server-state stores"): project-mutating agent tools bump
// projectDataVersion so the project page refetches its projectStore copy —
// but the context rail's Query copy (['project', id, …], 5-min staleTime)
// also needs invalidating. The /chat SSE path does this in useChatStreaming;
// this covers the global widget's own streaming paths. Same key scoping:
// narrow to the bound project when known, broad ['project'] otherwise.
function invalidateProjectQueries(projectId?: string): void {
  void getAppQueryClient()?.invalidateQueries({
    queryKey: projectId ? ['project', projectId] : ['project'],
  });
}

// Each thread load owns a monotonically increasing token. A late response must
// never replace the transcript selected after it started.
// Bumped whenever the transcript is wiped (clearMessages/newThread).
// confirmAction captures it and refuses to restore its card if the wipe
// happened while its stream was in flight — the abort path would otherwise
// re-insert a confirmation into a thread the user just cleared.
let transcriptEpoch = 0;

// Monotonic suffix for tool-execution ids: `Date.now()` alone collides for
// tools that start within the same millisecond, which duplicates React keys.
let toolExecutionSeq = 0;

let threadLoadEpoch = 0;

// Identity for the in-flight thread-list fetch. Module scope, unique token
// objects (not a counter) — mirrors pipelineStore.ts's pipelineRequestToken.
// There's only one thread list, so a single global token is enough to let a
// slower, superseded loadThreads() call detect it lost the race and drop its
// response instead of overwriting a newer one.
let loadThreadsToken: object | null = null;

interface AgentChatStore extends AgentChatState, AgentChatActions {
  /**
   * Internal: single ownership slot shared by sendMessage AND confirmAction —
   * whoever holds the live generation's controller owns the streaming state.
   * Invariant: every callback that writes shared state re-checks ownership
   * via a captured-identity closure (isCurrentGeneration) before writing;
   * every supersession path (stopGeneration/selectThread/newThread/confirm
   * takeover) aborts the old controller BEFORE reassigning this slot.
   */
  _abortController: AbortController | null;
  reset: () => void;
}

/**
 * Settle a message that a terminated generation left mid-flight: stop its
 * streaming cursor and fail any tool execution still marked 'running'. Error,
 * stop and supersede paths all used to leave both spinning forever.
 */
function settleStreamingMessage(
  message: AgentMessage,
  options: {
    fallbackContent?: string;
    toolStatus?: 'failed' | 'cancelled';
  } = {}
): void {
  message.isStreaming = false;
  const toolStatus = options.toolStatus ?? 'failed';
  for (const execution of message.toolExecutions ?? []) {
    if (execution.status === 'running') execution.status = toolStatus;
  }
  if (!message.content && options.fallbackContent) {
    message.content = options.fallbackContent;
  }
}

function toolResultStatus(
  result: unknown,
  transportStatus: string | undefined,
  isError = false
): ToolExecution['status'] {
  if (isError) return 'failed';
  let payload = result;
  if (typeof result === 'string') {
    try {
      payload = JSON.parse(result);
    } catch {
      payload = undefined;
    }
  }
  const payloadStatus =
    payload && typeof payload === 'object' && 'status' in payload
      ? String((payload as { status?: unknown }).status ?? '').toLowerCase()
      : '';
  if (['failed', 'error'].includes(payloadStatus)) return 'failed';
  if (payloadStatus === 'cancelled') return 'cancelled';
  if (['completed', 'complete', 'success', 'succeeded'].includes(payloadStatus))
    return 'completed';
  if (
    [
      'pending',
      'running',
      'analyzing',
      'generating',
      'citing',
      'reviewing',
      'finalizing',
    ].includes(payloadStatus)
  )
    return 'pending';
  const raw = String(transportStatus ?? '').toLowerCase();
  if (raw === 'failed' || raw === 'error') return 'failed';
  if (raw === 'cancelled') return 'cancelled';
  if (raw === 'pending' || raw === 'running') return 'pending';
  return 'completed';
}

const initialState: AgentChatState = {
  uiMode: 'closed',
  activeThreadId: null,
  threads: [],
  messages: [],
  isStreaming: false,
  inputValue: '',
  hasUnread: false,
  pageContext: DEFAULT_PAGE_CONTEXT,
  isLoadingThreads: false,
  threadsError: null,
  messagesError: null,
  isLoadingMessages: false,
  pendingConfirmations: {},
  isConfirming: false,
  projectDataVersion: 0,
  currentPlan: null,
};

export const useAgentChatStore = create<AgentChatStore>()(
  immer((set, get) => ({
    ...initialState,
    _abortController: null,

    // UI
    openPanel: () =>
      set((state) => {
        state.uiMode = 'panel';
        state.hasUnread = false;
      }),

    openSidebar: () =>
      set((state) => {
        state.uiMode = 'sidebar';
        state.hasUnread = false;
      }),

    close: () =>
      set((state) => {
        state.uiMode = 'closed';
      }),

    toggle: () =>
      set((state) => {
        if (state.uiMode === 'closed') {
          state.uiMode = 'panel';
          state.hasUnread = false;
        } else {
          state.uiMode = 'closed';
        }
      }),

    // Input
    setInputValue: (value: string) =>
      set((state) => {
        state.inputValue = value;
      }),

    // Messages
    sendMessage: async () => {
      const { inputValue, isStreaming, pageContext, activeThreadId } = get();
      const trimmed = inputValue.trim();
      if (!trimmed || isStreaming) return;

      // Create AbortController for this generation
      const abortController = new AbortController();

      // Create user message and update state
      const userMessage: AgentMessage = {
        id: `msg-${Date.now()}`,
        role: 'user',
        content: trimmed,
        timestamp: new Date(),
      };

      set((state) => {
        state.messages.push(userMessage);
        state.inputValue = '';
        state.isStreaming = true;
        (state as unknown as AgentChatStore)._abortController = abortController;
      });

      // Declared outside the try so the outer catch can settle the placeholder
      // it left behind (round-3 M8).
      const placeholderId = `msg-${Date.now()}-assistant`;

      try {
        const { agentChatService } =
          await import('@/services/agentChatService');
        if (abortController.signal.aborted) return;
        let didMutateProjectData = false;
        let mutatedProjectId: string | undefined;

        // Build messages array for the API (only user/assistant roles).
        // A4-AG3: the new turn carries a client_message_id so the backend
        // dedupes transport retries of this exact submission (the Trigger
        // task retries its POST /execute; /stream and /execute both key
        // their idempotency on it).
        const clientMessageId = crypto.randomUUID();
        const apiMessages: AgentExecuteRequest['messages'] =
          get().messages.flatMap((message) =>
            message.role === 'user' || message.role === 'assistant'
              ? [
                  message.id === userMessage.id
                    ? {
                        role: message.role,
                        content: message.content,
                        client_message_id: clientMessageId,
                      }
                    : { role: message.role, content: message.content },
                ]
              : []
          );

        const requestPayload = {
          messages: apiMessages,
          page_context: {
            type: pageContext.type,
            project_id: pageContext.projectId,
            project_name: pageContext.projectName,
            label: pageContext.label,
            metadata: pageContext.metadata,
          },
          thread_id: activeThreadId ?? undefined,
        };

        // Step 2: Add a streaming placeholder message
        // Try SSE streaming first, fall back to polling
        let useStreaming = true;
        // R4-L19: the backend parks the run awaiting confirmation the
        // moment it emits this frame — a disconnect afterwards must not
        // re-run the turn via the durable fallback below, since that would
        // double-execute whatever tool the user is about to confirm. Set
        // regardless of isCurrentGeneration: the run is parked server-side
        // either way. Declared outside the inner try so the catch (a
        // sibling block, not a child of try) can still see it.
        let sawConfirmationFrame = false;
        // A4-AG3: set by the first backend frame of this run. After it, the
        // run exists server-side and a durable fallback would execute the
        // same turn a second time (a separate idempotency namespace).
        let sseAccepted = false;
        const streamMessage = (
          payload: AgentExecuteRequest,
          callbacks: AgentStreamCallbacks,
          signal: AbortSignal
        ): Promise<void> =>
          agentChatService.streamMessage(
            payload,
            trackStreamAcceptance(callbacks, () => {
              sseAccepted = true;
            }),
            signal
          );
        if (useStreaming) {
          set((state) => {
            state.messages.push({
              id: placeholderId,
              role: 'assistant',
              content: '',
              timestamp: new Date(),
              isStreaming: true,
            });
          });

          try {
            let streamedContent = '';
            // Ownership check for EVERY stream callback: a superseded or
            // already-completed generation (stopGeneration, thread switch,
            // its own onDone releasing the slot) must not have late events
            // mutate state a newer generation now owns. Identity subsumes
            // the old signal.aborted check — a normally-completed stream
            // never aborts its own signal, so a trailing token frame after
            // onDone slipped past the abort flag.
            const isCurrentGeneration = (): boolean =>
              (get() as unknown as AgentChatStore)._abortController ===
              abortController;
            await streamMessage(
              requestPayload,
              {
                onTrace: (threadId: string) => {
                  if (!isCurrentGeneration()) return;
                  const startedThread = !get().activeThreadId;
                  set((state) => {
                    if (!state.activeThreadId) state.activeThreadId = threadId;
                  });
                  // A send that started a new thread: chat-store's thread
                  // search must see it.
                  if (startedThread) reconcileThreadCopies({ type: 'created' });
                },
                onToken: (content: string) => {
                  if (!isCurrentGeneration()) return;
                  streamedContent += content;
                  set((state) => {
                    const idx = state.messages.findIndex(
                      (m) => m.id === placeholderId
                    );
                    if (idx !== -1) {
                      state.messages[idx].content = streamedContent;
                    }
                  });
                },
                onToolStart: (tool: string) => {
                  if (!isCurrentGeneration()) return;
                  set((state) => {
                    const idx = state.messages.findIndex(
                      (m) => m.id === placeholderId
                    );
                    if (idx !== -1) {
                      const existing = state.messages[idx].toolExecutions || [];
                      existing.push({
                        id: `te-${Date.now()}-${(toolExecutionSeq += 1)}`,
                        toolName: tool,
                        toolDisplayName: toolLabel(tool),
                        args: {},
                        status: 'running',
                      });
                      state.messages[idx].toolExecutions = existing;
                    }
                  });
                },
                onToolEnd: (tool: string, result: string, isError = false) => {
                  if (!isCurrentGeneration()) return;
                  set((state) => {
                    const idx = state.messages.findIndex(
                      (m) => m.id === placeholderId
                    );
                    if (idx !== -1) {
                      const execs = state.messages[idx].toolExecutions || [];
                      // Settle the newest still-running execution of this tool;
                      // falling back to the newest one at all keeps parallel
                      // same-tool calls from being dropped entirely.
                      const runningIdx = [...execs]
                        .reverse()
                        .findIndex(
                          (te) =>
                            te.toolName === tool && te.status === 'running'
                        );
                      const teIdx =
                        runningIdx !== -1
                          ? runningIdx
                          : [...execs]
                              .reverse()
                              .findIndex((te) => te.toolName === tool);
                      if (teIdx !== -1) {
                        const actualIdx = execs.length - 1 - teIdx;
                        // The service forwards the frame's is_error flag; a failed
                        // tool must not render as a completed one.
                        execs[actualIdx].status = toolResultStatus(
                          result,
                          undefined,
                          isError
                        );
                        if (isError) execs[actualIdx].error = result;
                        try {
                          execs[actualIdx].result = JSON.parse(result);
                        } catch {
                          execs[actualIdx].result = result;
                        }
                      }
                    }
                  });
                  const completed =
                    toolResultStatus(result, undefined, isError) ===
                    'completed';
                  if (PROJECT_MUTATING_TOOLS.has(tool) && completed) {
                    didMutateProjectData = true;
                    if (!isError && tool === 'revise_draft') {
                      mutatedProjectId =
                        projectIdFromToolResult(result) ?? mutatedProjectId;
                    }
                  }
                },
                // The event's second argument (the planner's rationale) is
                // deliberately ignored: the global sidebar renders plans as a
                // compact progress tracker, and this store doesn't rehydrate
                // plan provenance on reload (loadThreadMessages drops `plan`
                // too), so live-only reasoning would vanish on thread switch.
                // /chat is the surface that shows it. Thread it through
                // (AgentMessage field + both renderers) if this surface
                // should ever match.
                onPlan: (steps: Array<Record<string, unknown>>) => {
                  if (!isCurrentGeneration()) return;
                  set((state) => {
                    const plan = steps.map((s) => ({
                      step: (s.step as number) ?? 0,
                      description: (s.description as string) ?? '',
                      tool: (s.tool as string) ?? '',
                      args_hint: (s.args_hint as Record<string, unknown>) ?? {},
                      depends_on: (s.depends_on as number[]) ?? [],
                    }));
                    state.currentPlan = plan;
                    const idx = state.messages.findIndex(
                      (m) => m.id === placeholderId
                    );
                    if (idx !== -1) {
                      state.messages[idx].plan = plan;
                    }
                  });
                },
                onRagContext: (contexts: Array<Record<string, unknown>>) => {
                  if (!isCurrentGeneration()) return;
                  set((state) => {
                    const idx = state.messages.findIndex(
                      (m) => m.id === placeholderId
                    );
                    if (idx !== -1) {
                      state.messages[idx].citations = contexts.map((ctx) => ({
                        documentId:
                          (ctx.document_id as string | undefined) ?? '',
                        documentTitle:
                          (ctx.title as string | undefined) ?? 'Source',
                        snippet: ctx.content as string | undefined,
                        score: ctx.score as number | undefined,
                      }));
                    }
                  });
                },
                onReflection: (_passed, _issues, _round, revising) => {
                  if (!isCurrentGeneration()) return;
                  if (!revising) return;
                  streamedContent = '';
                  set((state) => {
                    const idx = state.messages.findIndex(
                      (m) => m.id === placeholderId
                    );
                    if (idx !== -1) {
                      state.messages[idx].content = '';
                      // Citations/plan/toolExecutions are deliberately KEPT:
                      // reflection routes straight back to the LLM without
                      // re-running retrieval or tools, so those frames are
                      // never re-emitted and the same provenance backs the
                      // revised answer (matches the persisted row on reload).
                    }
                  });
                },
                onConfirmation: (
                  threadId: string,
                  confirmation: Record<string, unknown>
                ) => {
                  sawConfirmationFrame = true;
                  if (!isCurrentGeneration()) {
                    // A parked HITL confirmation from a superseded generation
                    // is silently unrecoverable — the card never renders and
                    // the next turn wipes it. Log so the drop is observable
                    // (audit finding A, trace 019ff314-c29c) while keeping
                    // the guard, which prevents cross-thread corruption
                    // (PR #1223).
                    console.warn(
                      '[agentChatStore] dropped SSE confirmation: generation superseded',
                      { threadId }
                    );
                    return;
                  }
                  set((state) => {
                    const idx = state.messages.findIndex(
                      (m) => m.id === placeholderId
                    );
                    if (idx !== -1) {
                      state.messages[idx].isStreaming = false;
                      state.messages[idx].content =
                        'Waiting for your confirmation...';
                    }
                    state.pendingConfirmations[threadId] = {
                      threadId,
                      assistantMessageId: placeholderId,
                      jobId: threadId, // thread_id used as job identifier for SSE
                      origin: 'sse',
                      approvalId: String(confirmation.approval_id ?? ''),
                      tools:
                        (confirmation.tools as Array<{
                          name: string;
                          args: Record<string, unknown>;
                        }>) || [],
                      message:
                        (confirmation.message as string) ||
                        'The agent wants to perform an action. Please confirm.',
                    };
                    state.isStreaming = false;
                    (state as unknown as AgentChatStore)._abortController =
                      null;
                  });
                },
                onDone: () => {
                  if (!isCurrentGeneration()) return;
                  set((state) => {
                    const idx = state.messages.findIndex(
                      (m) => m.id === placeholderId
                    );
                    if (idx !== -1) {
                      settleStreamingMessage(state.messages[idx]);
                      if (didMutateProjectData) {
                        state.projectDataVersion += 1;
                      }
                    }
                    state.isStreaming = false;
                    state.currentPlan = null;
                    (state as unknown as AgentChatStore)._abortController =
                      null;
                  });
                  if (didMutateProjectData) {
                    invalidateProjectQueries(
                      mutatedProjectId ?? pageContext.projectId
                    );
                  }
                  // Read the panel state NOW, not at send time: closing the
                  // panel mid-answer used to leave the unread badge unset.
                  if (get().uiMode === 'closed') {
                    set((state) => {
                      state.hasUnread = true;
                    });
                  }
                },
                onError: (error: string) => {
                  if (!isCurrentGeneration()) return;
                  set((state) => {
                    const idx = state.messages.findIndex(
                      (m) => m.id === placeholderId
                    );
                    if (idx !== -1) {
                      state.messages[idx].content =
                        streamedContent || error || 'An error occurred.';
                      state.messages[idx].isError = !streamedContent;
                      settleStreamingMessage(state.messages[idx]);
                    }
                    if (didMutateProjectData) {
                      state.projectDataVersion += 1;
                    }
                    state.isStreaming = false;
                    // A dead turn's plan is not the next turn's plan, and the
                    // controller slot must be released or stopGeneration ends
                    // up aborting an already-finished stream.
                    state.currentPlan = null;
                    (state as unknown as AgentChatStore)._abortController =
                      null;
                  });
                  if (didMutateProjectData) {
                    invalidateProjectQueries(
                      mutatedProjectId ?? pageContext.projectId
                    );
                  }
                },
              },
              abortController.signal
            );
            return; // SSE streaming succeeded
          } catch {
            if (abortController.signal.aborted) return;
            // R4-L19: the SSE transport died after the backend had already
            // parked this turn awaiting confirmation. The durable fallback
            // below re-runs the turn from the original request payload —
            // against a run that's sitting on a LangGraph interrupt, that
            // would execute the confirmed tool a second time once the user
            // approves. Settle the placeholder with a status note instead
            // of falling through. The pendingConfirmations card itself is
            // untouched here (onConfirmation already populated it) and stays
            // fully usable — confirming is a separate request from this
            // dead stream, not something this disconnect invalidates.
            if (sawConfirmationFrame || sseAccepted) {
              // Mirrors the outer catches' supersede guard (:701, :1275): a
              // stopGeneration/thread-switch that already aborted this
              // generation has its own reset in flight — don't clobber
              // whatever owns isStreaming/currentPlan/_abortController now.
              if (abortController.signal.aborted) return;
              set((state) => {
                const idx = state.messages.findIndex(
                  (m) => m.id === placeholderId
                );
                if (idx !== -1) {
                  const partial = state.messages[idx].content;
                  state.messages[idx].content = sawConfirmationFrame
                    ? 'Connection interrupted — your confirmation is still pending below.'
                    : `${partial ? `${partial}\n\n` : ''}${STREAM_INTERRUPTED_NOTE}`;
                  settleStreamingMessage(state.messages[idx]);
                }
                // Parity with the sibling onError path above: tool calls run
                // before the confirmation frame may have already mutated
                // project data.
                if (didMutateProjectData) {
                  state.projectDataVersion += 1;
                }
                state.isStreaming = false;
                state.currentPlan = null;
                (state as unknown as AgentChatStore)._abortController = null;
              });
              if (didMutateProjectData) {
                invalidateProjectQueries(
                  mutatedProjectId ?? pageContext.projectId
                );
              }
              return;
            }
            // SSE failed — fall back to polling below
            // Remove the placeholder if it's still empty
            const msgs = get().messages;
            const placeholder = msgs.find((m) => m.id === placeholderId);
            if (placeholder && !placeholder.content) {
              set((state) => {
                state.messages = state.messages.filter(
                  (m) => m.id !== placeholderId
                );
              });
            }
            useStreaming = false;
          }
        }

        // Durable Trigger.dev fallback
        const { runId } =
          await agentChatService.startDurableRun(requestPayload);
        if (abortController.signal.aborted) return;
        set((state) => {
          // The SSE attempt may have streamed tokens before throwing, in which
          // case its placeholder is still in the list. Pushing a second
          // message with the same id duplicated the React key, sent polling
          // updates into the first (partial) bubble and left the second one
          // streaming forever — reuse the existing bubble instead.
          const existingIdx = state.messages.findIndex(
            (m) => m.id === placeholderId
          );
          if (existingIdx !== -1) {
            state.messages[existingIdx].content = '';
            state.messages[existingIdx].isStreaming = true;
            state.messages[existingIdx].isError = false;
            // The abandoned SSE attempt may have produced citations, a plan
            // and tool executions. The durable answer replaces the text only,
            // so leaving them attached showed the new answer with the old
            // attempt's sources and permanently 'running' tools.
            state.messages[existingIdx].citations = undefined;
            state.messages[existingIdx].plan = undefined;
            state.messages[existingIdx].toolExecutions = undefined;
            return;
          }
          state.messages.push({
            id: placeholderId,
            role: 'assistant',
            content: '',
            timestamp: new Date(),
            isStreaming: true,
          });
        });

        const MAX_POLLS = 200;
        const POLL_INTERVAL_MS = 3000;

        // src/trigger/agent/execute-agent.ts (repo root — the Trigger.dev
        // task this poll actually observes) publishes metadata.status =
        // 'awaiting_confirmation' synchronously and only sets waitTokenId
        // after awaiting wait.createToken() — a real, short async race
        // window where this poll can land on a tokenless snapshot. Every
        // run reaching this task DOES eventually get a token (deterministic
        // in that file), so surfacing the tokenless snapshot as-is would be
        // permanent and unresumable: confirmAction has no token to complete
        // and this loop never re-polls once it returns. Tolerate a couple
        // of extra ticks for the token to land; only surface tokenless as a
        // fail-safe if it still hasn't shown up after that (never silently
        // drop a parked confirmation — the original bug, audit finding A,
        // trace 019ff314-c29c).
        const MAX_TOKENLESS_TICKS = 2;
        let tokenlessTicks = 0;
        let pollFailures = 0;

        for (let i = 0; i < MAX_POLLS; i++) {
          if (abortController.signal.aborted) return;
          await new Promise((r) => setTimeout(r, POLL_INTERVAL_MS));
          if (abortController.signal.aborted) return;

          let run: Awaited<
            ReturnType<typeof agentChatService.getDurableRunStatus>
          >;
          try {
            run = await agentChatService.getDurableRunStatus(runId);
            pollFailures = 0;
          } catch {
            if (abortController.signal.aborted) return;
            pollFailures += 1;
            // Give up into the loop-end "may still be running" handling;
            // the run itself may well be fine.
            if (pollFailures >= MAX_DURABLE_POLL_FAILURES) break;
            continue;
          }
          if (abortController.signal.aborted) return;
          const meta = run.metadata ?? {};

          if (meta.status === 'awaiting_confirmation') {
            const hasToken = typeof meta.waitTokenId === 'string';
            if (!hasToken && tokenlessTicks < MAX_TOKENLESS_TICKS) {
              tokenlessTicks += 1;
              continue;
            }
            const ownerThreadId =
              requestPayload.thread_id ??
              (typeof meta.threadId === 'string' ? meta.threadId : undefined);
            if (!ownerThreadId) {
              throw new Error('Durable confirmation is missing its thread id');
            }
            set((state) => {
              state.activeThreadId ??= ownerThreadId;
              state.pendingConfirmations[ownerThreadId] = {
                threadId: ownerThreadId,
                assistantMessageId: placeholderId,
                jobId: runId,
                origin: 'durable',
                approvalId: String(
                  (meta.confirmation as Record<string, unknown>)?.approval_id ??
                    ''
                ),
                tools:
                  ((meta.confirmation as Record<string, unknown>)?.tools as
                    | Array<{ name: string; args: Record<string, unknown> }>
                    | undefined) ?? [],
                message:
                  ((meta.confirmation as Record<string, unknown>)
                    ?.message as string) ||
                  'The agent wants to perform an action. Please confirm.',
                ...(hasToken
                  ? { waitTokenId: meta.waitTokenId as string }
                  : {}),
              };
              const idx = state.messages.findIndex(
                (m) => m.id === placeholderId
              );
              if (idx !== -1) {
                state.messages[idx].isStreaming = false;
                state.messages[idx].content =
                  'Waiting for your confirmation...';
              }
              state.isStreaming = false;
            });
            return;
          }

          const outcome = durableRunOutcome(run.status);

          if (outcome === 'completed') {
            const settled = durableCompletedRunText(run.output);
            set((state) => {
              const idx = state.messages.findIndex(
                (m) => m.id === placeholderId
              );
              if (idx !== -1) {
                state.messages[idx].content = settled.content;
                state.messages[idx].isStreaming = false;
                if (settled.isError) state.messages[idx].isError = true;
              }
              state.isStreaming = false;
              (state as unknown as AgentChatStore)._abortController = null;
            });
            if (get().uiMode === 'closed') {
              set((state) => {
                state.hasUnread = true;
              });
            }
            return;
          }

          if (outcome === 'failed') {
            set((state) => {
              const idx = state.messages.findIndex(
                (m) => m.id === placeholderId
              );
              if (idx !== -1) {
                state.messages[idx] = {
                  id: placeholderId,
                  role: 'assistant',
                  content: durableRunFailureMessage(
                    run,
                    'Sorry, something went wrong. Please try again.'
                  ),
                  timestamp: new Date(),
                  isStreaming: false,
                  isError: true,
                };
              }
              state.isStreaming = false;
              (state as unknown as AgentChatStore)._abortController = null;
            });
            return;
          }
        }

        // Timeout
        set((state) => {
          const idx = state.messages.findIndex((m) => m.id === placeholderId);
          if (idx !== -1) {
            state.messages[idx] = {
              id: placeholderId,
              role: 'assistant',
              content:
                'The request timed out. The agent may still be processing — please try again shortly.',
              timestamp: new Date(),
              isStreaming: false,
              isError: true,
            };
          }
          state.isStreaming = false;
          (state as unknown as AgentChatStore)._abortController = null;
        });
      } catch (error) {
        // If aborted, don't add an error message
        if (abortController.signal.aborted) return;

        const errorMessage: AgentMessage = {
          id: `msg-${Date.now()}-error`,
          role: 'assistant',
          content: 'Sorry, something went wrong. Please try again.',
          timestamp: new Date(),
          isError: true,
        };

        set((state) => {
          // The durable path's placeholder is still streaming when
          // startDurableRun/getDurableRunStatus throws; without this it sat
          // next to the error bubble with a blinking cursor forever.
          const placeholderIdx = state.messages.findIndex(
            (m) => m.id === placeholderId
          );
          if (placeholderIdx !== -1) {
            if (!state.messages[placeholderIdx].content) {
              state.messages.splice(placeholderIdx, 1);
            } else {
              settleStreamingMessage(state.messages[placeholderIdx]);
            }
          }
          state.messages.push(errorMessage);
          state.isStreaming = false;
          state.currentPlan = null;
          (state as unknown as AgentChatStore)._abortController = null;
        });
      }
    },

    confirmAction: async (threadId: string, confirmed: boolean) => {
      const pendingConfirmation = get().pendingConfirmations[threadId];
      if (!pendingConfirmation) return;
      if (get().activeThreadId !== threadId) return;

      const jobId = pendingConfirmation.jobId;
      // Capture the durable wait token NOW: the set() below removes this
      // thread's pending confirmation, so re-reading it in the fallback
      // branch (after streamConfirm fails) would always be undefined —
      // silently skipping completeDurableConfirmation and mis-routing a
      // durable-run approval to the legacy /confirm endpoint, which fails and
      // leaves the run waiting on its token forever.
      const waitTokenId = pendingConfirmation.waitTokenId;

      // Single-ownership: confirmAction now shares the _abortController slot
      // with sendMessage. If one is somehow already in flight, supersede it
      // the same way stopGeneration would, then take ownership.
      const previousController = (get() as unknown as AgentChatStore)
        ._abortController;
      if (previousController) {
        previousController.abort();
        // The superseded turn's stream resolves silently (the service swallows
        // AbortError) and its onDone/onError are blocked by the identity
        // guard, so nothing else ever finishes its bubble. Drop an empty
        // placeholder and settle a partial one here instead of leaving a
        // blinking cursor behind forever.
        set((state) => {
          state.messages = state.messages.filter(
            (m) => !(m.isStreaming && !m.content)
          );
          for (const message of state.messages) {
            if (message.isStreaming) {
              settleStreamingMessage(message, { toolStatus: 'cancelled' });
            }
          }
        });
      }
      const abortController = new AbortController();

      // Capture identity ONCE, before any await: which thread and message
      // this confirmation belongs to. Every later callback must resolve
      // state via these captured values, never via "current last assistant
      // message" — the user can switch threads mid-confirm, and the newly
      // visible thread's last assistant message would then belong to a
      // different conversation entirely (cross-thread corruption).
      const confirmEpoch = transcriptEpoch;
      const confirmThreadId = pendingConfirmation.threadId;
      const targetMessageId = pendingConfirmation.assistantMessageId;
      // The thread-id clause is defense-in-depth: today every thread switch
      // also nulls _abortController synchronously, so the identity check
      // alone would catch it — kept in case controller-nulling and
      // thread-switch ever decouple.
      const isCurrentGeneration = (): boolean =>
        (get() as unknown as AgentChatStore)._abortController ===
          abortController && get().activeThreadId === confirmThreadId;

      set((state) => {
        state.isConfirming = true;
        state.isStreaming = true;
        (state as unknown as AgentChatStore)._abortController = abortController;
        // Update the waiting message to show streaming
        let idx = state.messages.findIndex((m) => m.id === targetMessageId);
        if (idx === -1) {
          state.messages.push({
            id: targetMessageId,
            role: 'assistant',
            content: '',
            timestamp: new Date(),
            isStreaming: true,
          });
          idx = state.messages.length - 1;
        }
        if (idx !== -1) {
          state.messages[idx].isStreaming = true;
          state.messages[idx].content = '';
        }
        delete state.pendingConfirmations[threadId];
      });

      try {
        const { agentChatService, isTerminalJobStatus } =
          await import('@/services/agentChatService');
        if (abortController.signal.aborted) return;

        // Try SSE streaming confirm first — except for a durable
        // (Trigger.dev) confirmation. Its jobId is a Trigger run id, which
        // the backend's /stream/confirm rejects with 422 (thread_id must be a
        // UUID); streamConfirm reports HTTP errors through onError rather
        // than throwing, so the catch below never ran and the durable branch
        // was unreachable (GOO-666 FL2D-1). Durable runs resume through
        // their Trigger wait token only.
        let streamedContent = '';
        let didMutateProjectData = false;
        let mutatedProjectId: string | undefined;
        const isDurable = pendingConfirmation.origin === 'durable';

        try {
          if (isDurable) throw new SkipStreamConfirm();
          await agentChatService.streamConfirm(
            {
              thread_id: jobId,
              confirmed,
              approval_id: pendingConfirmation.approvalId ?? '',
            },
            {
              onToken: (content: string) => {
                if (!isCurrentGeneration()) return;
                streamedContent += content;
                set((state) => {
                  const idx = state.messages.findIndex(
                    (m) => m.id === targetMessageId
                  );
                  if (idx !== -1) {
                    state.messages[idx].content = streamedContent;
                  }
                });
              },
              onToolStart: (tool: string) => {
                if (!isCurrentGeneration()) return;
                set((state) => {
                  const idx = state.messages.findIndex(
                    (m) => m.id === targetMessageId
                  );
                  if (idx !== -1) {
                    const existing = state.messages[idx].toolExecutions || [];
                    existing.push({
                      id: `te-${Date.now()}-${(toolExecutionSeq += 1)}`,
                      toolName: tool,
                      toolDisplayName: toolLabel(tool),
                      args: {},
                      status: 'running',
                    });
                    state.messages[idx].toolExecutions = existing;
                  }
                });
              },
              onToolEnd: (tool: string, result: string, isError = false) => {
                if (!isCurrentGeneration()) return;
                set((state) => {
                  const idx = state.messages.findIndex(
                    (m) => m.id === targetMessageId
                  );
                  if (idx !== -1) {
                    const execs = state.messages[idx].toolExecutions || [];
                    // Settle the newest still-running execution of this tool;
                    // falling back to the newest one at all keeps parallel
                    // same-tool calls from being dropped entirely.
                    const runningIdx = [...execs]
                      .reverse()
                      .findIndex(
                        (te) => te.toolName === tool && te.status === 'running'
                      );
                    const teIdx =
                      runningIdx !== -1
                        ? runningIdx
                        : [...execs]
                            .reverse()
                            .findIndex((te) => te.toolName === tool);
                    if (teIdx !== -1) {
                      const actualIdx = execs.length - 1 - teIdx;
                      // The service forwards the frame's is_error flag; a failed
                      // tool must not render as a completed one.
                      execs[actualIdx].status = toolResultStatus(
                        result,
                        undefined,
                        isError
                      );
                      if (isError) execs[actualIdx].error = result;
                      try {
                        execs[actualIdx].result = JSON.parse(result);
                      } catch {
                        execs[actualIdx].result = result;
                      }
                    }
                  }
                  const completed =
                    toolResultStatus(result, undefined, isError) ===
                    'completed';
                  if (PROJECT_MUTATING_TOOLS.has(tool) && completed) {
                    didMutateProjectData = true;
                    if (!isError && tool === 'revise_draft') {
                      mutatedProjectId =
                        projectIdFromToolResult(result) ?? mutatedProjectId;
                    }
                  }
                });
              },
              // Second argument (planner rationale) deliberately ignored —
              // same reasoning as the onPlan above.
              onPlan: (steps: Array<Record<string, unknown>>) => {
                if (!isCurrentGeneration()) return;
                set((state) => {
                  const plan = steps.map((s) => ({
                    step: (s.step as number) ?? 0,
                    description: (s.description as string) ?? '',
                    tool: (s.tool as string) ?? '',
                    args_hint: (s.args_hint as Record<string, unknown>) ?? {},
                    depends_on: (s.depends_on as number[]) ?? [],
                  }));
                  state.currentPlan = plan;
                  const idx = state.messages.findIndex(
                    (m) => m.id === targetMessageId
                  );
                  if (idx !== -1) {
                    state.messages[idx].plan = plan;
                  }
                });
              },
              onRagContext: (contexts: Array<Record<string, unknown>>) => {
                if (!isCurrentGeneration()) return;
                set((state) => {
                  const idx = state.messages.findIndex(
                    (m) => m.id === targetMessageId
                  );
                  if (idx !== -1) {
                    state.messages[idx].citations = contexts.map((ctx) => ({
                      documentId: (ctx.document_id as string | undefined) ?? '',
                      documentTitle:
                        (ctx.title as string | undefined) ?? 'Source',
                      snippet: ctx.content as string | undefined,
                      score: ctx.score as number | undefined,
                    }));
                  }
                });
              },
              onReflection: (_passed, _issues, _round, revising) => {
                if (!isCurrentGeneration()) return;
                if (!revising) return;
                streamedContent = '';
                set((state) => {
                  const idx = state.messages.findIndex(
                    (m) => m.id === targetMessageId
                  );
                  if (idx !== -1) {
                    state.messages[idx].content = '';
                    // Citations/plan/toolExecutions deliberately KEPT — see
                    // the cloud handler above: revision never re-emits them.
                  }
                });
              },
              onConfirmation: (
                threadId: string,
                confirmation: Record<string, unknown>
              ) => {
                // Nested confirmation (e.g. ingest confirmed → add needs confirm)
                if (!isCurrentGeneration()) {
                  console.warn(
                    '[agentChatStore] dropped nested SSE confirmation: generation superseded',
                    { threadId }
                  );
                  return;
                }
                set((state) => {
                  const idx = state.messages.findIndex(
                    (m) => m.id === targetMessageId
                  );
                  if (idx !== -1) {
                    state.messages[idx].isStreaming = false;
                    state.messages[idx].content =
                      'Waiting for your confirmation...';
                  }
                  state.pendingConfirmations[threadId] = {
                    threadId,
                    assistantMessageId: targetMessageId,
                    jobId: threadId,
                    origin: 'sse',
                    approvalId: String(confirmation.approval_id ?? ''),
                    tools:
                      (confirmation.tools as Array<{
                        name: string;
                        args: Record<string, unknown>;
                      }>) || [],
                    message:
                      (confirmation.message as string) ||
                      'The agent wants to perform an action. Please confirm.',
                  };
                  state.isStreaming = false;
                  state.isConfirming = false;
                  (state as unknown as AgentChatStore)._abortController = null;
                });
              },
              onDone: () => {
                if (!isCurrentGeneration()) return;
                set((state) => {
                  const idx = state.messages.findIndex(
                    (m) => m.id === targetMessageId
                  );
                  if (idx !== -1) {
                    settleStreamingMessage(state.messages[idx]);
                  }
                  state.isStreaming = false;
                  state.isConfirming = false;
                  state.currentPlan = null;
                  if (didMutateProjectData) {
                    state.projectDataVersion += 1;
                  }
                  (state as unknown as AgentChatStore)._abortController = null;
                });
                if (didMutateProjectData) {
                  invalidateProjectQueries(
                    mutatedProjectId ?? get().pageContext.projectId
                  );
                }
              },
              onError: (error: string, category?: AgentErrorCategory) => {
                if (!isCurrentGeneration()) return;
                // The run already finalized server-side (e.g. Stop cancelled
                // it while this confirmation was parked) — the checkpoint
                // this card resumes is gone, so re-arming it only sets up
                // the next Approve click to fail the same way forever
                // (R4-M26). backend/src/api/agent/streaming.py:2475 and
                // :2617 emit exactly this message with category "conflict"
                // when confirming a run that is no longer awaiting
                // confirmation; every OTHER conflict (e.g. "Confirmation
                // already in progress") means the run is still live, so
                // match the specific message, not the category alone.
                const runGone =
                  category === 'conflict' &&
                  /awaiting confirmation/i.test(error);
                set((state) => {
                  const idx = state.messages.findIndex(
                    (m) => m.id === targetMessageId
                  );
                  if (idx !== -1) {
                    // Don't show the raw regex-matched backend string —
                    // decouple the display copy from the string this branch
                    // matches on.
                    state.messages[idx].content = runGone
                      ? 'This confirmation is no longer active — the run was stopped.'
                      : streamedContent || error || 'Action failed.';
                    // settleStreamingMessage (not a bare isStreaming = false)
                    // so any running tool execution on this message settles
                    // too — the exact bug class this PR fixes elsewhere.
                    settleStreamingMessage(state.messages[idx]);
                  }
                  state.isStreaming = false;
                  state.isConfirming = false;
                  if (runGone) {
                    delete state.pendingConfirmations[threadId];
                  } else {
                    state.pendingConfirmations[threadId] = pendingConfirmation;
                  }
                  (state as unknown as AgentChatStore)._abortController = null;
                });
              },
            },
            abortController.signal
          );
          if (confirmEpoch !== transcriptEpoch) return;
          if (abortController.signal.aborted) {
            set((state) => {
              state.pendingConfirmations[threadId] ??= pendingConfirmation;
              const store = state as unknown as AgentChatStore;
              if (store._abortController !== abortController) return;
              state.isStreaming = false;
              state.isConfirming = false;
              store._abortController = null;
            });
          }
          return; // SSE confirm succeeded
        } catch {
          // SSE confirm failed — fall back to polling
        }

        if (abortController.signal.aborted || confirmEpoch !== transcriptEpoch)
          return;

        // Durable run or legacy polling fallback. A durable card reaches this
        // branch because SkipStreamConfirm skipped SSE above; waitTokenId was
        // captured up-front because the card is already gone from state.
        let resumeToken = waitTokenId;
        let staleCard = false;
        if (isDurable && !resumeToken) {
          // GOO-748: the card can show before its token lands (the send poll
          // stops waiting after a couple of tokenless ticks and never polls
          // again). Read the run once more; without a token the run would
          // sit on its 1-hour timeout, so never let the click fail silently.
          let run: Awaited<
            ReturnType<typeof agentChatService.getDurableRunStatus>
          >;
          try {
            run = await agentChatService.getDurableRunStatus(jobId);
          } catch (error) {
            if (abortController.signal.aborted) throw new DurableReadAborted();
            // Classify by the HTTP status the service attaches; the error
            // text carries the response body, so it is never shown or logged.
            const status = (error as { status?: unknown } | null)?.status;
            const httpStatus = typeof status === 'number' ? status : undefined;
            if (httpStatus === 404 || httpStatus === 403) {
              throw new DurableConfirmationGone();
            }
            if (
              error instanceof TypeError ||
              (httpStatus !== undefined &&
                httpStatus >= 500 &&
                httpStatus < 600)
            ) {
              throw new DurableReadUnavailable();
            }
            console.warn(
              '[agentChatStore] durable confirmation re-read failed',
              {
                threadId,
                ...(httpStatus !== undefined ? { status: httpStatus } : {}),
              }
            );
            throw new DurableConfirmationCheckFailed();
          }
          if (abortController.signal.aborted) throw new DurableReadAborted();

          // The run already ended: settle from it, like the confirm poll does.
          const outcome = durableRunOutcome(run?.status);
          if (outcome) {
            if (!isCurrentGeneration()) return;
            const settled =
              outcome === 'completed'
                ? durableCompletedRunText(run.output)
                : {
                    content: durableRunFailureMessage(run, 'Action failed.'),
                    isError: true,
                  };
            set((state) => {
              // A same-thread reload can replace message ids while the run
              // was re-read; fall back to the thread's last assistant
              // message, as the confirm poll does, so the result is shown.
              let idx = state.messages.findIndex(
                (m) => m.id === targetMessageId
              );
              if (idx === -1) {
                const lastAsst = [...state.messages]
                  .reverse()
                  .find((m) => m.role === 'assistant');
                if (lastAsst) {
                  idx = state.messages.findIndex((m) => m.id === lastAsst.id);
                }
              }
              if (idx !== -1) {
                state.messages[idx].content = settled.content;
                state.messages[idx].isStreaming = false;
                if (settled.isError) state.messages[idx].isError = true;
              }
              state.isStreaming = false;
              state.isConfirming = false;
              (state as unknown as AgentChatStore)._abortController = null;
            });
            return;
          }

          const meta = run?.metadata ?? {};
          if (meta.status !== 'awaiting_confirmation') {
            // The run left the card's step, so no token for it will come.
            // There is no newer request to review, so say what happened.
            throw new DurableConfirmationMovedOn();
          } else if (typeof meta.waitTokenId === 'string') {
            // The token is only this card's if the run is still asking the
            // question the card shows; otherwise it belongs to a newer
            // confirmation the user has never seen. Two missing or empty
            // ids identify nothing, so they never match (GOO-758): the
            // card's id must be a non-empty string, and strict equality
            // then requires the same of the run's.
            const parkedApprovalId = (
              meta.confirmation as Record<string, unknown> | undefined
            )?.approval_id;
            const cardApprovalId = pendingConfirmation.approvalId;
            if (
              isNonEmptyString(cardApprovalId) &&
              parkedApprovalId === cardApprovalId
            ) {
              resumeToken = meta.waitTokenId;
            } else {
              staleCard = true;
            }
          } else {
            // The run publishes metadata.confirmation before it creates the
            // token, so a tokenless snapshot already says which step is
            // parked. A different step means this card's token never comes.
            const parkedApprovalId = (
              meta.confirmation as Record<string, unknown> | undefined
            )?.approval_id;
            if (
              isNonEmptyString(parkedApprovalId) &&
              parkedApprovalId !== pendingConfirmation.approvalId
            ) {
              staleCard = true;
            }
          }
          if (staleCard) throw new DurableConfirmationChanged();
          if (!resumeToken) throw new DurableTokenPending();
        }
        if (resumeToken) {
          try {
            await agentChatService.completeDurableConfirmation(
              jobId,
              resumeToken,
              confirmed
            );
          } catch (error) {
            if (abortController.signal.aborted) throw new DurableReadAborted();
            // The confirm route answers 404 when the run is gone or not this
            // user's, and 403 when the token is no longer the run's current
            // one (already used, or the run moved on). Retrying the same
            // token can never succeed, so settle instead of restoring.
            const status = (error as { status?: unknown } | null)?.status;
            const httpStatus = typeof status === 'number' ? status : undefined;
            if (httpStatus === 404) throw new DurableConfirmationGone();
            if (httpStatus === 403) throw new DurableConfirmationMovedOn();
            console.warn('[agentChatStore] durable confirmation send failed', {
              threadId,
              ...(httpStatus !== undefined ? { status: httpStatus } : {}),
            });
            throw new DurableConfirmationSendFailed();
          }

          const MAX_POLLS = 200;
          const POLL_INTERVAL_MS = 3000;
          let pollFailures = 0;
          for (let i = 0; i < MAX_POLLS; i++) {
            if (abortController.signal.aborted) return;
            await new Promise((r) => setTimeout(r, POLL_INTERVAL_MS));
            if (abortController.signal.aborted) return;
            let run: Awaited<
              ReturnType<typeof agentChatService.getDurableRunStatus>
            >;
            try {
              run = await agentChatService.getDurableRunStatus(jobId);
              pollFailures = 0;
            } catch {
              if (abortController.signal.aborted) return;
              pollFailures += 1;
              // The decision already consumed the wait token, so do not
              // restore the card: fall to the loop-end "may still be
              // running" settle, as the poll budget running out does.
              if (pollFailures >= MAX_DURABLE_POLL_FAILURES) break;
              continue;
            }
            // Re-check AFTER the network await: selectThread/newThread can
            // abort + swap the transcript while the poll was in flight, and
            // the branches below resolve "last assistant message" from
            // CURRENT state — without this, thread A's result writes into
            // thread B's message. (Unlike the SSE branch, the poll branches
            // deliberately do NOT anchor to the captured targetMessageId: a
            // same-thread reload can replace message ids, so once thread
            // identity is confirmed, "current last assistant" is the only
            // stable anchor.)
            if (!isCurrentGeneration()) return;

            const outcome = durableRunOutcome(run.status);
            if (outcome === 'completed') {
              const settled = durableCompletedRunText(run.output);
              set((state) => {
                const lastAsst = [...state.messages]
                  .reverse()
                  .find((m) => m.role === 'assistant');
                if (lastAsst) {
                  const idx = state.messages.findIndex(
                    (m) => m.id === lastAsst.id
                  );
                  if (idx !== -1) {
                    state.messages[idx].content = settled.content;
                    state.messages[idx].isStreaming = false;
                    if (settled.isError) state.messages[idx].isError = true;
                  }
                }
                state.isStreaming = false;
                delete state.pendingConfirmations[threadId];
                state.isConfirming = false;
              });
              return;
            }
            if (outcome === 'failed') {
              set((state) => {
                const lastAsst = [...state.messages]
                  .reverse()
                  .find((m) => m.role === 'assistant');
                if (lastAsst) {
                  const idx = state.messages.findIndex(
                    (m) => m.id === lastAsst.id
                  );
                  if (idx !== -1) {
                    state.messages[idx].content = durableRunFailureMessage(
                      run,
                      'Action failed.'
                    );
                    state.messages[idx].isStreaming = false;
                  }
                }
                state.isStreaming = false;
                delete state.pendingConfirmations[threadId];
                state.isConfirming = false;
              });
              return;
            }
          }

          // Falling off the loop end left isConfirming/isStreaming true with a
          // live controller: spinner forever, composer locked, Stop aborting a
          // dead controller. Surface the timeout and release the composer.
          // The card is NOT restored: the decision already consumed its wait
          // token server-side, so Approve would fail on every click.
          if (!isCurrentGeneration()) return;
          set((state) => {
            const idx = state.messages.findIndex(
              (m) => m.id === targetMessageId
            );
            if (idx !== -1) {
              settleStreamingMessage(state.messages[idx], {
                fallbackContent:
                  'This action is taking longer than expected. It may still be running — reload the chat later to see the result.',
              });
            }
            state.isStreaming = false;
            state.isConfirming = false;
            (state as unknown as AgentChatStore)._abortController = null;
          });
        } else {
          // Legacy polling fallback. It addresses `/agent/confirm/{job_id}`,
          // which resolves a job UUID — an SSE-originated confirmation carries
          // the THREAD id in `jobId`, so this call 404s and the following poll
          // loop can never resolve it. Fail fast into the outer catch, which
          // restores the card and keeps Approve retryable.
          if (pendingConfirmation.origin === 'sse') {
            throw new Error(
              'Confirmation stream failed and this confirmation has no durable job to fall back to'
            );
          }
          await agentChatService.confirmAction(
            jobId,
            confirmed,
            pendingConfirmation.approvalId ?? ''
          );

          const MAX_POLLS = 120;
          const POLL_INTERVAL_MS = 1500;
          for (let i = 0; i < MAX_POLLS; i++) {
            if (abortController.signal.aborted) return;
            await new Promise((r) => setTimeout(r, POLL_INTERVAL_MS));
            if (abortController.signal.aborted) return;
            const job = await agentChatService.pollJob(jobId);
            // Same post-await re-check as the durable loop above.
            if (!isCurrentGeneration()) return;

            if (job.status === 'completed' && job.result) {
              const completedMutations =
                job.result.tool_executions?.filter(
                  (te) =>
                    te.status === 'completed' &&
                    PROJECT_MUTATING_TOOLS.has(te.tool_name)
                ) ?? [];
              const hasMutation = completedMutations.length > 0;
              const revisionExecution = [...completedMutations]
                .reverse()
                .find((te) => te.tool_name === 'revise_draft');
              const mutatedProjectId = projectIdFromToolResult(
                revisionExecution?.result
              );
              set((state) => {
                const lastAsst = [...state.messages]
                  .reverse()
                  .find((m) => m.role === 'assistant');
                if (lastAsst) {
                  const idx = state.messages.findIndex(
                    (m) => m.id === lastAsst.id
                  );
                  if (idx !== -1) {
                    state.messages[idx].content = job.result!.message.content;
                    state.messages[idx].isStreaming = false;
                    state.messages[idx].toolExecutions =
                      job.result!.tool_executions?.map((te) => ({
                        id: te.id,
                        toolName: te.tool_name,
                        toolDisplayName: te.tool_display_name,
                        args: te.args,
                        status: te.status as 'running' | 'completed' | 'failed',
                        result: te.result,
                        error: te.error,
                        durationMs: te.duration_ms,
                      }));
                  }
                }
                state.isStreaming = false;
                delete state.pendingConfirmations[threadId];
                state.isConfirming = false;

                if (hasMutation) {
                  state.projectDataVersion += 1;
                }
              });
              if (hasMutation) {
                invalidateProjectQueries(
                  mutatedProjectId ?? get().pageContext.projectId
                );
              }
              return;
            }
            // Any other terminal state (failed / error / cancelled / a
            // completed job whose result payload is missing) — stop polling
            // and surface the failure. The old hand-listed check only knew
            // 'failed', so 'error' and 'cancelled' jobs spun for the full
            // poll budget with a stuck spinner (audit C7).
            if (isTerminalJobStatus(job.status)) {
              set((state) => {
                const lastAsst = [...state.messages]
                  .reverse()
                  .find((m) => m.role === 'assistant');
                if (lastAsst) {
                  const idx = state.messages.findIndex(
                    (m) => m.id === lastAsst.id
                  );
                  if (idx !== -1) {
                    state.messages[idx].content = job.error || 'Action failed.';
                    state.messages[idx].isStreaming = false;
                  }
                }
                state.isStreaming = false;
                delete state.pendingConfirmations[threadId];
                state.isConfirming = false;
              });
              return;
            }
          }

          // Falling off the loop end left isConfirming/isStreaming true with a
          // live controller: spinner forever, composer locked, Stop aborting a
          // dead controller. Surface the timeout and release the composer.
          // The card is NOT restored: the decision already consumed its wait
          // token server-side, so Approve would fail on every click.
          if (!isCurrentGeneration()) return;
          set((state) => {
            const idx = state.messages.findIndex(
              (m) => m.id === targetMessageId
            );
            if (idx !== -1) {
              settleStreamingMessage(state.messages[idx], {
                fallbackContent:
                  'This action is taking longer than expected. It may still be running — reload the chat later to see the result.',
              });
            }
            state.isStreaming = false;
            state.isConfirming = false;
            (state as unknown as AgentChatStore)._abortController = null;
          });
        }
      } catch (error) {
        // If superseded (stopGeneration / thread switch already aborted this
        // generation), its own reset already ran — don't clobber whatever
        // owns the slot now. Mirrors sendMessage's outer catch guard.
        if (abortController.signal.aborted) {
          // clearMessages/newThread abort in-flight work; restoring the card
          // afterwards resurrected it on a thread the user just wiped.
          if (transcriptEpoch === confirmEpoch) {
            set((state) => {
              state.pendingConfirmations[threadId] ??= pendingConfirmation;
            });
          }
          return;
        }
        if (
          error instanceof DurableConfirmationChanged ||
          error instanceof DurableConfirmationMovedOn ||
          error instanceof DurableConfirmationGone
        ) {
          const notice =
            error instanceof DurableConfirmationGone
              ? DURABLE_CONFIRMATION_GONE_NOTICE
              : error instanceof DurableConfirmationMovedOn
                ? DURABLE_CONFIRMATION_MOVED_ON_NOTICE
                : DURABLE_CONFIRMATION_CHANGED_NOTICE;
          set((state) => {
            state.isStreaming = false;
            state.isConfirming = false;
            // The click already took the card down; it is not restored.
            const idx = state.messages.findIndex(
              (message) => message.id === targetMessageId
            );
            if (idx !== -1) {
              state.messages[idx].isStreaming = false;
              state.messages[idx].content = notice;
            }
            (state as unknown as AgentChatStore)._abortController = null;
          });
          return;
        }
        set((state) => {
          state.isStreaming = false;
          state.isConfirming = false;
          state.pendingConfirmations[threadId] = pendingConfirmation;
          const idx = state.messages.findIndex(
            (message) => message.id === targetMessageId
          );
          if (idx !== -1) {
            state.messages[idx].isStreaming = false;
            state.messages[idx].content = restoredCardNotice(error);
          }
          (state as unknown as AgentChatStore)._abortController = null;
        });
      }
    },

    stopGeneration: () => {
      const ctrl = (get() as unknown as AgentChatStore)._abortController;
      if (ctrl) ctrl.abort();

      set((state) => {
        // Mark the last assistant message as stopped
        const lastAsst = [...state.messages]
          .reverse()
          .find((m) => m.role === 'assistant');
        if (lastAsst) {
          const idx = state.messages.findIndex((m) => m.id === lastAsst.id);
          if (idx !== -1) {
            settleStreamingMessage(state.messages[idx], {
              fallbackContent: 'Generation stopped.',
              toolStatus: 'cancelled',
            });
          }
        }
        state.isStreaming = false;
        state.isConfirming = false;
        state.currentPlan = null;
        (state as unknown as AgentChatStore)._abortController = null;
      });
    },

    retryLastMessage: () => {
      const { messages, isStreaming } = get();
      if (isStreaming) return;

      // Find the last user message
      const lastUserIdx = [...messages]
        .map((m, i) => ({ m, i }))
        .reverse()
        .find(({ m }) => m.role === 'user');
      if (!lastUserIdx) return;

      const lastUserContent = lastUserIdx.m.content;

      // Remove all messages after the last user message (failed assistant response)
      set((state) => {
        state.messages = state.messages.slice(0, lastUserIdx.i);
        state.inputValue = lastUserContent;
      });

      // Re-send
      void get().sendMessage();
    },

    clearMessages: () => {
      transcriptEpoch += 1;
      set((state) => {
        // Nulling the controller without aborting left the generation running
        // and still owning the thread: onTrace re-set activeThreadId after the
        // clear, onConfirmation re-armed a card on the wiped transcript, and
        // the next send silently continued the "cleared" thread. Mirrors
        // newThread's abort.
        const store = state as unknown as AgentChatStore;
        if (store._abortController) {
          store._abortController.abort();
          store._abortController = null;
        }
        state.messages = [];
        state.activeThreadId = null;
        state.isStreaming = false;
        state.messagesError = null;
        state.isConfirming = false;
        state.pendingConfirmations = {};
        state.currentPlan = null;
      });
    },

    // Threads
    newThread: () => {
      transcriptEpoch += 1;
      set((state) => {
        threadLoadEpoch += 1;
        // A sendMessage/confirmAction generation left running against the
        // thread we're navigating away from must not keep streaming into
        // (or clobbering state for) the blank thread we're about to show.
        // Mirrors stopGeneration's abort + reset.
        const store = state as unknown as AgentChatStore;
        if (store._abortController) {
          store._abortController.abort();
          store._abortController = null;
        }
        state.activeThreadId = null;
        state.messages = [];
        state.inputValue = '';
        state.isLoadingMessages = false;
        // A blank new conversation must not inherit the previous thread's load
        // failure — it would render the error state with nothing to retry.
        state.messagesError = null;
        state.isStreaming = false;
        state.isConfirming = false;
      });
    },

    selectThread: (threadId: string) =>
      set((state) => {
        threadLoadEpoch += 1;
        // See newThread — abort whatever generation is in flight before
        // switching the visible thread out from under it.
        const store = state as unknown as AgentChatStore;
        if (store._abortController) {
          store._abortController.abort();
          store._abortController = null;
        }
        state.activeThreadId = threadId;
        state.messages = [];
        state.isLoadingMessages = true;
        state.isStreaming = false;
        state.isConfirming = false;
      }),

    loadThreads: async () => {
      // Unique token identity (not a counter) — a slower, superseded call
      // must detect it lost the race and drop its response. See
      // loadThreadsToken above / pipelineStore.ts's pipelineRequestToken.
      const requestToken = {};
      loadThreadsToken = requestToken;

      set((state) => {
        state.isLoadingThreads = true;
        state.threadsError = null;
      });

      try {
        const { agentChatService } =
          await import('@/services/agentChatService');
        if (loadThreadsToken !== requestToken) return;
        const response = await agentChatService.listThreads();
        if (loadThreadsToken !== requestToken) return; // superseded

        const threads: AgentThread[] = response.threads.map((t) => ({
          id: t.id,
          title: t.title ?? 'Untitled',
          createdAt: new Date(t.created_at),
          updatedAt: new Date(t.updated_at),
          messageCount: t.message_count,
          projectId: t.source_project_id ?? undefined,
        }));

        set((state) => {
          state.threads = threads;
          state.isLoadingThreads = false;
          state.threadsError = null;
        });
      } catch (error) {
        if (loadThreadsToken !== requestToken) return; // superseded
        console.error('Failed to load threads:', error);
        set((state) => {
          state.isLoadingThreads = false;
          state.threadsError =
            error instanceof Error
              ? error.message
              : 'Could not load conversations.';
        });
      }
    },

    loadThreadMessages: async (threadId: string) => {
      const loadEpoch = ++threadLoadEpoch;
      set((state) => {
        state.isLoadingMessages = true;
        state.messagesError = null;
      });

      try {
        const { agentChatService } =
          await import('@/services/agentChatService');
        if (loadEpoch !== threadLoadEpoch) return;
        const response = await agentChatService.getThreadMessages(threadId);

        const messages: AgentMessage[] = response.messages.map((m) => ({
          id: m.id,
          role: m.role as 'user' | 'assistant' | 'tool',
          content: m.content,
          timestamp: new Date(m.created_at),
          citations: m.citations?.map((c) => ({
            documentId: c.document_id,
            documentTitle: c.document_title,
            snippet: c.snippet,
            page: c.page_number,
            score: c.score,
          })),
          toolExecutions: m.tool_executions?.map((te) => ({
            id: te.id,
            toolName: te.tool_name,
            toolDisplayName: te.tool_display_name,
            args: te.args,
            status: toolResultStatus(te.result, te.status, Boolean(te.error)),
            result: te.result,
            error: te.error,
            durationMs: te.duration_ms,
          })),
          plan: m.plan?.map((step) => ({
            step: step.step,
            description: step.description,
            tool: step.tool,
            args_hint: step.args_hint ?? {},
            depends_on: step.depends_on ?? [],
          })),
          backendMessageId: m.id,
        }));

        if (
          loadEpoch !== threadLoadEpoch ||
          get().activeThreadId !== threadId
        ) {
          return;
        }

        set((state) => {
          state.messages = messages;
          state.currentPlan =
            [...messages]
              .reverse()
              .find((message) => message.role === 'assistant' && message.plan)
              ?.plan ?? null;
          state.activeThreadId = threadId;
          state.isLoadingMessages = false;
          state.messagesError = null;
        });
      } catch (error) {
        console.error('Failed to load thread messages:', error);
        if (
          loadEpoch !== threadLoadEpoch ||
          get().activeThreadId !== threadId
        ) {
          return;
        }
        set((state) => {
          state.isLoadingMessages = false;
          state.messagesError =
            error instanceof Error
              ? error.message
              : 'Could not load this conversation.';
        });
      }
    },

    reconcileChatThread: (change) =>
      set((state) => {
        if (change.type === 'updated') {
          const { thread } = change;
          const agentThread = state.threads.find((t) => t.id === thread.id);
          if (agentThread) {
            // Same mapping as loadThreads.
            agentThread.title = thread.title ?? 'Untitled';
            agentThread.messageCount = thread.message_count;
            agentThread.updatedAt = new Date(thread.updated_at);
          }
          return;
        }
        const { threadId } = change;
        state.threads = state.threads.filter((t) => t.id !== threadId);
        // Only the deleted thread's card: other threads' approvals stay, and
        // transcriptEpoch is not bumped (unlike clearMessages).
        delete state.pendingConfirmations[threadId];
        if (state.activeThreadId !== threadId) return;
        // A transcript load still pending for the deleted thread must not
        // commit, and its spinner must not stay on.
        threadLoadEpoch += 1;
        state.isLoadingMessages = false;
        if (state._abortController) {
          state._abortController.abort();
          state._abortController = null;
        }
        state.messages = [];
        state.activeThreadId = null;
        state.isStreaming = false;
        state.isConfirming = false;
        state.messagesError = null;
        state.currentPlan = null;
      }),

    // Context
    setPageContext: (context: PageContext) => {
      const current = get().pageContext;
      if (
        current.type === context.type &&
        current.label === context.label &&
        current.projectId === context.projectId &&
        current.projectName === context.projectName
      ) {
        return;
      }
      set((state) => {
        state.pageContext = context;
      });
    },

    // Reset
    reset: () => {
      transcriptEpoch += 1;
      threadLoadEpoch += 1;
      loadThreadsToken = null;
      get()._abortController?.abort();
      set(() => ({ ...initialState, _abortController: null }));
    },
  }))
);
