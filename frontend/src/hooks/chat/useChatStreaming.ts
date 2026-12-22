'use client';

import { useChatSessionGuard } from './useChatSessionGuard';

import { useInvalidateThreadArtifacts } from '@/hooks/chat/useThreadArtifacts';
import { extractConfirmationPreview } from '@nous/chat-runtime/message';

import type {
  ActivityStep,
  ChatPageMessage,
} from '@/components/chat/shared/cloudMessageView';
import {
  mapDbToolExecutions,
  summarizeToolArgs,
  summarizeToolResult,
} from '@/components/chat/shared/cloudMessageView';
import toast from 'react-hot-toast';

import { getSelectedThreadUrl } from '@/components/chat/shared/chatNavigation';
import { buildThreadCreateRequest } from '@/components/chat/shared/threadCreation';
import {
  ChatConversation,
  generateConversationTitle,
} from '@/hooks/chat/chatTypes';
import type { ChatAuthRecoveryRoute } from '@/hooks/chat/useChatSession';
import {
  clearArmedChatAuthRecovery,
  consumeChatAuthRecovery,
  discardChatAuthRecovery,
  markChatAuthRecoveryReady,
  stageChatAuthRecovery,
} from '@/hooks/chat/chatAuthRecovery';
import { loadChatDraft, saveChatDraft } from '@/hooks/chat/unsentChatStorage';
import {
  AgentStreamRequestFailed,
  agentChatService,
} from '@/services/agentChatService';
import type { AgentStreamCallbacks } from '@/services/agentChatService';
import { useHarnessConnection } from '@/hooks/chat/useHarnessConnection';
import type { HarnessConnectionController } from '@/hooks/chat/useHarnessConnection';
import type {
  AgentProgressStep,
  AgentStreamPhase,
} from '@/services/agentStreamEvents';
import { workspaceService } from '@/services/workspaceService';
import {
  captureChatSession,
  onChatSessionReset,
  resolveBoundProjectId,
  selectCurrentThreadProjectId,
  useChatStore,
  type RefreshExpectation,
} from '@/store/chat-store';
import { useAgentActivityStore } from '@/stores/agentActivityStore';
import { useArtifactPanelStore } from '@/store/artifactPanelStore';
import { projectIdFromToolResult } from '@/store/agentChatStore';
import {
  toolLabel,
  toolStatusLabel,
} from '@/components/context-rail/toolLabels';
import { deriveAgentName, deriveTask } from '@/components/context-rail';
import { Conversation as DBConversation } from '@/types/workspace';
import type {
  CitationCreate,
  DbToolExecution,
  MessageAttachment,
  Workspace,
} from '@/types/workspace';
import type { PlanStep } from '@/types/agent-chat';
import { normalizeCitation } from '@/utils/citationNormalizer';
import type {
  PdfChatContext,
  PageFilter,
  PdfBranchIntent,
} from '@/types/pdf-chat';
import { composePdfQuestion } from '@/types/pdf-chat';
import { useQueryClient } from '@tanstack/react-query';
import { useRouter, useSearchParams } from 'next/navigation';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import { useProjectStore } from '@/store/projectStore';
import { useAuthStore } from '@/stores/authStore';
import { v5 as uuidv5 } from 'uuid';
import { PROJECT_MUTATING_TOOLS } from '@/lib/agent-tools';

/**
 * Map a raw rag_context SSE item ({document_id, title, content, score} from
 * the agent's rag_node) onto the workspace CitationCreate schema so the
 * turn's sources persist with the assistant message. Snippet capped at the
 * backend Citation column limit.
 */
/**
 * Pull the created note's id/title out of a create_project_note tool result
 * (a JSON string like {status, note_id, title, …}). Null when the result
 * isn't JSON, errored, or carries no note_id — callers skip auto-focus then.
 */
export function parseCreatedNoteResult(
  result: string
): { noteId: string; projectId?: string; title?: string } | null {
  try {
    const parsed: unknown =
      typeof result === 'string' ? JSON.parse(result) : result;
    if (!parsed || typeof parsed !== 'object') return null;
    const obj = parsed as Record<string, unknown>;
    if (obj.error) return null;
    if (typeof obj.note_id !== 'string' || !obj.note_id) return null;
    return {
      noteId: obj.note_id,
      // The note's actual project — may differ from the thread's bound
      // project when the user asked for an explicit target project.
      ...(typeof obj.project_id === 'string' && obj.project_id
        ? { projectId: obj.project_id }
        : {}),
      ...(typeof obj.title === 'string' && obj.title
        ? { title: obj.title }
        : {}),
    };
  } catch {
    return null;
  }
}

function isPendingToolResult(result: string, isError: boolean): boolean {
  if (isError) return false;
  try {
    const parsed = JSON.parse(result) as { status?: unknown };
    return [
      'pending',
      'running',
      'analyzing',
      'generating',
      'citing',
      'reviewing',
      'finalizing',
    ].includes(String(parsed?.status ?? '').toLowerCase());
  } catch {
    return false;
  }
}

function isFailedToolResult(result: string, isError: boolean): boolean {
  if (isError) return true;
  try {
    const parsed = JSON.parse(result) as {
      status?: unknown;
      error?: unknown;
    };
    return (
      Boolean(parsed?.error) ||
      ['failed', 'error', 'cancelled'].includes(
        String(parsed?.status ?? '').toLowerCase()
      )
    );
  } catch {
    return false;
  }
}

export function toCitationCreate(ctx: Record<string, unknown>): CitationCreate {
  const documentId =
    (ctx.document_id as string | undefined) ??
    (ctx.documentId as string | undefined);
  const snippet =
    (ctx.content as string | undefined) ??
    (ctx.snippet as string | undefined) ??
    '';
  return {
    ...(documentId ? { document_id: documentId } : {}),
    ...(ctx.external_reference_id
      ? { external_reference_id: ctx.external_reference_id as string }
      : {}),
    document_title:
      (ctx.title as string | undefined) ??
      (ctx.document_title as string | undefined),
    snippet: snippet.slice(0, 2000),
    ...(typeof ctx.score === 'number' ? { score: ctx.score } : {}),
    ...(typeof (ctx.source_position ?? ctx.sourcePosition) === 'number'
      ? {
          source_position: (ctx.source_position ??
            ctx.sourcePosition) as number,
        }
      : {}),
    ...(typeof (ctx.chunk_id ?? ctx.chunkId) === 'string'
      ? { chunk_id: (ctx.chunk_id ?? ctx.chunkId) as string }
      : {}),
    ...(typeof (ctx.chunk_index ?? ctx.chunkIndex) === 'number'
      ? { chunk_index: (ctx.chunk_index ?? ctx.chunkIndex) as number }
      : {}),
    ...(typeof (ctx.page_number ?? ctx.pageNumber) === 'number'
      ? { page_number: (ctx.page_number ?? ctx.pageNumber) as number }
      : {}),
  };
}

// Agent tools that mutate project content shown in the Working folders rail
// (sources/notes/drafts). A successful run of one of these must invalidate
// the ['project', …] queries — useProjectWorkingFolders caches them for 5
// minutes, so without this the rail misses documents/notes the agent just
// created until a reload.
/** Reattach attempts per thread activation, and the waits between them. A
 * proxy-killed resume is usually transient; the run itself keeps going. */
const RESUME_MAX_ATTEMPTS = 3;
type RefreshDiagnostic = NonNullable<RefreshExpectation['diagnostic']>;
const RESUME_BACKOFF_MS = [1_000, 4_000];
const MAX_PROGRESS_STEPS = 16;
const MAX_REASONING_SUMMARY_CHARS = 8_000;

function chatDraftContextKey(
  userId: string | null | undefined,
  workspaceId: string | null | undefined,
  threadId: string | null | undefined
): string {
  return JSON.stringify([
    userId ?? 'anonymous',
    workspaceId ?? 'workspace-pending',
    threadId ?? 'new-chat',
  ]);
}

export function appendProgressStep(
  steps: AgentProgressStep[],
  phase: AgentStreamPhase,
  detail?: string
): AgentProgressStep[] {
  if (!detail) return steps;
  const next = { phase, detail: detail.slice(0, 200) };
  const last = steps[steps.length - 1];
  if (last?.phase === next.phase && last.detail === next.detail) return steps;
  return [...steps, next].slice(-MAX_PROGRESS_STEPS);
}

/**
 * Monotonic claim on the chat store's live-streaming slice. runStreamTurn and
 * the confirm-resume path are separate stream owners that can overlap across
 * an await (approve lands while the paused turn is still reconciling), so
 * each stamps a token and only tears the slice down while it still holds the
 * claim.
 *
 * The claim is shared by every useChatStreaming instance because the slice it
 * guards is global. It used to be a per-instance ref. Leaving
 * /chat mid-stream and returning at once mounts a second instance whose
 * resume turn claims the slice while the old instance is still awaiting its
 * terminal reconcile; the old instance's teardown must then see that it no
 * longer owns the slice (GOO-602).
 */
const streamSliceOwner = { current: 0 };

/**
 * Whether the chat store holds a persisted assistant reply for the turn whose
 * user message carries `userRuntimeId` (its id or client_message_id). Only the
 * rows between that user row and the next user row belong to the turn, so a
 * later turn's reply (e.g. from another tab) never counts. With no runtime id,
 * or when that user row is not loaded, the answer is 'unknown'.
 */
function persistedReplyVerdict(
  threadId: string,
  userRuntimeId: string | null
): 'present' | 'missing' | 'unknown' {
  if (!userRuntimeId) return 'unknown';
  const rows = useChatStore.getState().messages[threadId] ?? [];
  const userIndex = rows.findIndex(
    (row) => row.id === userRuntimeId || row.client_message_id === userRuntimeId
  );
  if (userIndex === -1) return 'unknown';
  for (const row of rows.slice(userIndex + 1)) {
    const role = String(row.role);
    if (role === 'user') break;
    if (role === 'assistant') return 'present';
  }
  return 'missing';
}

function resetStreamingTurnState(): void {
  useChatStore.setState({
    isStreaming: false,
    streamingContent: '',
    streamingCitations: [],
    streamingPageFilter: null,
    streamingSteps: [],
    streamingPlan: [],
    streamingPlanReasoning: '',
    streamingProgress: [],
    streamingReasoning: '',
    streamingElapsedMs: null,
    streamingPhase: null,
    streamingStatusDetail: null,
    isRetrievingRag: false,
    streamingThreadId: null,
  });
}

/** A `context.usage` reading replaces the usage fields of the turn's thread
 * and keeps any compaction already shown. */
function recordContextUsage(
  threadId: string,
  usage: { used: number; budget: number; reserved: number }
): void {
  useChatStore.setState((state) => ({
    contextUsage: {
      ...state.contextUsage,
      [threadId]: {
        ...usage,
        compaction: state.contextUsage[threadId]?.compaction ?? null,
      },
    },
  }));
}

/** A `context.compacted` fact keeps the usage fields; before any reading it
 * creates a zero entry, which the meter treats as "no reading". */
function recordContextCompaction(
  threadId: string,
  compaction: { round: number; tokensBefore: number; tokensAfter: number }
): void {
  useChatStore.setState((state) => {
    const current = state.contextUsage[threadId];
    return {
      contextUsage: {
        ...state.contextUsage,
        [threadId]: {
          used: current?.used ?? 0,
          budget: current?.budget ?? 0,
          reserved: current?.reserved ?? 0,
          compaction,
        },
      },
    };
  });
}

// ============================================
// TYPES
// ============================================

export interface PendingConfirmation {
  threadId: string;
  workspaceThreadId: string;
  /** Changes whenever a gate is re-armed so the approval UI resets safely. */
  approvalId: string;
  confirmation: Record<string, unknown>;
  /** Settled tool steps recorded before the interrupt, carried into the
   * resumed turn so the confirmed answer keeps its full provenance. */
  steps?: ActivityStep[];
  /** Structured plan emitted before the interrupt — carried so the
   * confirmed turn commits with its inline plan. */
  plan?: PlanStep[];
  /** Planner's top-level rationale for `plan`, carried the same way. */
  planReasoning?: string;
  /** Provider-authored summary captured before a confirmation pause. */
  reasoningSummary?: string;
  progress?: AgentProgressStep[];
  /** RAG citations retrieved before the interrupt — the interrupt exit
   * clears streamingCitations, so they must ride the confirmation. */
  citations?: Array<Record<string, unknown>>;
  pageFilter?: PageFilter;
  /** Stable identities for reconciliation across the interrupt/resume split. */
  userRuntimeId?: string;
  assistantRuntimeId?: string;
  /** Durable AgentRun id used to fence Stop after remount/resume. */
  runId?: string;
}

interface StreamAuthRecoveryAttempt {
  attemptId: string;
  ownerUserId: string | null;
  threadId: string;
  promptStaged: boolean;
  authRefreshStarted: boolean;
  navigationStarted: boolean;
}

/** Map raw planner SSE steps onto the structured inline-plan shape. */
function toTurnPlan(
  steps: Array<Record<string, unknown>> | undefined
): PlanStep[] {
  return (steps ?? [])
    .filter(
      (st): st is Record<string, unknown> => !!st && typeof st === 'object'
    )
    .map((st, i) => ({
      step: typeof st.step === 'number' ? st.step : i + 1,
      description: String(st.description ?? st.text ?? st.title ?? ''),
      tool: typeof st.tool === 'string' ? st.tool : '',
      args_hint:
        st.args_hint && typeof st.args_hint === 'object'
          ? (st.args_hint as Record<string, unknown>)
          : {},
      depends_on: Array.isArray(st.depends_on)
        ? (st.depends_on as number[])
        : [],
    }))
    .filter((p) => p.description.length > 0);
}

/** Map raw planner SSE steps onto activity-rail plan items (text + tool
 * hint, so the rail marks items done when their tool completes). Step items
 * may be plain strings or planner dicts. */
function toActivityPlanItems(
  steps: Array<Record<string, unknown> | string> | undefined
): Array<{ text: string; tool?: string }> {
  return (steps ?? [])
    .map((step) => {
      if (typeof step === 'string') return { text: step };
      if (step && typeof step === 'object') {
        const s = step as Record<string, unknown>;
        return {
          text: String(s.description ?? s.text ?? s.title ?? s.step ?? ''),
          tool: typeof s.tool === 'string' ? s.tool : undefined,
        };
      }
      return { text: '' };
    })
    .filter((item) => item.text.length > 0);
}

function toolInvocationKey(tool: string, callId?: string): string {
  return callId || tool;
}

function findRunningToolStepIndex(
  steps: ActivityStep[],
  tool: string,
  callId?: string
): number | undefined {
  if (callId) {
    const exact = steps.findIndex(
      (step) => step.id === callId && step.status === 'running'
    );
    return exact >= 0 ? exact : undefined;
  }
  for (let index = steps.length - 1; index >= 0; index -= 1) {
    if (steps[index].tool === tool && steps[index].status === 'running') {
      return index;
    }
  }
  return undefined;
}

/**
 * A pending HITL confirmation may only be rendered/actioned on the thread it
 * belongs to — actioning it elsewhere injects the resumed turn's messages
 * into whatever thread happens to be displayed. workspaceThreadId is '' when
 * the turn started before any thread existed (new chat), which matches a
 * null displayed-thread id.
 */
/**
 * Replace the transcript without destroying a pending HITL approval.
 *
 * The approval card lives in the local overlay as a `pendingApproval` message
 * (see the P4 effect). Several unwind paths used to `setMessages(snapshot)`
 * with an array captured *before* the turn — silently deleting the card the
 * user has to act on, while `pendingConfirmation` stayed set and kept the
 * composer locked. The gate was then unrecoverable without a reload.
 */
export function replacePreservingApproval(
  next: ChatPageMessage[]
): (prev: ChatPageMessage[]) => ChatPageMessage[] {
  return (prev) => {
    const approvals = prev.filter((m) => m.pendingApproval);
    if (approvals.length === 0) return next;
    const carried = approvals.filter(
      (a) => !next.some((n) => n.runtimeId === a.runtimeId)
    );
    return [...next, ...carried];
  };
}

/** Toast and bubble text for a send the server never accepted (GOO-772).
 * 0 means the request got no response at all. */
export function sendRejectedMessage(status: number): string {
  if (status === 409) {
    return 'This chat is busy, so your message wasn’t sent. Retry when the current reply finishes.';
  }
  if (status === 0) {
    return 'Couldn’t reach the server, so your message wasn’t sent. Check your connection and retry.';
  }
  if (status >= 500) {
    return 'The server couldn’t take your message, so it wasn’t sent. Retry in a moment.';
  }
  return 'The server rejected your message, so it wasn’t sent. Edit it or retry.';
}

function withoutReplacementMarkers(
  messages: ChatPageMessage[]
): ChatPageMessage[] {
  return messages.map((message) => {
    if (!message.replacesClientMessageId) return message;
    const { replacesClientMessageId: _replaced, ...withoutMarker } = message;
    return withoutMarker;
  });
}

export function confirmationBelongsToThread(
  pending: PendingConfirmation | null,
  displayedThreadId: string | null
): boolean {
  if (!pending) return false;
  return pending.workspaceThreadId === (displayedThreadId ?? '');
}

export interface UseChatStreamingParams {
  messages: ChatPageMessage[];
  /** CX2: the reconciled view the user actually sees (local ∪ store) —
   * `selectDisplayedMessages` in useChatSession. handleSubmit must build the
   * posted turn from this, not `messages`: `messages` is empty during the
   * lazy-load window right after a thread switch (threads list seeds
   * `conversations` with `messages: []`), while the store already has the
   * transcript — submitting from `messages` silently dropped the history. */
  displayedMessages: ChatPageMessage[];
  setMessages: React.Dispatch<React.SetStateAction<ChatPageMessage[]>>;
  conversations: ChatConversation[];
  setConversations: React.Dispatch<React.SetStateAction<ChatConversation[]>>;
  dbConversation: DBConversation | null;
  /** Active workspace scopes durable thread creation and agent authorization. */
  workspace?: Workspace | null;
  enableRAG: boolean;
  pdfContext?: PdfChatContext | null;
  pdfSubmissionBlocked?: boolean;
  onPdfSelectionConsumed?: (expected: PdfChatContext) => void;
  onPdfThreadCreated?: (threadId: string, projectId: string | null) => void;
  /** Embedded surfaces may own URL synchronization without navigating away.
   * The production chat defaults to the canonical `/chat` route. */
  navigateToThread?: (threadId: string) => void;
  /** Omission disables draft restoration. Route owners must explicitly prove
   * that URL intent, initialization, and selected thread have converged. */
  authRecoveryRoute?: ChatAuthRecoveryRoute;
}

export interface UseChatStreamingReturn {
  harnessConnection?: HarnessConnectionController;
  input: string;
  setInput: React.Dispatch<React.SetStateAction<string>>;
  isLoading: boolean;
  /** Loading, streaming, a pending confirmation or an active harness run. */
  isBusy: boolean;
  handleSubmit: (
    contentOverride?: string,
    historyOverride?: ChatPageMessage[],
    /** Edit-and-resend: the `client_message_id` of the user turn being
     * replaced. Sent as `supersedes_client_message_id` so the server
     * tombstones that turn and everything after it. */
    supersedesClientMessageId?: string,
    /** Documents the composer uploaded for this turn, sent as
     * `attachment_ids` so the server links them to the persisted user row. */
    attachmentIds?: string[],
    /** Edit/regenerate: the replaced turn's attachment metadata, rendered on
     * the optimistic replacement until the canonical row arrives. Never sent;
     * the server only receives `attachmentIds`. */
    attachments?: MessageAttachment[],
    branchIntent?: PdfBranchIntent
  ) => Promise<void>;
  handleStop: () => void;
  pendingConfirmation: PendingConfirmation | null;
  isConfirming: boolean;
  handleConfirmation: (confirmed: boolean) => Promise<void>;
  chatInputRef: React.RefObject<HTMLTextAreaElement>;
  storeIsStreaming: boolean;
  storeStreamingContent: string;
  storeIsRetrievingRag: boolean;
  /** CX5: the thread id the live stream belongs to, or null when idle. Lets
   * the page gate streaming-derived rendering (typing indicator, welcome
   * state) to the thread that actually owns the stream, without touching the
   * global single-flight `storeIsStreaming` the composer blocks on. */
  streamingThreadId: string | null;
  streamingTimestampRef: React.MutableRefObject<number | null>;
}

// ============================================
// HOOK
// ============================================

export function useChatStreaming(
  params: UseChatStreamingParams
): UseChatStreamingReturn {
  const ownsRenderedSession = useChatSessionGuard();
  const {
    messages,
    displayedMessages,
    setMessages,
    setConversations,
    dbConversation,
    workspace,
    enableRAG,
    pdfContext,
    pdfSubmissionBlocked = false,
    onPdfSelectionConsumed,
    onPdfThreadCreated,
    navigateToThread,
    authRecoveryRoute,
  } = params;
  const pdfContextRef = useRef(pdfContext);
  useLayoutEffect(() => {
    pdfContextRef.current = pdfContext;
  }, [pdfContext]);

  // ---- Project context (for agent page_context) ----
  const searchParams = useSearchParams();
  // Thread row first (source_project_id is the durable binding), URL param
  // only as the initial intent — thread navigation (getSelectedThreadUrl)
  // drops it. Sentinel semantics documented on selectCurrentThreadProjectId.
  const threadProjectId = useChatStore(selectCurrentThreadProjectId);
  const boundProjectId = resolveBoundProjectId(
    threadProjectId,
    searchParams.get('projectId')
  );
  const projectStoreProjects = useProjectStore((s) => s.projects);
  const currentProject = useProjectStore((s) => s.currentProject);
  const resolvedProjectName = boundProjectId
    ? currentProject?.id === boundProjectId
      ? currentProject.name
      : (projectStoreProjects.find((p) => p.id === boundProjectId)?.name ??
        undefined)
    : undefined;

  // ---- State ----
  const draftValuesRef = useRef(new Map<string, string>());
  const pendingPreflightDraftsRef = useRef(new Map<string, string>());
  const draftContextKeyRef = useRef<string | null>(null);
  const draftContextMetaRef = useRef<{
    userId: string | null;
    workspaceId: string | null;
    threadId: string | null;
  } | null>(null);
  const inputContextKeyRef = useRef<string | null>(null);
  const draftWorkspaceIdRef = useRef<string | null>(null);
  const inputValueRef = useRef('');
  const [input, setInputState] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const [pendingConfirmations, setPendingConfirmations] = useState<
    Record<string, PendingConfirmation>
  >({});
  const [isConfirming, setIsConfirming] = useState(false);

  // ---- Refs ----
  const lastStreamedContentRef = useRef<string>('');
  const abortControllerRef = useRef<AbortController | null>(null);
  // Which stream-owner claim (see streamSliceOwner) the user's Stop targets.
  // Stamped by handleStop with the claim that is live at that instant; every
  // reader compares against its own turn's claim, so a stop can only ever
  // affect the turn it was aimed at. This is what makes Stop locally
  // authoritative: a failed durable cancel no longer un-stops the turn, and a
  // stale stop can never leak into the next turn (its claim won't match).
  const stopTargetRef = useRef<number | null>(null);
  // Citations snapshot taken by handleStop the instant the user aborts —
  // storeStopStreaming() clears streamingCitations synchronously, but the
  // completion path still needs them to commit + persist the stopped answer's
  // sources. Cleared once the turn is finalized.
  const stopCitationsRef = useRef<Array<Record<string, unknown>>>([]);
  // Workspace thread id of the in-flight run, so Stop can close out the agent
  // activity indicator (the normal onDone never fires on abort).
  const activeRunThreadRef = useRef<string | null>(null);
  const chatInputRef = useRef<HTMLTextAreaElement>(null);
  const submitLockRef = useRef(false);
  // CX1 belt: isConfirming (React state) is not synchronous, so two
  // Approve clicks in the same tick both see isConfirming === false before
  // either setState flushes. A ref mirrors submitLockRef's guard so a
  // double-click can't fire streamConfirm twice client-side (the server
  // now also claims atomically — this is defense in depth).
  const confirmLockRef = useRef(false);
  const streamingTimestampRef = useRef<number | null>(null);
  const streamingRafRef = useRef<number | null>(null);
  const pendingStreamContentRef = useRef<string | null>(null);
  const authRecoveryAttemptRef = useRef<StreamAuthRecoveryAttempt | null>(null);
  // rAF-batched SSE seq cursor (same pattern as streamingRafRef for tokens):
  // onSeq fires per frame, but the activity store only needs the latest value
  // once per paint.
  const seqRafRef = useRef<number | null>(null);
  // Carries the stream id alongside the cursor so the unmount flush can write
  // both without reaching into another ref from inside effect cleanup.
  const pendingSeqRef = useRef<{
    threadId: string;
    seq: number;
    streamId?: string;
  } | null>(null);
  // Run-correlation id per thread (envelope stream_id) — persisted with the
  // seq cursor so resume pins to the run the cursor came from.
  const streamIdByThreadRef = useRef<Record<string, string>>({});
  // Durable AgentRun id from the accepted status frame. Stop sends this as an
  // expected identity so a delayed browser action cannot cancel a newer run
  // that has since taken ownership of the same thread.
  const runIdByThreadRef = useRef<Record<string, string>>({});
  // One Stop command per durable run. The producer may take a few polling
  // intervals to turn `stopping` into `cancelled`; sharing this promise keeps
  // an accepted-frame race from issuing duplicate commands and prevents a
  // late ACK from closing a newer run on the same thread.
  const durableStopByRunRef = useRef<Record<string, Promise<void>>>({});
  // Flush-then-cancel for the seq rAF at terminals: the last streamed seq is
  // the resume cursor, so a pending value must be committed synchronously —
  // cancelling the frame alone would drop it.
  const flushPendingSeq = useCallback(() => {
    if (seqRafRef.current !== null) {
      cancelAnimationFrame(seqRafRef.current);
      seqRafRef.current = null;
    }
    const p = pendingSeqRef.current;
    pendingSeqRef.current = null;
    if (p) {
      useAgentActivityStore
        .getState()
        .setStreamSeq(
          p.threadId,
          p.seq,
          streamIdByThreadRef.current[p.threadId] ?? p.streamId
        );
    }
  }, []);
  // Threads a resume was already attempted for this mount — guards against
  // double-resume from effect re-runs (StrictMode, dep changes).
  const resumeTriedRef = useRef<Set<string>>(new Set());
  // Threads whose LIVE turn died on a transport error. The backend run may
  // still be going, so the resume effect is allowed one reattach for these
  // even though the run has been finished as 'error' (server-authored error
  // frames deliberately do not land here — those turns really are over).
  const transportFailureRef = useRef<Set<string>>(new Set());
  // Threads whose live NOUS turn ended on a clean EOF with no terminal frame,
  // keyed to that turn's user runtime id (null when unknown). The resume
  // effect hands such a turn off; if the server then has no active run, the
  // turn must not finish silently (see the 'idle' branch there).
  const lostTransportTurnRef = useRef<Record<string, string | null>>({});
  // Threads already asked whether they hold a parked HITL confirmation —
  // one probe per thread activation (see the cold-load effect below).
  const confirmationProbedRef = useRef<Set<string>>(new Set());
  const lastActivatedThreadRef = useRef<string | null>(null);
  const probeAbortRef = useRef<AbortController | null>(null);
  // Threads whose running run was seeded by the cold-load probe's hand-off
  // (not observed by this page). The resume effect consumes the mark.
  const handedOffRunRef = useRef<Set<string>>(new Set());
  // Bumped when the cold-load probe seeds a run, so the resume effect (which
  // does not subscribe to the activity store) re-evaluates and takes over.
  const [resumeNonce, setResumeNonce] = useState(0);
  const hadPendingApprovalRef = useRef(false);

  // ---- Store bindings ----
  const storeStopStreaming = useChatStore((state) => state.stopStreaming);
  const storeIsStreaming = useChatStore((state) => state.isStreaming);
  const storeStreamingContent = useChatStore((state) => state.streamingContent);
  const storeIsRetrievingRag = useChatStore((state) => state.isRetrievingRag);
  const streamingThreadId = useChatStore((state) => state.streamingThreadId);
  const activeThreadId = useChatStore((state) => state.currentThreadId);
  // The Codex picker offers only computers and folders that can run this
  // chat's project. null: a loaded chat with no project (a stale ?projectId=
  // is ignored); undefined: not known yet, which filters nothing.
  const harnessProjectId =
    boundProjectId ?? (threadProjectId === null ? null : undefined);
  const harnessConnection = useHarnessConnection(
    activeThreadId,
    harnessProjectId
  );
  // The cold-load probe outlives the render that started it; it must act on
  // the current (post-auth) connection, not the one captured at probe start.
  const harnessConnectionRef = useRef(harnessConnection);
  useEffect(() => {
    harnessConnectionRef.current = harnessConnection;
  }, [harnessConnection]);
  const authIsAuthenticated = useAuthStore((state) => state.isAuthenticated);
  const authenticatedUserId = useAuthStore((state) => state.user?.id ?? null);
  const draftWorkspaceId =
    workspace?.id ?? dbConversation?.workspace_id ?? null;
  // During the initial URL/workspace handoff, the store can still contain a
  // warm selection from a previous route. Draft text entered in that window
  // belongs to the explicit URL intent and must follow the selection that the
  // session initializer will publish. Once initialization settles, the live
  // store selection owns drafts so a deliberate sidebar navigation cannot be
  // mistaken for stale URL intent.
  const initialRouteOwnsDraft = authRecoveryRoute?.isInitializing === true;
  const draftThreadId = initialRouteOwnsDraft
    ? authRecoveryRoute?.isNewChatIntent
      ? null
      : (authRecoveryRoute?.threadId ?? activeThreadId ?? null)
    : (activeThreadId ?? authRecoveryRoute?.threadId ?? null);
  const liveDraftThreadId = useCallback((): string | null => {
    if (initialRouteOwnsDraft) {
      return authRecoveryRoute?.isNewChatIntent
        ? null
        : (authRecoveryRoute?.threadId ??
            useChatStore.getState().currentThreadId ??
            null);
    }
    return useChatStore.getState().currentThreadId ?? null;
  }, [
    initialRouteOwnsDraft,
    authRecoveryRoute?.isNewChatIntent,
    authRecoveryRoute?.threadId,
  ]);
  const draftContextKey = chatDraftContextKey(
    authenticatedUserId,
    draftWorkspaceId,
    draftThreadId
  );
  const setInput = useCallback<React.Dispatch<React.SetStateAction<string>>>(
    (nextValue) => {
      const next =
        typeof nextValue === 'function'
          ? nextValue(inputValueRef.current)
          : nextValue;
      inputValueRef.current = next;
      // Store writes can change the account/thread before React has rendered
      // this hook again (for example when a preflight is superseded). Resolve
      // the owner from the live stores so a draft entered in the new context
      // cannot be written under the old callback's key.
      const ownerUserId = useAuthStore.getState().user?.id;
      const workspaceId =
        workspace?.id ??
        dbConversation?.workspace_id ??
        draftWorkspaceIdRef.current;
      const threadId = liveDraftThreadId();
      const contextKey = chatDraftContextKey(
        ownerUserId,
        workspaceId,
        threadId
      );
      inputContextKeyRef.current = contextKey;
      if (contextKey) {
        if (next) draftValuesRef.current.set(contextKey, next);
        else draftValuesRef.current.delete(contextKey);
      }
      // Survives a reload (GOO-788). A send clears the composer through here
      // first, so a sent draft never comes back.
      if (ownerUserId) saveChatDraft(ownerUserId, workspaceId, threadId, next);
      setInputState(next);
    },
    [dbConversation?.workspace_id, liveDraftThreadId, workspace?.id]
  );

  useEffect(() => {
    draftWorkspaceIdRef.current = draftWorkspaceId;
    const previousContextKey = draftContextKeyRef.current;
    const previousContextMeta = draftContextMetaRef.current;
    const currentContextMeta = {
      userId: authenticatedUserId,
      workspaceId: draftWorkspaceId,
      threadId: draftThreadId,
    };
    let carriedDraft: string | undefined;
    if (previousContextKey && previousContextKey !== draftContextKey) {
      const previousDraft = inputValueRef.current;
      const workspaceBecameKnown =
        previousContextMeta?.userId === currentContextMeta.userId &&
        previousContextMeta.threadId === currentContextMeta.threadId &&
        previousContextMeta.workspaceId === null &&
        currentContextMeta.workspaceId !== null;
      if (workspaceBecameKnown && previousDraft) {
        carriedDraft = previousDraft;
      } else if (inputContextKeyRef.current === previousContextKey) {
        if (previousDraft) {
          draftValuesRef.current.set(previousContextKey, previousDraft);
        } else {
          draftValuesRef.current.delete(previousContextKey);
        }
      }
    }

    draftContextKeyRef.current = draftContextKey;
    draftContextMetaRef.current = currentContextMeta;
    inputContextKeyRef.current = draftContextKey;
    const restoredDraft =
      draftValuesRef.current.get(draftContextKey) ??
      pendingPreflightDraftsRef.current.get(draftContextKey) ??
      carriedDraft ??
      (authenticatedUserId
        ? loadChatDraft(authenticatedUserId, draftWorkspaceId, draftThreadId)
        : undefined) ??
      '';
    if (pendingPreflightDraftsRef.current.has(draftContextKey)) {
      pendingPreflightDraftsRef.current.delete(draftContextKey);
    }
    if (inputValueRef.current !== restoredDraft) {
      inputValueRef.current = restoredDraft;
      setInputState(restoredDraft);
    }
  }, [authenticatedUserId, draftContextKey, draftThreadId, draftWorkspaceId]);
  const pendingConfirmation = activeThreadId
    ? (pendingConfirmations[activeThreadId] ?? null)
    : null;
  /** The one "a turn is in progress" check (GOO-751). Submit, slash commands,
   * regenerate/edit and the Commands button all gate on it, so none of them
   * can replace the draft for a send that is then dropped. */
  const isBusy =
    isLoading ||
    storeIsStreaming ||
    confirmationBelongsToThread(pendingConfirmation, activeThreadId) ||
    Boolean(harnessConnection.runId);
  // `ownerThreadId` names the thread the confirmation belongs to. It matters
  // on the clear path: falling back to the *viewed* thread deleted the wrong
  // key whenever the user switched threads mid-confirm, stranding a settled
  // approval card (and a locked composer) on the original thread forever.
  const setPendingConfirmation = useCallback(
    (next: PendingConfirmation | null, ownerThreadId?: string | null) => {
      const threadId =
        next?.workspaceThreadId || ownerThreadId || activeThreadId;
      if (!threadId) return;
      setPendingConfirmations((current) => {
        if (next) return { ...current, [threadId]: next };
        if (!(threadId in current)) return current;
        const updated = { ...current };
        delete updated[threadId];
        return updated;
      });
    },
    [activeThreadId]
  );

  const router = useRouter();
  const queryClient = useQueryClient();
  const invalidateThreadArtifacts = useInvalidateThreadArtifacts();

  const finishAuthRecoveryAttempt = useCallback(
    (attempt: StreamAuthRecoveryAttempt | undefined): void => {
      if (!attempt) return;
      clearArmedChatAuthRecovery(attempt.attemptId);
      if (authRecoveryAttemptRef.current === attempt) {
        authRecoveryAttemptRef.current = null;
      }
    },
    []
  );

  const beginAuthRecovery = useCallback(
    (attempt: StreamAuthRecoveryAttempt): void => {
      if (
        authRecoveryAttemptRef.current !== attempt ||
        attempt.navigationStarted
      ) {
        return;
      }

      const auth = useAuthStore.getState();
      // The response belongs to the snapshotted user. If another account has
      // already replaced it, discard that user's staged text and leave the
      // newer session completely untouched.
      if (
        auth.user &&
        (attempt.ownerUserId === null || auth.user.id !== attempt.ownerUserId)
      ) {
        if (attempt.promptStaged) {
          discardChatAuthRecovery(attempt.attemptId);
        }
        authRecoveryAttemptRef.current = null;
        return;
      }

      const draftSaved =
        attempt.promptStaged && markChatAuthRecoveryReady(attempt.attemptId);
      // Latch before mutating auth. The synchronous store update rerenders the
      // hook and its recovery effect, which must not issue a second replace.
      attempt.navigationStarted = true;

      if (attempt.threadId) {
        useAgentActivityStore.getState().finishRun(attempt.threadId, 'error');
      }

      if (auth.isAuthenticated) {
        auth.invalidateRejectedSession(attempt.ownerUserId);
      }

      const nextPath = attempt.threadId
        ? getSelectedThreadUrl(attempt.threadId)
        : '/chat';
      const recoveryParams = new URLSearchParams();
      recoveryParams.set('reauth', 'chat');
      if (draftSaved) recoveryParams.set('draft', 'saved');
      recoveryParams.set('next', nextPath);
      router.replace(`/login?${recoveryParams.toString()}`);
    },
    [router]
  );

  const requestDurableStop = useCallback(
    (threadId: string, runId: string): Promise<void> => {
      const isCurrentSession = captureChatSession();
      const existing = durableStopByRunRef.current[runId];
      if (existing) return existing;

      const request: Promise<void> = agentChatService
        .cancelActiveRun(threadId, runId)
        .then(() => {
          if (!isCurrentSession()) return;
          // A delayed ACK from an older run must never stop a newer run that
          // has taken ownership of this thread in the meantime.
          const current = useAgentActivityStore.getState().runs[threadId];
          if (current?.runId === runId) {
            useAgentActivityStore.getState().finishRun(threadId, 'stopped');
          }
        })
        .catch((error) => {
          if (!isCurrentSession()) return;
          console.error('[Chat] Failed to cancel active agent run:', error);
          toast.error('Could not stop this response. Please try again.');
        })
        .then(() => {
          if (durableStopByRunRef.current[runId] === request) {
            delete durableStopByRunRef.current[runId];
          }
        });
      durableStopByRunRef.current[runId] = request;
      return request;
    },
    []
  );

  // Recovery is once per activation, not once per component lifetime. A
  // failed resume/probe can be retried by leaving and returning to the thread.
  useEffect(() => {
    if (lastActivatedThreadRef.current !== activeThreadId) {
      if (activeThreadId) {
        resumeTriedRef.current.delete(activeThreadId);
        confirmationProbedRef.current.delete(activeThreadId);
      }
      lastActivatedThreadRef.current = activeThreadId;
    }
  }, [activeThreadId]);

  // A rejected Supabase refresh can emit SIGNED_OUT before the retried fetch
  // settles. Promote the already-staged draft and navigate here, while the
  // routed hook is still mounted; its later cleanup may then abort the fetch
  // without losing the handoff.
  useEffect(() => {
    if (authIsAuthenticated) return;
    const attempt = authRecoveryAttemptRef.current;
    if (!attempt?.authRefreshStarted) return;
    beginAuthRecovery(attempt);
  }, [authIsAuthenticated, beginAuthRecovery]);

  // Recovery is composer-only. Consumption removes the record first, then
  // restores text for the same account and thread without dispatching Send.
  useEffect(() => {
    const recoveryThreadId = authRecoveryRoute?.threadId;
    if (
      !authRecoveryRoute?.isReady ||
      !authIsAuthenticated ||
      !authenticatedUserId ||
      !recoveryThreadId
    ) {
      return;
    }
    const liveAuth = useAuthStore.getState();
    if (
      !liveAuth.isAuthenticated ||
      liveAuth.user?.id !== authenticatedUserId ||
      useChatStore.getState().currentThreadId !== recoveryThreadId
    ) {
      return;
    }
    const restoredPrompt = consumeChatAuthRecovery({
      ownerUserId: authenticatedUserId,
      threadId: recoveryThreadId,
    });
    if (restoredPrompt !== null) {
      setInput(restoredPrompt);
    }
  }, [authIsAuthenticated, authenticatedUserId, authRecoveryRoute, setInput]);

  // Refetch the Working-folders queries once a project-mutating tool
  // succeeds, so the rail shows agent-created sources/notes/drafts without
  // waiting out the 5-minute staleTime.
  const invalidateProjectDataForTool = useCallback(
    (tool: string, result: string, isError: boolean) => {
      if (isError || !PROJECT_MUTATING_TOOLS.has(tool)) return;
      const resultProjectId =
        tool === 'revise_draft' ? projectIdFromToolResult(result) : undefined;
      const projectId = resultProjectId ?? boundProjectId;
      // Scope to the bound project so we don't invalidate every
      // ['project', …] query (project list, unrelated project details,
      // metadata). Fall back to broad invalidation when no project is
      // bound (global chat has no narrower key to target).
      void queryClient.invalidateQueries({
        queryKey: projectId ? ['project', projectId] : ['project'],
      });
    },
    [queryClient, boundProjectId]
  );

  // Auto-focus a note the agent just created in the split-view artifact
  // panel. Guards: only successful create_project_note (create_draft is an
  // async task — there is no draft id at tool_end), only when the turn's
  // thread is the one on screen (a background thread must not hijack the
  // panel), only when a project is bound (the note fetch needs its id), and
  // openArtifact's own pin gate ignores agent opens while the user has
  // pinned what they're reading.
  const maybeAutoFocusCreatedNote = useCallback(
    (
      tool: string,
      result: string,
      isError: boolean,
      turnThreadId: string | null
    ) => {
      if (isError || tool !== 'create_project_note') return;
      if (
        !turnThreadId ||
        useChatStore.getState().currentThreadId !== turnThreadId
      )
        return;
      const created = parseCreatedNoteResult(result);
      if (!created) return;
      // Prefer the project id the backend actually created the note in —
      // an explicit project arg can differ from the thread's binding, and
      // fetching through the wrong project 404s. Bound project is only a
      // fallback for older payloads without project_id.
      const noteProjectId = created.projectId ?? boundProjectId;
      if (!noteProjectId) return;
      useArtifactPanelStore.getState().openArtifact(
        {
          kind: 'note',
          projectId: noteProjectId,
          id: created.noteId,
          title: created.title ?? 'New note',
        },
        { source: 'agent' }
      );
    },
    [boundProjectId]
  );

  // ---- Effects ----

  // Auth transitions can leave this hook mounted. Cancel synchronously with
  // the store reset, before a queued token, paint, or approval can write back.
  useEffect(
    () =>
      onChatSessionReset(() => {
        const recoveryAttempt = authRecoveryAttemptRef.current;
        if (recoveryAttempt?.authRefreshStarted) {
          // The account boundary can unmount this hook before its auth effect
          // runs. Complete the tab-scoped handoff after auth teardown settles,
          // even if this instance has gone away. A replacement login owns the
          // new session and must never inherit or navigate for this attempt.
          queueMicrotask(() => {
            const auth = useAuthStore.getState();
            if (!auth.isAuthenticated && !auth.isLoading) {
              beginAuthRecovery(recoveryAttempt);
            } else {
              finishAuthRecoveryAttempt(recoveryAttempt);
            }
          });
        } else if (recoveryAttempt) {
          finishAuthRecoveryAttempt(recoveryAttempt);
        }
        streamSliceOwner.current += 1;
        abortControllerRef.current?.abort();
        abortControllerRef.current = null;
        probeAbortRef.current?.abort();
        if (streamingRafRef.current !== null)
          cancelAnimationFrame(streamingRafRef.current);
        if (seqRafRef.current !== null) cancelAnimationFrame(seqRafRef.current);
        streamingRafRef.current = null;
        seqRafRef.current = null;
        pendingStreamContentRef.current = null;
        pendingSeqRef.current = null;
        lastStreamedContentRef.current = '';
        activeRunThreadRef.current = null;
        streamIdByThreadRef.current = {};
        runIdByThreadRef.current = {};
        durableStopByRunRef.current = {};
        transportFailureRef.current.clear();
        confirmationProbedRef.current.clear();
        pendingPreflightDraftsRef.current.clear();
        inputValueRef.current = '';
        setInputState('');
        setPendingConfirmations({});
        submitLockRef.current = false;
        confirmLockRef.current = false;
        setIsLoading(false);
        setIsConfirming(false);
        setMessages([]);
        setConversations([]);
      }),
    [
      setMessages,
      setConversations,
      finishAuthRecoveryAttempt,
      beginAuthRecovery,
    ]
  );

  // Capture a stable timestamp when streaming begins
  useEffect(() => {
    if (storeIsStreaming) {
      streamingTimestampRef.current = Date.now();
    }
  }, [storeIsStreaming]);

  // Cleanup RAF on unmount
  useEffect(() => {
    return () => {
      if (streamingRafRef.current !== null) {
        cancelAnimationFrame(streamingRafRef.current);
      }
      if (seqRafRef.current !== null) {
        cancelAnimationFrame(seqRafRef.current);
        // The cursor update was throttled through that rAF: dropping it here
        // leaves the store cursor behind what this mount handled, so the next
        // resume would treat those frames as new (or, for Codex, replay them).
        const pending = pendingSeqRef.current;
        if (pending) {
          // Carry the stream id too, exactly as the rAF callbacks do: without
          // it a resume after the original stream finished has nothing to
          // point at, gets a 204, and closes the run without the answer.
          useAgentActivityStore
            .getState()
            .setStreamSeq(pending.threadId, pending.seq, pending.streamId);
        }
      }
      pendingSeqRef.current = null;
      // Abort this instance's in-flight SSE fetch. The backend run survives a
      // client disconnect (buffered stream) and the mount-time resume effect
      // reattaches. Leaving the fetch orphaned instead kept the stream owned
      // by a dead hook instance: the remounted Stop button's abortControllerRef
      // is null and could never stop it.
      abortControllerRef.current?.abort();
      abortControllerRef.current = null;
    };
  }, []);

  // ---- Handlers ----

  /**
   * Run one agent turn end-to-end — streaming state setup, the single shared
   * set of SSE callbacks, and the commit/persist/cleanup path. Used by both
   * handleSubmit (POST /agent/stream) and the mount-time resume effect
   * (GET /agent/stream/resume) so a resumed stream renders through EXACTLY
   * the same path as a live one (isStreaming cleared BEFORE setMessages).
   */
  const runStreamTurn = useCallback(
    async (opts: {
      currentThreadId: string | null;
      currentConversationId: string | null;
      newMessages: ChatPageMessage[];
      assistantRuntimeId: string;
      /** Resume: a replay that yields no tokens (nothing buffered / 204)
       * must unwind quietly instead of rendering a "no response" bubble. */
      quietWhenEmpty?: boolean;
      /** Resume: consulted when the turn ends with no content. True means the
       * turn this resume picked up after a lost connection is known to have
       * failed (the server has no active run and persisted no reply), so it
       * renders the generation-failure bubble instead of unwinding quietly. */
      failWhenEmpty?: () => boolean;
      /** Resume: consulted before committing the rebuilt answer. A replay that
       * started past our cursor is missing a prefix, so the local
       * reconstruction must not be shown as this turn's answer — the reconcile
       * that follows brings the complete server row instead. */
      suppressCommit?: () => boolean;
      /** Resume: true while the frame being dispatched is at or below the
       * cursor the earlier mount already applied. Per-turn content, steps and
       * plan still rebuild from it, but the activity store and tool side
       * effects (query invalidation, note auto-focus) ran the first time and
       * must not run again. */
      isReplayedPrefix?: () => boolean;
      /** Resume: consulted once the stream ends. True means the replay never
       * reached a terminal frame and the turn must yield entirely to the
       * server rows: drop the placeholder and reconcile with no assistant
       * expectation (the persisted row's id is unknown without a done frame,
       * so expecting the synthetic runtime id would never be met). */
      abandonTurn?: () => boolean;
      /** Resume: a failed reattach must leave the activity run 'running' so
       * re-activating the thread can try again — the run itself may well
       * still be alive on the backend. */
      keepRunOnFailure?: boolean;
      /** Resume: retain the accepted AgentRun id when replay starts after it. */
      preserveRunId?: boolean;
      authRecoveryAttempt?: StreamAuthRecoveryAttempt;
      start: (
        callbacks: AgentStreamCallbacks,
        signal: AbortSignal
      ) => Promise<void>;
    }): Promise<void> => {
      const isCurrentSession = captureChatSession();
      const {
        currentThreadId,
        currentConversationId,
        newMessages,
        assistantRuntimeId,
        quietWhenEmpty,
        failWhenEmpty,
        suppressCommit,
        isReplayedPrefix,
        abandonTurn,
        keepRunOnFailure,
        preserveRunId,
        authRecoveryAttempt,
        start,
      } = opts;

      // Claim the store's streaming slice for this turn (see streamSliceOwner).
      const streamOwner = (streamSliceOwner.current += 1);
      const isStoppedByUser = (): boolean =>
        stopTargetRef.current === streamOwner;

      // The thread this turn belongs to, snapshotted after thread creation.
      // Every local setMessages below must be gated on the user still viewing
      // this thread: setMessages writes to whatever thread is CURRENTLY
      // displayed, and the sidebar switches threads without aborting the
      // stream. Store/back-end persistence is thread-scoped already, so a
      // skipped local write is not lost — it reappears when the user returns.
      // ponytail: the global streaming bubble/flags still render on whatever
      // thread is displayed while a background turn streams — per-thread
      // streaming state is the upgrade path if that becomes noticeable.
      const turnThreadId = currentThreadId;
      const isTurnDisplayed = (): boolean =>
        isCurrentSession() &&
        useChatStore.getState().currentThreadId === turnThreadId;
      const userRuntimeId = [...newMessages]
        .reverse()
        .find(
          (message) =>
            message.role === 'user' && message.source !== 'local-only'
        )?.runtimeId;
      const reconciliationDiagnostic = (
        terminalReason: string
      ): RefreshDiagnostic => ({
        terminalReason,
        localCount: newMessages.length,
        completedInBackground: !isTurnDisplayed(),
      });
      const reconcileUser = (terminalReason: string): Promise<boolean> =>
        isCurrentSession() && turnThreadId
          ? useChatStore.getState().refreshMessages(
              turnThreadId,
              userRuntimeId
                ? {
                    runtimeId: userRuntimeId,
                    diagnostic: reconciliationDiagnostic(terminalReason),
                  }
                : undefined
            )
          : Promise.resolve(false);
      const reconcileAssistant = (
        doneIds: {
          assistant_message_id?: string | null;
          client_message_id?: string | null;
        },
        terminalReason: string
      ): Promise<boolean> =>
        isCurrentSession() && turnThreadId
          ? useChatStore.getState().refreshMessages(turnThreadId, {
              persistedId: doneIds.assistant_message_id ?? undefined,
              runtimeId: doneIds.client_message_id ?? assistantRuntimeId,
              diagnostic: reconciliationDiagnostic(terminalReason),
            })
          : Promise.resolve(false);

      if (turnThreadId) {
        useChatStore.getState().markMessagesStale(turnThreadId);
      }

      // Persisted identities arrive with the terminal done event. Keep this
      // outside the try block so abort/error reconciliation can fall back to
      // the deterministic runtime identity when no done frame arrived.
      let doneIds: {
        assistant_message_id?: string | null;
        client_message_id?: string | null;
        tool_executions?: Array<Record<string, unknown>>;
        progress_steps?: AgentProgressStep[];
        reasoning_summary?: string | null;
      } = {};

      try {
        let assistantContent = '';
        lastStreamedContentRef.current = '';
        let streamHadError = false;
        let streamHadConfirmation = false;
        let transportLost = false;
        let runCancelled = false;
        const responseStart = Date.now();
        // Stamped on the first token so the committed bubble can split the
        // clock into working vs writing straight away. The backend persists
        // its own reading (chat_messages.ttft_ms) for the post-reload row —
        // this mirrors responseTimeMs, which is likewise client-measured
        // in-session and server-measured after a reload.
        let firstTokenAt: number | null = null;

        // Per-turn step tracking — reset each send
        const turnSteps: ActivityStep[] = [];
        // Structured plan snapshot for the committed message (the activity
        // store only keeps flattened strings for the ContextRail).
        let turnPlan: PlanStep[] = [];
        // Planner's top-level rationale for turnPlan, carried the same way.
        let turnPlanReasoning = '';
        let turnProgress: AgentProgressStep[] = [];
        let turnReasoning = '';
        // One entry per invocation: two parallel calls to the same tool used
        // to share a slot, so the second end read the first's start time.
        const toolStartTimes = new Map<string, number[]>();
        // Per-turn LLM token usage, captured from the `usage` SSE event that
        // fires just before `done`. Null until (and unless) it arrives.
        let turnTokenUsage: { input: number; output: number } | null = null;

        // Set streaming state in store for UI. streamingThreadId records
        // WHICH thread owns this live turn (CX5) — isStreaming etc. stay
        // global (single-flight is unchanged), but a thread-scoped consumer
        // can gate on streamingThreadId === its own activeThreadId so a
        // background turn's live tokens/citations don't render on whatever
        // thread the user has switched to.
        useChatStore.setState({
          isStreaming: true,
          streamingContent: '',
          streamingPageFilter: null,
          streamingSteps: [],
          streamingPlan: [],
          streamingPlanReasoning: '',
          streamingProgress: [],
          streamingReasoning: '',
          // Only "retrieving" when RAG is on; cleared on first token / context.
          isRetrievingRag: enableRAG,
          // Fresh turn — drop the previous turn's heartbeat reading.
          streamingElapsedMs: null,
          streamingPhase: 'accepted',
          streamingStatusDetail: null,
          streamingThreadId: turnThreadId,
        });

        // Render the in-flight turn as a real placeholder message in the
        // transcript (its live text/steps/citations are read from the
        // streaming store by AuiAssistantMessage). The placeholder is replaced
        // by the committed message on `done`, or removed at every early exit
        // below.
        if (isTurnDisplayed()) {
          const placeholder: ChatPageMessage = {
            runtimeId: assistantRuntimeId,
            source: 'optimistic',
            role: 'assistant',
            content: '',
            timestamp: Date.now(),
            isStreaming: true,
          };
          setMessages([...newMessages, placeholder]);
        }

        // Fresh turn — record the thread so Stop can finalize this run's
        // activity indicator. (No stop-flag reset needed: a previous turn's
        // stop target can't match this turn's claim.)
        if (currentThreadId && !preserveRunId) {
          // The previous turn's id is no longer a safe cancellation target
          // once this new producer owns the thread. Wait for this turn's
          // accepted frame before allowing Stop to issue a run command.
          delete runIdByThreadRef.current[currentThreadId];
        }
        activeRunThreadRef.current = currentThreadId || null;

        const streamAbort = new AbortController();
        abortControllerRef.current = streamAbort;

        await start(
          {
            onToken: (content) => {
              if (!isCurrentSession()) return;
              if (firstTokenAt === null) firstTokenAt = Date.now();
              assistantContent += content;
              lastStreamedContentRef.current = assistantContent;
              pendingStreamContentRef.current = assistantContent;
              if (streamingRafRef.current === null) {
                streamingRafRef.current = requestAnimationFrame(() => {
                  streamingRafRef.current = null;
                  if (pendingStreamContentRef.current !== null) {
                    useChatStore.setState({
                      streamingContent: pendingStreamContentRef.current,
                      isRetrievingRag: false,
                    });
                    pendingStreamContentRef.current = null;
                  }
                });
              }
            },
            onReasoningDelta: (content) => {
              if (!isCurrentSession()) return;
              turnReasoning = (turnReasoning + content).slice(
                0,
                MAX_REASONING_SUMMARY_CHARS
              );
              useChatStore.setState({ streamingReasoning: turnReasoning });
            },
            onHeartbeat: (elapsedMs) => {
              if (!isCurrentSession()) return;
              // The only progress signal during a long silent planner/LLM
              // phase — used to correct the live MessageTiming clock.
              useChatStore.setState({ streamingElapsedMs: elapsedMs });
            },
            onStatus: (phase, detail) => {
              if (!isCurrentSession()) return;
              if (harnessConnection.executionProvider === 'codex') {
                harnessConnection.receive(
                  { type: 'status', detail },
                  currentThreadId
                );
              }
              turnProgress = appendProgressStep(turnProgress, phase, detail);
              useChatStore.setState({
                streamingPhase: phase,
                streamingStatusDetail: detail ?? null,
                streamingProgress: [...turnProgress],
              });
            },
            onArtifactVersion: (ref) => {
              if (!isCurrentSession()) return;
              if (currentThreadId)
                void invalidateThreadArtifacts(currentThreadId, ref);
            },
            onRunId: (runId) => {
              if (!isCurrentSession()) return;
              if (
                !currentThreadId ||
                streamSliceOwner.current !== streamOwner
              ) {
                return;
              }
              runIdByThreadRef.current[currentThreadId] = runId;
              useAgentActivityStore.getState().setRunId(currentThreadId, runId);
              const stopPending = isStoppedByUser();
              if (harnessConnection.executionProvider === 'codex') {
                harnessConnection.receive(
                  {
                    type: stopPending ? 'stopping' : 'accepted',
                    runId,
                  },
                  currentThreadId
                );
              }
              // Stop can race the accepted frame while the server is still
              // opening the response. Once the producer gives us its exact
              // identity, issue the fenced command instead of losing the
              // durable stop behind the local abort.
              if (stopPending) {
                void requestDurableStop(currentThreadId, runId);
              }
            },
            onStreamId: (sid) => {
              if (!isCurrentSession()) return;
              if (!currentThreadId) return;
              streamIdByThreadRef.current[currentThreadId] = sid;
            },
            onApprovalRequired: (requestId) => {
              if (!isCurrentSession()) return;
              if (harnessConnection.executionProvider === 'codex') {
                void harnessConnection
                  .loadApproval(requestId, currentThreadId)
                  .catch((error) => {
                    console.error(
                      '[Chat] Could not load native request:',
                      error
                    );
                  });
              }
            },
            onConnectionLost: () => {
              if (!isCurrentSession()) return;
              if (harnessConnection.executionProvider === 'codex') {
                transportLost = true;
                harnessConnection.markConnectionLost(currentThreadId);
              } else if (currentThreadId) {
                // Without a thread there is no durable run to reattach to, so
                // in that case onError reports the failure as usual.
                transportLost = true;
                // The run stays 'running' (onError skips finishRun), so the
                // resume effect reattaches once this turn unwinds. Re-arm it
                // in case this activation already spent its one attempt.
                resumeTriedRef.current.delete(currentThreadId);
                lostTransportTurnRef.current[currentThreadId] =
                  userRuntimeId ?? null;
              }
            },
            onSeq: (seq) => {
              if (!isCurrentSession()) return;
              if (!currentThreadId) return;
              pendingSeqRef.current = {
                threadId: currentThreadId,
                seq,
                streamId: streamIdByThreadRef.current[currentThreadId],
              };
              if (seqRafRef.current === null) {
                seqRafRef.current = requestAnimationFrame(() => {
                  seqRafRef.current = null;
                  const p = pendingSeqRef.current;
                  pendingSeqRef.current = null;
                  if (p) {
                    useAgentActivityStore
                      .getState()
                      .setStreamSeq(
                        p.threadId,
                        p.seq,
                        streamIdByThreadRef.current[p.threadId]
                      );
                  }
                });
              }
            },
            onToolStart: (tool, args, callId) => {
              if (!isCurrentSession()) return;
              if (currentThreadId && !isReplayedPrefix?.()) {
                useAgentActivityStore
                  .getState()
                  .pushToolStart(currentThreadId, tool, callId);
              }
              // Per-turn tracking for inline activity strip
              const invocationKey = toolInvocationKey(tool, callId);
              toolStartTimes.set(invocationKey, [
                ...(toolStartTimes.get(invocationKey) ?? []),
                Date.now(),
              ]);
              turnSteps.push({
                ...(callId ? { id: callId } : {}),
                tool,
                label: toolLabel(tool),
                status: 'running',
                argsSummary: summarizeToolArgs(args),
                ...(args && typeof args === 'object' ? { args } : {}),
              });
              useChatStore.setState({
                streamingSteps: [...turnSteps],
                streamingStatusDetail: toolStatusLabel(tool, 'active'),
              });
            },
            onToolEnd: (tool, result, isError, callId) => {
              if (!isCurrentSession()) return;
              const remainsPending = isPendingToolResult(result, isError);
              const resultFailed = isFailedToolResult(result, isError);
              const replayedPrefix = isReplayedPrefix?.() ?? false;
              if (currentThreadId && !remainsPending && !replayedPrefix) {
                useAgentActivityStore
                  .getState()
                  .pushToolEnd(currentThreadId, tool, !resultFailed, callId);
              }
              if (!remainsPending && !replayedPrefix) {
                invalidateProjectDataForTool(tool, result, resultFailed);
                maybeAutoFocusCreatedNote(
                  tool,
                  result,
                  resultFailed,
                  currentThreadId || null
                );
              }
              // Update last matching running step for this tool
              // Newest-first, matching the newest running step settled below.
              const invocationKey = toolInvocationKey(tool, callId);
              const startTime = toolStartTimes.get(invocationKey)?.pop();
              const durationMs = startTime ? Date.now() - startTime : undefined;
              const idx = findRunningToolStepIndex(turnSteps, tool, callId);
              if (idx !== undefined) {
                turnSteps[idx] = {
                  ...turnSteps[idx],
                  status: remainsPending
                    ? 'running'
                    : resultFailed
                      ? 'error'
                      : 'done',
                  durationMs,
                  resultSummary: summarizeToolResult(result),
                  result,
                };
              }
              useChatStore.setState({
                streamingSteps: [...turnSteps],
                streamingStatusDetail: toolStatusLabel(
                  tool,
                  remainsPending ? 'active' : resultFailed ? 'error' : 'done'
                ),
              });
            },
            onRagContext: (contexts, pageFilter) => {
              if (!isCurrentSession()) return;
              console.log('[Agent] RAG contexts:', contexts.length);
              useChatStore.setState({
                streamingCitations: contexts,
                streamingPageFilter: pageFilter ?? null,
                isRetrievingRag: false,
                streamingStatusDetail: `Reading ${contexts.length} ${
                  contexts.length === 1 ? 'source' : 'sources'
                }`,
              });
            },
            onPlan: (steps, reasoning) => {
              if (!isCurrentSession()) return;
              // Structured copy for the inline transcript plan — keeps
              // tool/depends_on so status derivation works after commit.
              turnPlan = toTurnPlan(steps);
              turnPlanReasoning = reasoning;
              // Live copy for the in-flight transcript row (AuiStreamingBody)
              // — lets the plan render WHILE the turn streams, not only
              // after commit. Plan events fire once per run, not per token.
              useChatStore.setState({
                streamingPlan: [...turnPlan],
                streamingPlanReasoning: turnPlanReasoning,
                streamingStatusDetail: 'Working through the plan',
              });
              if (!currentThreadId) return;
              const items = toActivityPlanItems(steps);
              if (items.length > 0) {
                useAgentActivityStore
                  .getState()
                  .setPlan(currentThreadId, items);
              }
            },
            onUsage: (inputTokens, outputTokens) => {
              if (!isCurrentSession()) return;
              turnTokenUsage = { input: inputTokens, output: outputTokens };
            },
            onContextUsage: (usage) => {
              if (!isCurrentSession() || !turnThreadId) return;
              recordContextUsage(turnThreadId, usage);
            },
            onContextCompacted: (compaction) => {
              if (!isCurrentSession() || !turnThreadId) return;
              recordContextCompaction(turnThreadId, compaction);
            },
            onReflection: (_passed, _issues, _round, revising) => {
              if (!isCurrentSession()) return;
              if (!revising) return;
              assistantContent = '';
              lastStreamedContentRef.current = '';
              pendingStreamContentRef.current = '';
              useChatStore.setState({ streamingContent: '' });
            },
            onConfirmation: (threadId, confirmation, runId) => {
              if (!isCurrentSession()) return;
              streamHadConfirmation = true;
              const confirmationRunId =
                runId ??
                (currentThreadId
                  ? runIdByThreadRef.current[currentThreadId]
                  : undefined);
              if (currentThreadId && confirmationRunId) {
                runIdByThreadRef.current[currentThreadId] = confirmationRunId;
                useAgentActivityStore
                  .getState()
                  .setRunId(currentThreadId, confirmationRunId);
              }
              setPendingConfirmation({
                threadId,
                workspaceThreadId: currentThreadId || '',
                approvalId: crypto.randomUUID(),
                confirmation,
                // Only settled steps: the interrupted tool re-emits its own
                // tool_start on resume, so a carried 'running' step would
                // duplicate it.
                steps: turnSteps.filter((s) => s.status !== 'running'),
                plan: [...turnPlan],
                planReasoning: turnPlanReasoning || undefined,
                reasoningSummary: turnReasoning || undefined,
                progress: [...turnProgress],
                // Snapshot NOW — the streamHadConfirmation exit below clears
                // streamingCitations before the confirm stream starts.
                citations: useChatStore.getState().streamingCitations,
                pageFilter:
                  useChatStore.getState().streamingPageFilter ?? undefined,
                userRuntimeId,
                assistantRuntimeId,
                runId: confirmationRunId,
              });
            },
            onAuthRefreshAttempt: () => {
              if (!isCurrentSession()) return;
              if (
                authRecoveryAttemptRef.current === authRecoveryAttempt &&
                authRecoveryAttempt
              ) {
                authRecoveryAttempt.authRefreshStarted = true;
              }
            },
            onAuthRefreshSuccess: () => {
              if (!isCurrentSession()) return;
              if (
                authRecoveryAttemptRef.current === authRecoveryAttempt &&
                authRecoveryAttempt
              ) {
                authRecoveryAttempt.authRefreshStarted = false;
              }
            },
            onDone: (payload) => {
              if (!isCurrentSession()) return;
              console.log('[Agent] Stream complete');
              if (currentThreadId)
                void invalidateThreadArtifacts(currentThreadId);
              finishAuthRecoveryAttempt(authRecoveryAttempt);
              if (payload) {
                doneIds = payload;
              }
              if (currentThreadId) {
                if (harnessConnection.executionProvider === 'codex') {
                  harnessConnection.receive({ type: 'done' }, currentThreadId);
                }
                useAgentActivityStore
                  .getState()
                  .finishRun(currentThreadId, 'done');
              }
            },
            onError: (error, category, localFailure) => {
              if (!isCurrentSession()) return;
              console.error(
                '[Agent] Stream error:',
                error,
                category,
                localFailure
              );
              streamHadError = true;
              if (
                harnessConnection.executionProvider === 'codex' &&
                category === 'cancelled'
              ) {
                runCancelled = true;
                // The persisted RUN_CANCELLED event is terminal evidence that
                // Codex stopped; it is not a failed assistant response.
                harnessConnection.receive({ type: 'error' }, currentThreadId);
                if (currentThreadId) {
                  useAgentActivityStore
                    .getState()
                    .finishRun(currentThreadId, 'stopped');
                }
                finishAuthRecoveryAttempt(authRecoveryAttempt);
                return;
              }
              if (
                !transportLost &&
                harnessConnection.executionProvider === 'codex'
              ) {
                harnessConnection.receive({ type: 'error' }, currentThreadId);
              }
              if (currentThreadId && !transportLost) {
                useAgentActivityStore
                  .getState()
                  .finishRun(currentThreadId, 'error');
              }
              if (transportLost) {
                finishAuthRecoveryAttempt(authRecoveryAttempt);
                return;
              }
              if (
                localFailure === 'authentication_required' &&
                authRecoveryAttempt
              ) {
                beginAuthRecovery(authRecoveryAttempt);
                return;
              }
              finishAuthRecoveryAttempt(authRecoveryAttempt);
              // Show error as assistant message instead of blank bubble.
              // The server authored this failure, so its category wins; the
              // legacy client-side 'stream-error' is only the fallback for a
              // backend that does not send one yet (or a transport failure,
              // where the service deliberately reports no category).
              const errorMsg: ChatPageMessage = {
                runtimeId: crypto.randomUUID(),
                source: 'local-only',
                role: 'assistant',
                content: '',
                timestamp: Date.now(),
                error: {
                  message:
                    'This response failed to generate. Please try again.',
                  category: localFailure ?? category ?? 'stream-error',
                },
              };
              if (isTurnDisplayed())
                setMessages(
                  replacePreservingApproval([
                    ...withoutReplacementMarkers(newMessages),
                    errorMsg,
                  ])
                );
            },
          },
          streamAbort.signal
        );

        if (!isCurrentSession()) return;

        // Cancel any pending RAF flush — streaming is done
        if (streamingRafRef.current !== null) {
          cancelAnimationFrame(streamingRafRef.current);
          streamingRafRef.current = null;
        }
        flushPendingSeq();
        pendingStreamContentRef.current = null;

        // Don't append a normal message if stream errored or needs confirmation
        if (streamHadError || streamHadConfirmation) {
          // On a confirmation pause the placeholder must go (P4 re-introduces
          // it as an in-band approval part). On error, onError already replaced
          // the placeholder with the error bubble — leave it.
          if (streamHadConfirmation && !streamHadError && isTurnDisplayed()) {
            setMessages(replacePreservingApproval(newMessages));
          }
          if (streamHadConfirmation && currentThreadId) {
            // The stream really did end; the run is parked on the user, not
            // running. Leaving it 'running' kept the activity rail spinning
            // and let the resume effect fire the moment isLoading cleared.
            useAgentActivityStore
              .getState()
              .finishRun(currentThreadId, 'stopped');
          }
          resetStreamingTurnState();
          await reconcileUser(
            streamHadConfirmation
              ? 'confirmation-paused'
              : runCancelled
                ? 'run-cancelled'
                : transportLost
                  ? 'connection-lost'
                  : 'stream-error'
          );
          if (!isCurrentSession()) return;
          setIsLoading(false);
          return;
        }

        if (abandonTurn?.()) {
          if (isTurnDisplayed()) {
            setMessages(
              replacePreservingApproval(withoutReplacementMarkers(newMessages))
            );
          }
          resetStreamingTurnState();
          if (isCurrentSession() && turnThreadId) {
            await useChatStore.getState().refreshMessages(turnThreadId);
          }
          if (!isCurrentSession()) return;
          setIsLoading(false);
          activeRunThreadRef.current = null;
          return;
        }

        // Guard against empty content (no tokens received). Surface the failure
        // to the user instead of leaving an empty bubble — every "agent broke
        // upstream" failure (DNS, auth, model error) used to look identical from
        // the UI side.
        const finalContent = assistantContent || lastStreamedContentRef.current;
        const finalReasoningSummary =
          doneIds.reasoning_summary ?? turnReasoning;
        if (!finalContent.trim() && !finalReasoningSummary.trim()) {
          const lostRunGone = !isStoppedByUser() && !!failWhenEmpty?.();
          if (lostRunGone) {
            // The connection dropped without a terminal frame and the server
            // has neither an active run nor a persisted reply for this turn:
            // the generation failed, so say so instead of leaving the user's
            // message unanswered.
            const lostRunMessage: ChatPageMessage = {
              runtimeId: crypto.randomUUID(),
              source: 'local-only',
              role: 'assistant',
              content: '',
              timestamp: Date.now(),
              error: {
                message: 'This response failed to generate. Please try again.',
                category: 'stream-error',
              },
            };
            if (isTurnDisplayed())
              setMessages([
                ...withoutReplacementMarkers(newMessages),
                lostRunMessage,
              ]);
          } else if (!isStoppedByUser() && !quietWhenEmpty) {
            // A user-stop before the first token: just unwind quietly — no
            // error bubble for an answer the user chose not to wait for.
            const emptyResponseMessage: ChatPageMessage = {
              runtimeId: crypto.randomUUID(),
              source: 'local-only',
              role: 'assistant',
              content: '',
              timestamp: Date.now(),
              error: {
                message: 'No response was received. Please try again.',
                category: 'empty-response',
              },
            };
            if (isTurnDisplayed())
              setMessages([
                ...withoutReplacementMarkers(newMessages),
                emptyResponseMessage,
              ]);
          } else if (isTurnDisplayed()) {
            // Quiet/stopped unwind with no content: drop the placeholder so no
            // empty streaming bubble is left behind — but keep any pending
            // approval, which this path used to delete on every HITL pause.
            setMessages(
              replacePreservingApproval(withoutReplacementMarkers(newMessages))
            );
          }
          resetStreamingTurnState();
          if (isStoppedByUser()) {
            await reconcileAssistant(doneIds, 'stopped-before-token');
          } else {
            await reconcileUser('empty-response');
          }
          if (!isCurrentSession()) return;
          setIsLoading(false);
          if (isStoppedByUser()) stopTargetRef.current = null;
          activeRunThreadRef.current = null;
          return;
        }

        // After streaming completes, build final message.
        // Clear the streaming state BEFORE appending the final assistant message
        // so the virtual streaming bubble unmounts atomically with the real one
        // mounting. Otherwise the final message and the streaming bubble render
        // together during the (awaited) DB save window below.
        const responseTimeMs = Date.now() - responseStart;
        const wasStopped = isStoppedByUser();
        // The done payload carries the graph state's tool executions for the
        // WHOLE turn (parsed results, real durations) — richer than the live
        // SSE summaries and identical to what a reload shows. Prefer them so
        // the committed bubble renders tools even if a live tool_start/tool_end
        // frame was dropped on the wire (previously that left tools missing
        // until a page refresh). Fall back to live steps for legacy servers.
        const serverSteps = mapDbToolExecutions(
          doneIds.tool_executions as DbToolExecution[] | undefined
        );
        const finalTurnSteps =
          serverSteps && serverSteps.length > 0 ? serverSteps : [...turnSteps];
        // Capture the turn's RAG citations BEFORE the streaming state is
        // cleared below — they are attached to the committed message (so
        // inline [Doc N] refs keep resolving after the stream ends) and
        // persisted with the assistant row (so they survive reload).
        // On a user Stop, storeStopStreaming() has ALREADY wiped
        // streamingCitations out-of-band — handleStop snapshots them into
        // stopCitationsRef first, so a stopped RAG answer keeps its sources.
        const liveCitations = useChatStore.getState().streamingCitations;
        const turnCitations =
          liveCitations.length > 0
            ? liveCitations
            : wasStopped
              ? stopCitationsRef.current
              : liveCitations;
        stopCitationsRef.current = [];
        const finalAssistantMessage: ChatPageMessage = {
          runtimeId: assistantRuntimeId,
          source: 'optimistic',
          role: 'assistant',
          content: finalContent,
          timestamp: Date.now(),
          citations:
            turnCitations.length > 0
              ? turnCitations.map(normalizeCitation)
              : undefined,
          toolExecutions:
            finalTurnSteps.length > 0 ? finalTurnSteps : undefined,
          plan: turnPlan.length > 0 ? turnPlan : undefined,
          planReasoning: turnPlanReasoning || undefined,
          reasoningSummary:
            (doneIds.reasoning_summary ?? turnReasoning) || undefined,
          progressSteps:
            doneIds.progress_steps && doneIds.progress_steps.length > 0
              ? doneIds.progress_steps
              : turnProgress.length > 0
                ? turnProgress
                : undefined,
          metadata: {
            responseTimeMs,
            ...(firstTokenAt !== null
              ? { ttftMs: firstTokenAt - responseStart }
              : {}),
            ...(wasStopped ? { stopped: true } : {}),
            ...(finalTurnSteps.length > 0
              ? {
                  toolsUsed: finalTurnSteps.map((s) => s.label),
                }
              : {}),
            ...(turnCitations.length > 0
              ? { sourcesCount: turnCitations.length }
              : {}),
            ...(turnTokenUsage ? { tokenUsage: turnTokenUsage } : {}),
          },
        };
        if (isStoppedByUser()) stopTargetRef.current = null;
        activeRunThreadRef.current = null;

        resetStreamingTurnState();
        lastStreamedContentRef.current = '';

        // The BACKEND is the sole message writer (server-canonical): it
        // persisted both rows (user pre-stream, assistant before `done` —
        // full fidelity incl. tool_executions), so the client only reconciles
        // its optimistic bubble with the persisted id.
        const reconciledAssistantMessage = doneIds.assistant_message_id
          ? { ...finalAssistantMessage, id: doneIds.assistant_message_id }
          : finalAssistantMessage;
        // A turn that failed mid-stream and then recovered (the resume effect
        // re-attaches and commits the real answer) would otherwise render the
        // transient "Something went wrong" bubble ABOVE its own answer until
        // the next reload — the recovery snapshot includes it.
        const finalMessages = [
          ...newMessages.filter(
            (message) =>
              !(message.source === 'local-only' && message.error !== undefined)
          ),
          reconciledAssistantMessage,
        ];
        if (isTurnDisplayed() && !suppressCommit?.()) {
          setMessages(finalMessages);
        }

        // Conversation state is sidebar metadata only. The transcript remains
        // the Zustand canonical page plus this hook's local overlay.
        setConversations((prev) =>
          prev.map((conv) =>
            conv.id === currentConversationId
              ? {
                  ...conv,
                  messages: [],
                  previewText: finalContent,
                  messageCount: Math.max(
                    conv.messageCount ?? 0,
                    displayedMessages.length + 2
                  ),
                  updatedAt: Date.now(),
                }
              : conv
          )
        );
        await reconcileAssistant(doneIds, wasStopped ? 'stopped' : 'done');
      } catch (err) {
        if (!isCurrentSession()) return;
        // A user stop should never read as a failure. (streamMessage already
        // swallows AbortError, but guard here too in case the abort surfaces.)
        if (!isStoppedByUser()) {
          console.error('Failed to send message:', err);

          if (isTurnDisplayed())
            setMessages([
              ...withoutReplacementMarkers(newMessages),
              {
                runtimeId: crypto.randomUUID(),
                source: 'local-only',
                role: 'assistant',
                content: '',
                timestamp: Date.now(),
                error: {
                  message:
                    'Something went wrong sending your message. Please try again.',
                  category: 'exception',
                },
              },
            ]);
        }
        // onDone/onError never fired for a thrown transport error, so the
        // activity run stayed 'running' forever — the rail kept spinning and
        // recovery depended on the resume effect re-firing by accident.
        const failedRunThread = activeRunThreadRef.current ?? currentThreadId;
        if (failedRunThread && !keepRunOnFailure && !isStoppedByUser()) {
          transportFailureRef.current.add(failedRunThread);
        }
        if (failedRunThread && !keepRunOnFailure) {
          useAgentActivityStore
            .getState()
            .finishRun(
              failedRunThread,
              isStoppedByUser() ? 'stopped' : 'error'
            );
        }
        if (isStoppedByUser()) {
          await reconcileAssistant(doneIds, 'abort');
        } else {
          await reconcileUser('exception');
        }
      } finally {
        if (isCurrentSession()) {
          finishAuthRecoveryAttempt(authRecoveryAttempt);
          submitLockRef.current = false;
          setIsLoading(false);
          // A token that landed just before an exception can leave a scheduled
          // rAF behind; it would fire after this teardown and write stale
          // streamingContent back into the store. Scoped to the owner: the rAF
          // slot is shared, so cancelling it while a confirm stream owns the
          // slice would drop that stream's first flush.
          if (
            streamSliceOwner.current === streamOwner &&
            streamingRafRef.current !== null
          ) {
            cancelAnimationFrame(streamingRafRef.current);
            streamingRafRef.current = null;
          }
          if (streamSliceOwner.current === streamOwner) {
            flushPendingSeq();
          }
          if (streamSliceOwner.current === streamOwner) {
            pendingStreamContentRef.current = null;
          }
          // Only tear the slice down if nothing newer claimed it. On a
          // confirmation pause the awaits above hand the user a live approval
          // card; approving starts the confirm stream, and an unconditional wipe
          // here orphaned it — streaming UI gone, carried citations lost,
          // composer unlocked into a second concurrent SSE writer.
          if (streamSliceOwner.current === streamOwner) {
            resetStreamingTurnState();
          }
          if (streamSliceOwner.current === streamOwner) {
            // Same ownership rule: these refs are shared with the confirm
            // stream; a newer owner's state must not be torn down here.
            lastStreamedContentRef.current = '';
          }
          if (stopTargetRef.current === streamOwner) {
            stopTargetRef.current = null;
          }
          activeRunThreadRef.current = null;
        }
      }
    },
    [
      flushPendingSeq,
      beginAuthRecovery,
      finishAuthRecoveryAttempt,
      setMessages,
      setConversations,
      enableRAG,
      invalidateProjectDataForTool,
      maybeAutoFocusCreatedNote,
      setPendingConfirmation,
      requestDurableStop,
      harnessConnection,
      displayedMessages.length,
      invalidateThreadArtifacts,
    ]
  );

  const handleSubmit = useCallback(
    async (
      contentOverride?: string,
      historyOverride?: ChatPageMessage[],
      supersedesClientMessageId?: string,
      attachmentIds?: string[],
      attachments?: MessageAttachment[],
      branchIntent?: PdfBranchIntent
    ) => {
      // This identity must be captured before the stream's token refresh can
      // synchronously emit SIGNED_OUT and clear the auth store.
      if (!ownsRenderedSession()) return;
      const rawContent =
        typeof contentOverride === 'string' ? contentOverride : input;
      // A regenerate or edit (`historyOverride`) never owns the composer
      // draft: whatever the user is typing stays put whether the send is
      // accepted or rejected. A new turn does: the composer has already
      // cleared its text, so a rejection puts it back (unless the user has
      // started typing again) and always says why, instead of dropping it.
      const ownsDraft = !historyOverride;
      const rejectSend = (message: string): void => {
        toast.error(message);
        if (ownsDraft && !inputValueRef.current && rawContent.trim()) {
          setInput(rawContent);
        }
      };
      if (pdfSubmissionBlocked) {
        rejectSend(
          'Wait for PDF access and branch history to load before sending.'
        );
        return;
      }
      const branchState = useChatStore.getState();
      const branchThreadId = branchState.currentThreadId;
      const branchPage = branchThreadId
        ? branchState.messagePagination[branchThreadId]
        : undefined;
      if (
        branchPage?.message_branching &&
        (!pdfContext ||
          pdfContext.documentId !== branchPage.branch_document_id ||
          branchPage.selectingBranch ||
          branchState.messageFreshness[branchThreadId!] !== 'fresh')
      ) {
        rejectSend('Reload this PDF chat before sending.');
        return;
      }
      if (
        pdfContext &&
        branchThreadId &&
        (!branchPage ||
          (!branchPage.message_branching &&
            (branchState.messages[branchThreadId]?.length ?? 0) > 0))
      ) {
        rejectSend('Start a new PDF chat to use this document.');
        return;
      }
      if (
        branchIntent &&
        (!branchPage?.message_branching ||
          branchIntent.selectedHeadMessageId !==
            branchPage.selected_message_id ||
          !branchState.messages[branchThreadId!]?.some(
            (message) =>
              message.id === branchIntent.replacedMessageId &&
              message.parent_message_id === branchIntent.parentMessageId
          ))
      ) {
        rejectSend('Reload this branch before editing or retrying.');
        return;
      }
      const branchParent = branchIntent
        ? branchIntent.parentMessageId
        : (branchPage?.selected_message_id ?? null);
      if (searchParams.get('pdfDocumentId') != null) {
        rejectSend('Resolve or dismiss the PDF request before sending.');
        return;
      }
      if (pdfContext && harnessConnection.executionProvider !== 'nous') {
        rejectSend('Select NOUS to ask about this PDF.');
        return;
      }
      if (
        pdfContext &&
        attachmentIds?.some((id) => id !== pdfContext.documentId)
      ) {
        rejectSend('Remove other attachments before asking about one PDF.');
        return;
      }
      const turnAttachmentIds = pdfContext
        ? [pdfContext.documentId]
        : attachmentIds;
      const ownerUserId = useAuthStore.getState().user?.id;
      const isCurrentSession = captureChatSession();
      if (!rawContent.trim()) return;
      if (submitLockRef.current || isBusy) {
        rejectSend(
          confirmationBelongsToThread(pendingConfirmation, activeThreadId)
            ? 'Approve or reject the pending action before sending.'
            : 'Wait for the current reply to finish before sending.'
        );
        return;
      }
      if (!harnessConnection.canSend) {
        rejectSend(
          harnessConnection.disabledReason ??
            'The selected agent can’t take a message right now.'
        );
        return;
      }
      // Edit/regenerate already contains the persisted quotation. Only a new
      // composer turn owns the current transient PDF selection.
      const quoteContext =
        !historyOverride && pdfContext?.selectionQuote ? pdfContext : null;
      const content = quoteContext
        ? composePdfQuestion(rawContent, quoteContext.selectionQuote!)
        : rawContent.trim();
      const originalDraft = quoteContext ? rawContent : content;
      submitLockRef.current = true;
      // Stop must also cover the first-send setup awaits before runStreamTurn
      // installs the live stream controller.
      const preflightAbort = new AbortController();
      abortControllerRef.current = preflightAbort;
      const preflightOwner = {
        threadId: useChatStore.getState().currentThreadId,
        contextKey: draftContextKey,
      };
      const preflightDraftContextKey = draftContextKey;
      const currentPreflightContextKey = (): string =>
        chatDraftContextKey(
          useAuthStore.getState().user?.id,
          draftWorkspaceIdRef.current,
          initialRouteOwnsDraft
            ? authRecoveryRoute?.isNewChatIntent
              ? null
              : (authRecoveryRoute?.threadId ??
                useChatStore.getState().currentThreadId ??
                null)
            : (useChatStore.getState().currentThreadId ?? null)
        );
      const ownsPreflight = (): boolean =>
        isCurrentSession() &&
        useAuthStore.getState().user?.id === ownerUserId &&
        useChatStore.getState().currentThreadId === preflightOwner.threadId &&
        currentPreflightContextKey() === preflightOwner.contextKey;
      const abandonPreflight = (): void => {
        if (!isCurrentSession()) return;
        setIsLoading(false);
        submitLockRef.current = false;
        stopTargetRef.current = null;
      };
      const rollbackPreflight = (): void => {
        if (!ownsPreflight()) {
          abandonPreflight();
          return;
        }
        setMessages(messages);
        pendingPreflightDraftsRef.current.delete(preflightDraftContextKey);
        pendingPreflightDraftsRef.current.delete(preflightOwner.contextKey);
        if (ownsDraft) setInput(originalDraft);
        abandonPreflight();
      };
      const preflightWasSuperseded = (): boolean => {
        if (preflightAbort.signal.aborted) return true;
        if (pdfContextRef.current !== pdfContext) {
          rollbackPreflight();
          return true;
        }
        if (
          pdfContext &&
          branchThreadId &&
          (useChatStore.getState().messagePagination[branchThreadId]
            ?.selectingBranch ||
            useChatStore.getState().messagePagination[branchThreadId]
              ?.selected_message_id !== branchPage?.selected_message_id)
        ) {
          rollbackPreflight();
          return true;
        }
        if (ownsPreflight()) return false;
        abandonPreflight();
        return true;
      };
      // A cold-load confirmation probe still in flight is now stale: whatever
      // interrupt it might replay predates this turn, and the server abandons
      // it when the new send arrives. Left running, its late confirmation
      // frame armed a phantom approval card and locked the composer.
      probeAbortRef.current?.abort();
      // A new turn supersedes any earlier lost turn on this thread: its
      // resume must not judge the new turn against the old one's user row.
      const submitThreadId = useChatStore.getState().currentThreadId;
      if (submitThreadId) delete lostTransportTurnRef.current[submitThreadId];
      try {
        // Create the idempotency/runtime identity before the optimistic bubble.
        // The backend stores this on the user row and derives the assistant row's
        // client id with the same UUIDv5 contract below.
        const turnClientMessageId = crypto.randomUUID();
        const assistantRuntimeId = uuidv5(
          `nous-assistant:${turnClientMessageId}`,
          uuidv5.URL
        );
        const userMessage: ChatPageMessage = {
          runtimeId: turnClientMessageId,
          // Same value as runtimeId here, but recorded explicitly so an edit of
          // this still-optimistic turn can supersede it without guessing.
          clientMessageId: turnClientMessageId,
          source: 'optimistic',
          role: 'user',
          content,
          timestamp: Date.now(),
          ...(supersedesClientMessageId || branchIntent
            ? {
                replacesClientMessageId:
                  supersedesClientMessageId ??
                  branchState.messages[branchThreadId!]?.find(
                    (message) => message.id === branchIntent?.replacedMessageId
                  )?.client_message_id ??
                  branchIntent?.replacedMessageId,
              }
            : {}),
          ...(attachments && attachments.length > 0 ? { attachments } : {}),
        };

        // CX2: build the turn from the RECONCILED view (local ∪ store) — the
        // local array is empty during the lazy-load window after a thread
        // switch, and submitting from it silently dropped the whole history.
        const requestHistory = historyOverride ?? displayedMessages;
        const requestMessages = [...requestHistory, userMessage];
        // Local state contains only rows the canonical page has not yet
        // absorbed. A retry/next send clears local-only error rows while keeping
        // still-unreconciled optimistic identities visible. Regeneration passes
        // an explicit history prefix, so optimistic rows after its cutoff must
        // not leak back into the regenerated request or local overlay.
        const retainedRuntimeIds = historyOverride
          ? new Set(requestHistory.map((message) => message.runtimeId))
          : null;
        const newMessages = [
          ...messages.filter(
            (message) =>
              // A send the server rejected stays until the user retries or
              // edits it (GOO-772); it is local-only, so never sent as history.
              (message.source === 'optimistic' ||
                message.sendFailed !== undefined) &&
              (!retainedRuntimeIds || retainedRuntimeIds.has(message.runtimeId))
          ),
          userMessage,
        ];
        setMessages(newMessages);
        if (ownsDraft) {
          setInput('');
          // The optimistic clear above must not erase the originating
          // context's draft before a Stop/preflight failure can restore it. A
          // later switch to another context never reads this entry.
          pendingPreflightDraftsRef.current.set(
            preflightDraftContextKey,
            originalDraft
          );
        }
        setIsLoading(true);
        preflightAbort.signal.addEventListener('abort', rollbackPreflight, {
          once: true,
        });

        // Create new thread if needed (when no active conversation).
        // Read from ref first (synchronous, immune to React batching), then
        // state, then Zustand store as final fallback.
        let currentConversationId = useChatStore.getState().currentThreadId;
        let currentThreadId = currentConversationId;
        let activeWorkspaceId = workspace?.id ?? dbConversation?.workspace_id;

        if (!currentConversationId) {
          try {
            // Warm-start resolves dbConversation off the paint path. A user can
            // begin a fresh chat before that request settles, so recover it here
            // before creating the thread instead of streaming with no thread ID.
            let threadConversation = dbConversation;
            if (!threadConversation) {
              if (!activeWorkspaceId) {
                const defaultWorkspace =
                  await workspaceService.getOrCreateDefaultWorkspace(
                    useAuthStore.getState().user?.id ?? null
                  );
                if (preflightWasSuperseded()) return;
                activeWorkspaceId = defaultWorkspace.id;
              }
              threadConversation =
                await workspaceService.getOrCreateDefaultConversation(
                  activeWorkspaceId
                );
              if (preflightWasSuperseded()) return;
            }

            if (preflightWasSuperseded()) return;
            const dynamicTitle = generateConversationTitle(content);
            const newThread = await workspaceService.createThread(
              buildThreadCreateRequest({
                conversationId: threadConversation.id,
                title: dynamicTitle,
                projectId: boundProjectId,
              })
            );
            if (preflightWasSuperseded()) return;

            // Register in the chat store: the binding selectors and
            // setThreadProjectBinding read store.threads, and without this the
            // thread is invisible there until the next full loadThreads — a
            // project attached to it would be silently dropped from the UI.
            useChatStore.getState().registerThread(newThread);

            currentConversationId = newThread.id;
            currentThreadId = newThread.id;
            preflightOwner.threadId = newThread.id;
            preflightOwner.contextKey = chatDraftContextKey(
              ownerUserId,
              draftWorkspaceIdRef.current,
              newThread.id
            );

            const newConv: ChatConversation = {
              id: newThread.id,
              title: newThread.title || dynamicTitle,
              messages: [],
              createdAt: Date.now(),
              updatedAt: Date.now(),
              threadId: newThread.id,
              conversationId: newThread.conversation_id,
              previewText: content,
              messageCount: 1,
            };

            setConversations((prev) => [newConv, ...prev]);
            if (pdfContext)
              onPdfThreadCreated?.(newThread.id, boundProjectId ?? null);
            useChatStore.getState().setCurrentThread(newConv.id);
            queueMicrotask(() => {
              if (
                preflightAbort.signal.aborted ||
                !ownsPreflight() ||
                useChatStore.getState().currentThreadId !== newThread.id
              ) {
                return;
              }
              if (navigateToThread) {
                navigateToThread(newThread.id);
              } else {
                router.replace(getSelectedThreadUrl(newThread.id));
              }
            });
            console.log('[Chat] Created new thread:', newThread.id);
          } catch (error) {
            if (preflightWasSuperseded()) return;
            console.error('[Chat] Failed to create thread:', error);
            // Roll back the optimistic turn: the user message was appended and
            // the composer cleared before this call. Without this the bubble
            // ghosts (never sent, gone on reload) and the typed text is lost.
            // Restore both and tell the user, so they can retry.
            rollbackPreflight();
            toast.error('Could not start the conversation. Please try again.');
            return;
          }
        }

        if (preflightWasSuperseded()) return;

        if (!currentThreadId) {
          rollbackPreflight();
          return;
        }

        pendingPreflightDraftsRef.current.delete(preflightDraftContextKey);
        pendingPreflightDraftsRef.current.delete(preflightOwner.contextKey);

        const authRecoveryAttempt: StreamAuthRecoveryAttempt = {
          attemptId: crypto.randomUUID(),
          ownerUserId: ownerUserId ?? null,
          threadId: currentThreadId ?? '',
          promptStaged: false,
          authRefreshStarted: false,
          navigationStarted: false,
        };
        if (ownerUserId && currentThreadId) {
          authRecoveryAttempt.promptStaged = stageChatAuthRecovery({
            attemptId: authRecoveryAttempt.attemptId,
            ownerUserId,
            threadId: currentThreadId,
            prompt: originalDraft,
          });
        }
        authRecoveryAttemptRef.current = authRecoveryAttempt;

        // Stream via Agent (LangGraph) backend.
        // The workspace thread IS the agent thread (server-canonical).
        const existingAgentThreadId = currentThreadId || undefined;
        console.log(
          '[Chat] Starting agent stream, workspace thread:',
          currentThreadId,
          'agent thread:',
          existingAgentThreadId
        );

        if (currentThreadId) {
          useAgentActivityStore
            .getState()
            .startRun(currentThreadId, deriveAgentName(), deriveTask(content));
        }

        let accepted = false;
        let completed = false;
        let failed = false;
        // Set only when the server never accepted the turn: the HTTP status
        // of a rejection, or 0 when the request got no response (GOO-772).
        let rejectedStatus: number | undefined;
        try {
          await runStreamTurn({
            currentThreadId,
            currentConversationId,
            newMessages,
            assistantRuntimeId,
            authRecoveryAttempt,
            start: async (streamCallbacks, signal) => {
              try {
                await agentChatService.streamMessage(
                  {
                    messages: requestMessages
                      .filter((message) => message.source !== 'local-only')
                      .map((m, i, agentMessages) => ({
                        role: m.role,
                        content: m.content,
                        // Idempotency key rides on the user turn being sent (the
                        // last message) — server-canonical only.
                        ...(turnClientMessageId &&
                        i === agentMessages.length - 1 &&
                        m.role === 'user'
                          ? { client_message_id: turnClientMessageId }
                          : {}),
                      })),
                    page_context: {
                      type: boundProjectId ? 'project' : 'chat',
                      ...(activeWorkspaceId && {
                        workspace_id: activeWorkspaceId,
                      }),
                      ...(boundProjectId && {
                        project_id: boundProjectId,
                        project_name: resolvedProjectName || '',
                      }),
                      // The project is bound to the WORKSPACE thread, but this
                      // stream runs on a separate agent thread. The backend uses
                      // this id to resolve (and durably adopt) the bound project
                      // when the URL param has been dropped by thread navigation.
                      ...(currentThreadId && {
                        metadata: { workspace_thread_id: currentThreadId },
                      }),
                    },
                    use_rag: pdfContext ? true : enableRAG,
                    ...(pdfContext
                      ? {
                          document_only: true,
                          branch_document_id: pdfContext.documentId,
                          parent_message_id: branchParent,
                          ...(!branchIntent && pdfContext.selectionPageRange
                            ? {
                                selection_page_range:
                                  pdfContext.selectionPageRange,
                              }
                            : { page_filter_model: 'cohere' }),
                        }
                      : {}),
                    thread_id: existingAgentThreadId,
                    ...(harnessConnection.executionProvider === 'codex' && {
                      execution_provider: 'codex',
                      device_id: harnessConnection.deviceId,
                      workspace_id: harnessConnection.workspaceId,
                    }),
                    // Documents the composer uploaded for this turn. The server
                    // links them to the user row it persists and drops any the
                    // caller's org does not own.
                    ...(turnAttachmentIds && turnAttachmentIds.length > 0
                      ? { attachment_ids: turnAttachmentIds }
                      : {}),
                    // Edit-and-resend turns only: omitted entirely otherwise (and
                    // when the edited turn was never persisted with a cmid).
                    ...(supersedesClientMessageId && !pdfContext
                      ? {
                          supersedes_client_message_id:
                            supersedesClientMessageId,
                        }
                      : {}),
                  },
                  {
                    ...streamCallbacks,
                    onRunId: (id) => {
                      accepted = true;
                      streamCallbacks.onRunId?.(id);
                    },
                    onDone: (payload) => {
                      completed = true;
                      streamCallbacks.onDone?.(payload);
                    },
                    onError: (...args) => {
                      failed = true;
                      // The service sets args[3] only for an HTTP-level
                      // failure, before any frame. 401 belongs to sign-in
                      // recovery, which keeps the text itself and sends the
                      // user to /login.
                      if (args[3] !== 401) rejectedStatus = args[3];
                      streamCallbacks.onError?.(...args);
                    },
                  },
                  signal
                );
              } catch (error) {
                failed = true;
                // Thrown only when the request got no response at all.
                if (error instanceof AgentStreamRequestFailed) {
                  rejectedStatus = 0;
                }
                throw error;
              }
            },
          });
          if (rejectedStatus !== undefined && ownsPreflight()) {
            // The server never accepted this turn: keep it as a failed bubble
            // with Retry and Edit instead of the "response failed" bubble, and
            // never lose the text (GOO-772). The composer gets it back only
            // when empty, so a newer draft is never overwritten.
            const notSent = sendRejectedMessage(rejectedStatus);
            toast.error(notSent);
            // No response means no run: there is nothing for the resume
            // effect to recover, and its replay would overwrite the bubble.
            transportFailureRef.current.delete(currentThreadId);
            const {
              clientMessageId: _neverStored,
              replacesClientMessageId: _noLongerReplacing,
              ...unsent
            } = userMessage;
            const failedBubble: ChatPageMessage = {
              ...unsent,
              source: 'local-only',
              sendFailed: { message: notSent },
            };
            setMessages(
              withoutReplacementMarkers(newMessages).map((message) =>
                message.runtimeId === userMessage.runtimeId
                  ? failedBubble
                  : message
              )
            );
            if (ownsDraft && !inputValueRef.current) setInput(originalDraft);
          }
          if (quoteContext && ownsPreflight()) {
            // Durable acceptance means the canonical user turn already owns
            // this quote, including when generation subsequently stops/fails.
            if (accepted || (completed && !failed)) {
              onPdfSelectionConsumed?.(quoteContext);
            } else if (
              !accepted &&
              pdfContextRef.current === quoteContext &&
              !inputValueRef.current
            ) {
              setInput(originalDraft);
            }
          }
        } finally {
          if (isCurrentSession()) submitLockRef.current = false;
        }
      } catch (err) {
        if (!isCurrentSession()) return;
        // A throw between lock-set and the inner try/finally used to leave
        // the lock stuck true (Send dead until remount). Reset and rethrow.
        submitLockRef.current = false;
        setIsLoading(false);
        throw err;
      } finally {
        preflightAbort.signal.removeEventListener('abort', rollbackPreflight);
        if (abortControllerRef.current === preflightAbort) {
          abortControllerRef.current = null;
        }
      }
    },
    [
      ownsRenderedSession,
      input,
      isBusy,
      pendingConfirmation,
      activeThreadId,
      draftContextKey,
      initialRouteOwnsDraft,
      authRecoveryRoute?.isNewChatIntent,
      authRecoveryRoute?.threadId,
      messages,
      displayedMessages,
      setMessages,
      setInput,
      dbConversation,
      workspace,
      setConversations,
      router,
      navigateToThread,
      enableRAG,
      pdfContext,
      pdfSubmissionBlocked,
      onPdfSelectionConsumed,
      onPdfThreadCreated,
      searchParams,
      boundProjectId,
      resolvedProjectName,
      runStreamTurn,
      harnessConnection,
    ]
  );

  const handleStop = useCallback(() => {
    if (!ownsRenderedSession()) return;
    // Stop during a confirmation continuation has no main-stream active ref;
    // use the pending gate's workspace thread while the confirm lock owns the
    // producer. The parked (legacy) confirmation path stays no-body below.
    const runThread =
      activeRunThreadRef.current ??
      (confirmLockRef.current
        ? pendingConfirmation?.workspaceThreadId || null
        : null);
    const normalRunStop = Boolean(
      runThread && (!pendingConfirmation || confirmLockRef.current)
    );
    const activityRun = runThread
      ? useAgentActivityStore.getState().runs[runThread]
      : undefined;
    const expectedRunId = runThread
      ? (runIdByThreadRef.current[runThread] ??
        activityRun?.runId ??
        pendingConfirmation?.runId)
      : undefined;
    if (
      harnessConnection.executionProvider === 'codex' &&
      normalRunStop &&
      runThread
    ) {
      harnessConnection.receive({ type: 'stopping' }, runThread);
      if (expectedRunId) {
        void requestDurableStop(runThread, expectedRunId);
      } else {
        // Acceptance may reach the browser before it carries the durable run
        // id. Keep observing and retain Stop intent; onRunId will issue the
        // fenced cancellation once that identity arrives.
        stopTargetRef.current = streamSliceOwner.current;
      }
      // Keep observing: the request may lose a completion race, and only the
      // persisted terminal event can say whether Codex stopped or completed.
      return;
    }

    // For the native in-process path Stop aborts the reader immediately. Mark
    // it first so the local completion path preserves the stopped partial.
    stopTargetRef.current = streamSliceOwner.current;
    stopCitationsRef.current = useChatStore.getState().streamingCitations;
    if (normalRunStop && runThread && expectedRunId) {
      // Issue the durable command before aborting the local transport. The
      // activity rail stays running until the producer's `cancelled` ACK is
      // observed; a failed or timed-out command remains visibly retryable.
      void requestDurableStop(runThread, expectedRunId);
    }
    abortControllerRef.current?.abort();
    abortControllerRef.current = null;

    // A parked confirmation has no live graph task for AbortController to
    // cancel. Close its durable run explicitly; if confirmation execution has
    // already started, aborting that live stream owns terminal cleanup.
    if (pendingConfirmation && !confirmLockRef.current) {
      const isCurrentSession = captureChatSession();
      void agentChatService
        .cancelPendingConfirmation(pendingConfirmation.threadId)
        .then(() => {
          if (isCurrentSession())
            setPendingConfirmation(null, pendingConfirmation.workspaceThreadId);
        })
        .catch((error) => {
          if (!isCurrentSession()) return;
          // Stop is locally authoritative: the user's intent stands even when
          // the durable cancel loses a race (409 once the graph resumed). The
          // per-turn stop target can't leak into later turns, so there is
          // nothing to un-set here — round-3 M2, resolved by design.
          console.error('[Chat] Failed to cancel pending confirmation:', error);
          toast.error('Could not stop this action. Please try again.');
        });
    } else {
      setPendingConfirmation(
        null,
        pendingConfirmation?.workspaceThreadId ?? null
      );
    }

    // Keep a parked confirmation visible until the durable cancellation wins.
    // A failed request remains retryable instead of reporting a false Stop.

    // The store-driven streaming path (used by the non-cloud chat) finalizes
    // through its own action; keep that contract intact.
    if (storeIsStreaming) {
      storeStopStreaming();
    }
  }, [
    ownsRenderedSession,
    pendingConfirmation,
    setPendingConfirmation,
    requestDurableStop,
    harnessConnection,
    storeIsStreaming,
    storeStopStreaming,
  ]);

  // ---- Resume an in-flight stream on mount / thread switch ----
  // If the activity store still records a running run for the displayed
  // thread (e.g. the page remounted mid-stream), reattach to the backend's
  // buffered stream and replay the turn (from seq 0, or after the cursor for
  // Codex) through the exact same callbacks/commit path as a live submit;
  // frames at or below the saved cursor rebuild content but skip side effects.
  useEffect(() => {
    const threadId = activeThreadId;
    if (!threadId || isLoading) return;
    // A pending confirmation means the graph is deliberately parked waiting
    // for this user — not an interrupted stream to recover. Resuming here
    // fired on every HITL pause: it rendered a phantom "Thinking" bubble
    // under the card, its empty replay wiped the card, and its 204 closed the
    // activity rail while the graph was still interrupted.
    if (pendingConfirmation) return;
    if (useChatStore.getState().isStreaming) return;
    const run = useAgentActivityStore.getState().runs[threadId];
    const recoverableTransportFailure =
      run?.state === 'error' && transportFailureRef.current.has(threadId);
    if (!run || (run.state !== 'running' && !recoverableTransportFailure)) {
      return;
    }
    if (resumeTriedRef.current.has(threadId)) return;
    resumeTriedRef.current.add(threadId);
    transportFailureRef.current.delete(threadId);
    const handedOff = handedOffRunRef.current.delete(threadId);
    // Set only when this resume follows a NOUS turn whose stream ended with
    // no terminal frame (undefined otherwise).
    const lostTurn = lostTransportTurnRef.current[threadId];
    delete lostTransportTurnRef.current[threadId];
    let lostRunGone = false;
    console.log('[Chat] Resuming in-flight agent stream:', threadId);
    // ponytail: messages is the snapshot at effect time — if thread history
    // is still loading, the resumed commit appends to a stale list; a
    // reload reconciles from the server-persisted rows.
    let replayGapSeen = false;
    // Cursor the earlier mount had already applied; the replay below starts
    // at 0 to rebuild this turn's content, and frames up to here are repeats
    // for everything outside the turn (activity store, tool side effects).
    let savedCursor = Math.max(
      run.streamSeq ?? 0,
      pendingSeqRef.current?.threadId === threadId
        ? pendingSeqRef.current.seq
        : 0
    );
    let replayingPrefix = false;
    let lastProcessedSeq = 0;
    let handOffUnsettled = false;
    void runStreamTurn({
      currentThreadId: threadId,
      currentConversationId: threadId,
      newMessages: messages,
      assistantRuntimeId: `resume:${threadId}:${run.startedAt}`,
      quietWhenEmpty: true,
      failWhenEmpty: () => lostRunGone,
      suppressCommit: () => replayGapSeen,
      isReplayedPrefix: () => replayingPrefix,
      abandonTurn: () => handOffUnsettled,
      keepRunOnFailure: true,
      preserveRunId: true,
      start: async (streamCallbacks, signal) => {
        // The buffer trims old frames: if the replay starts past our cursor,
        // whatever we rebuild locally is missing a prefix of the answer. The
        // server rows are complete, so mark the thread stale and let the
        // reconcile that follows this turn replace the overlay wholesale.
        // This turn starts with an empty answer (runStreamTurn begins every
        // turn at ''), so a replay that starts past seq 0 can only rebuild the
        // tail. Until a frame has actually been processed by this turn, ask
        // for the whole ledger; afterwards (retries) the cursor is exact.
        let turnProcessedFrame = false;
        const gapAwareCallbacks: AgentStreamCallbacks = {
          ...streamCallbacks,
          onSeq: (seq) => {
            turnProcessedFrame = true;
            lastProcessedSeq = seq;
            replayingPrefix = seq <= savedCursor;
            streamCallbacks.onSeq?.(seq);
          },
          onRunId: (runId) => {
            // The saved cursor belongs to the run this effect started from.
            // If the replay is a different (newer) run, the backend serves it
            // from its start and none of its frames were handled here. The
            // `id:` line of the accepted frame fires onSeq before this, so
            // clear the flag that seq just set as well.
            if (run.runId !== undefined && runId !== run.runId) {
              savedCursor = 0;
              replayingPrefix = false;
            }
            streamCallbacks.onRunId?.(runId);
          },
          onReplayGap: (firstSeq, expectedSeq) => {
            if (signal.aborted) return;
            console.warn(
              `[Chat] Resume replay gap: buffer starts at ${firstSeq}, expected ${expectedSeq}`
            );
            replayGapSeen = true;
            useChatStore.getState().markMessagesStale(threadId);
          },
        };
        // A reattach can be killed by an idle proxy long before the run
        // itself is done (the resume path emits no heartbeats during silent
        // planner phases). One failure used to be terminal for the whole
        // activation; retry with backoff, always from the furthest point this
        // turn reached so a retry never replays what already committed.
        let lastError = 'Stream resume failed';
        for (let attempt = 0; attempt < RESUME_MAX_ATTEMPTS; attempt += 1) {
          if (signal.aborted) return;
          if (attempt > 0) {
            await new Promise((resolve) =>
              setTimeout(resolve, RESUME_BACKOFF_MS[attempt - 1])
            );
            if (signal.aborted) return;
          }
          const latestRun =
            useAgentActivityStore.getState().runs[threadId] ?? run;
          // onSeq defers its store write through a rAF, which a backgrounded
          // tab may never run — read the pending cursor too, or a retry
          // replays frames this turn already processed.
          const pendingSeq =
            pendingSeqRef.current?.threadId === threadId
              ? pendingSeqRef.current.seq
              : 0;
          if (harnessConnection.executionProvider === 'codex') {
            harnessConnection.receive({ type: 'reconciling' }, threadId);
          }
          const res = await agentChatService.resumeStream(
            threadId,
            harnessConnection.executionProvider === 'codex'
              ? Math.max(latestRun.streamSeq ?? 0, pendingSeq)
              : // The store cursor is not this turn's position: it can trail
                // it (rAF never runs in a background tab) or sit ahead of it
                // (it never drops below the earlier mount's cursor while this
                // turn replays the prefix), so retry from the last seq THIS
                // turn processed.
                turnProcessedFrame
                ? lastProcessedSeq
                : 0,
            gapAwareCallbacks,
            signal,
            harnessConnection.executionProvider === 'codex'
              ? latestRun.runId
              : latestRun.streamId
          );
          if (signal.aborted) return;
          if (res.status === 'idle') {
            if (harnessConnection.executionProvider === 'codex') {
              // A missing active pointer is not proof that the external run
              // completed. Keep the visible outcome unknown until replay has
              // delivered a persisted terminal event.
              harnessConnection.markConnectionLost(threadId);
              return;
            }
            if (lostTurn !== undefined && !turnProcessedFrame) {
              // The live stream for this turn dropped without a terminal
              // frame and the server now has no active run (e.g. the worker
              // died). Reconcile from the server, which is the sole persisted
              // writer: a persisted reply is shown as-is, otherwise the turn
              // failed and must say so rather than finish silently.
              const refreshed = await useChatStore
                .getState()
                .refreshMessages(threadId);
              if (signal.aborted) return;
              const verdict = refreshed
                ? persistedReplyVerdict(threadId, lostTurn)
                : 'unknown';
              if (verdict === 'unknown') {
                // The refresh failed or was superseded, or this turn's user
                // row is not in the loaded page: no verdict from stale rows.
                // Settle as before and let a later load reconcile the thread.
                useChatStore.getState().markMessagesStale(threadId);
                useAgentActivityStore.getState().finishRun(threadId, 'done');
                return;
              }
              lostRunGone = verdict === 'missing';
              useAgentActivityStore
                .getState()
                .finishRun(threadId, lostRunGone ? 'error' : 'done');
              return;
            }
            // Nothing active server-side — clear the stale run record.
            useAgentActivityStore.getState().finishRun(threadId, 'done');
            return;
          }
          if (res.status === 'resumed' || res.status === 'aborted') return;
          lastError = res.error ?? lastError;
          console.warn(
            `[Chat] Resume attempt ${attempt + 1} failed:`,
            lastError
          );
        }
        if (handedOff) {
          // A run seeded by the reload hand-off was most likely cancelled by
          // the very disconnect the reload caused: the probe raced the cancel
          // before it cleared the active pointer, and the cancel path writes
          // no terminal frame, so every replay ends without one. This page
          // never saw that run fail, so no error bubble, and no 'running'
          // record left behind to block the next activation's probe. Commit
          // nothing locally: abandonTurn drops the placeholder and reconciles
          // (refreshMessages, no assistant expectation) to the persisted
          // stopped partial instead.
          console.warn(
            '[Chat] Reload hand-off ended without a terminal frame; reconciling from the server:',
            lastError
          );
          handOffUnsettled = true;
          useChatStore.getState().markMessagesStale(threadId);
          useAgentActivityStore.getState().clearRun(threadId);
          return;
        }
        throw new Error(lastError);
      },
    });
    // storeIsStreaming is a dep so a thread with a stale run gets re-checked
    // once another thread's live stream ends (the guard above reads fresh).
  }, [
    activeThreadId,
    isLoading,
    messages,
    pendingConfirmation,
    runStreamTurn,
    storeIsStreaming,
    harnessConnection,
    resumeNonce,
  ]);

  // ---- Re-deliver a parked HITL confirmation on a cold thread load ----
  // The activity store is in-memory, so after a reload there is no run record
  // and the resume effect above can never fire. A thread parked on an
  // interrupt then rendered the user's message with no reply, no approval
  // card and an unlocked composer — so the user re-sent and parked a SECOND
  // interrupt. Ask the server once per thread activation: with no live stream
  // owning the thread, GET /stream/resume replays the pending confirmation as
  // a single frame (204 when there is none), which re-arms the gate the P4
  // effect renders and ChatSurface locks the composer on.
  useEffect(() => {
    const threadId = activeThreadId;
    if (!threadId || isLoading || storeIsStreaming) return;
    if (pendingConfirmation) return;
    if (useChatStore.getState().isStreaming) return;
    // A running run belongs to the resume effect; stopped/done means this
    // session already saw and settled the gate. An error run is different: an
    // auth-navigation abort can leave its confirmation parked server-side, so
    // allow the confirmation-only probe to check it once.
    const run = useAgentActivityStore.getState().runs[threadId];
    if (run && run.state !== 'error') return;
    if (confirmationProbedRef.current.has(threadId)) return;
    confirmationProbedRef.current.add(threadId);

    // Abort the previous thread's probe (if it is somehow still open) rather
    // than aborting in a cleanup: cleanup runs on every dep change and, with
    // the once-per-thread guard above, would cancel the probe without ever
    // re-issuing it (React StrictMode's double effect invocation does exactly
    // that).
    const probeAbort = new AbortController();
    probeAbortRef.current?.abort();
    probeAbortRef.current = probeAbort;
    // The probe is confirmation-only. If the replay opens with anything else,
    // this thread has a LIVE run server-side — keeping the probe attached
    // would consume that run's frames into the void, so let go of it. After a
    // hard refresh the activity store is empty, so merely letting go left the
    // chat detached for the rest of the run: hand the run to the resume
    // effect instead, which reattaches from cursor 0 with gap handling (the
    // same hand-off the Codex branch below does). The server stays the source
    // of truth; nothing is persisted client-side. The abort makes this fire
    // once per probe, and a thread the user has since left is not seeded.
    let probeRunId: string | undefined;
    const handOffLiveRun = (): void => {
      if (probeAbort.signal.aborted) return;
      probeAbort.abort();
      // A Codex run is handed off by its durable run_id in onRunId below.
      if (harnessConnectionRef.current.executionProvider === 'codex') return;
      if (useChatStore.getState().currentThreadId !== threadId) return;
      const activity = useAgentActivityStore.getState();
      activity.startRun(threadId, deriveAgentName(), 'resumed after reload');
      if (probeRunId) activity.setRunId(threadId, probeRunId);
      handedOffRunRef.current.add(threadId);
      setResumeNonce((n) => n + 1);
    };
    void Promise.resolve(
      agentChatService.resumeStream(
        threadId,
        0,
        {
          onConfirmation: (agentThreadId, confirmation, runId) => {
            // A submit fired while the probe was in flight aborts it; a
            // confirmation frame that raced the abort must not arm a gate for
            // an interrupt the new turn just abandoned server-side.
            if (probeAbort.signal.aborted) return;
            setPendingConfirmation({
              threadId: agentThreadId,
              // Must be the DISPLAYED thread id, or confirmationBelongsToThread
              // rejects the card and Approve refuses to act.
              workspaceThreadId: threadId,
              approvalId: crypto.randomUUID(),
              confirmation,
              // No userRuntimeId/assistantRuntimeId here (unlike the live path):
              // the SSE confirmation frame carries thread_id/confirmation and
              // the durable run_id when one exists; the interrupted turn's
              // message ids live in the server-side run ledger, which this
              // probe never sees. Deriving them from the last
              // displayed user row is unsafe: legacy rows have no
              // client_message_id (their runtimeId is the persisted db id, not a
              // cmid), so a guessed identity could be WRONG, which mis-targets
              // reconciliation — absence degrades gracefully instead (the
              // confirm stream's done.client_message_id stays the primary key,
              // and confirmRuntimeId falls back to crypto.randomUUID()).
              runId,
            });
            probeAbort.abort();
          },
          // A Codex replay opens with its durable run_id (accepted frame),
          // before any approval_required. That run is parked, not lost: hand
          // it to the resume effect, whose runStreamTurn owns the approval
          // card, the tokens and terminal reconciliation. The probe must not
          // keep consuming the stream, or the completed turn is never
          // reconciled.
          onRunId: (runId) => {
            if (probeAbort.signal.aborted) return;
            if (harnessConnectionRef.current.executionProvider !== 'codex') {
              // Keep it for the non-Codex hand-off so Stop can target the
              // durable run once the resume effect owns the stream.
              probeRunId = runId;
              return;
            }
            probeAbort.abort();
            const activity = useAgentActivityStore.getState();
            activity.startRun(threadId, 'Local Codex', 'resumed after reload');
            activity.setRunId(threadId, runId);
            setResumeNonce((n) => n + 1);
          },
          onToken: handOffLiveRun,
          onToolStart: handOffLiveRun,
          onStatus: handOffLiveRun,
          onPlan: handOffLiveRun,
        },
        probeAbort.signal
      )
    ).catch(() => {
      // Best-effort: a failed probe must not break the thread view.
    });
  }, [
    activeThreadId,
    isLoading,
    storeIsStreaming,
    pendingConfirmation,
    setPendingConfirmation,
  ]);

  // Unmount is the only place the in-flight probe is abandoned.
  useEffect(() => {
    return () => probeAbortRef.current?.abort();
  }, []);

  const handleConfirmation = useCallback(
    async (confirmed: boolean) => {
      const isCurrentSession = captureChatSession();
      if (!ownsRenderedSession()) return;
      const ownerUserId = useAuthStore.getState().user?.id;
      if (!pendingConfirmation) return;
      // CX1 belt: block a synchronous double-click before it can fire a
      // second streamConfirm call (see confirmLockRef declaration).
      if (confirmLockRef.current) return;
      // Defense in depth — the page hides the banner on foreign threads, but
      // a stale click must never resume a confirmation against the wrong
      // thread's transcript.
      if (
        !confirmationBelongsToThread(
          pendingConfirmation,
          useChatStore.getState().currentThreadId
        )
      )
        return;
      confirmLockRef.current = true;
      try {
        // The confirm resume is async; the user can still switch threads while it
        // streams. Gate every local setMessages below on the confirmation's
        // thread still being displayed — the resumed answer is persisted
        // server-side regardless, so a skipped local write is not lost (mirrors
        // handleSubmit's isTurnDisplayed guard).
        const isConfirmDisplayed = (): boolean =>
          isCurrentSession() &&
          confirmationBelongsToThread(
            pendingConfirmation,
            useChatStore.getState().currentThreadId
          );
        const confirmationThreadId =
          pendingConfirmation.workspaceThreadId || null;
        // The confirmation continuation is still the same durable AgentRun.
        // Keep its thread/id live while streamConfirm is open so Stop can send
        // the exact fenced command even though the main stream has ended.
        activeRunThreadRef.current = confirmationThreadId;
        const carriedRunId =
          pendingConfirmation.runId ??
          (confirmationThreadId
            ? (runIdByThreadRef.current[confirmationThreadId] ??
              useAgentActivityStore.getState().runs[confirmationThreadId]
                ?.runId)
            : undefined);
        if (confirmationThreadId && carriedRunId) {
          runIdByThreadRef.current[confirmationThreadId] = carriedRunId;
          useAgentActivityStore
            .getState()
            .setRunId(confirmationThreadId, carriedRunId);
        }
        const confirmationDiagnostic = (
          terminalReason: string
        ): RefreshDiagnostic => ({
          terminalReason,
          localCount: messages.length,
          completedInBackground: !isConfirmDisplayed(),
        });
        const reconcileConfirmationUser = (
          terminalReason: string
        ): Promise<boolean> =>
          isCurrentSession() && confirmationThreadId
            ? useChatStore.getState().refreshMessages(
                confirmationThreadId,
                pendingConfirmation.userRuntimeId
                  ? {
                      runtimeId: pendingConfirmation.userRuntimeId,
                      diagnostic: confirmationDiagnostic(terminalReason),
                    }
                  : undefined
              )
            : Promise.resolve(false);
        const reconcileConfirmationAssistant = (
          done: {
            assistant_message_id?: string | null;
            client_message_id?: string | null;
          },
          terminalReason: string
        ): Promise<boolean> =>
          isCurrentSession() && confirmationThreadId
            ? useChatStore.getState().refreshMessages(confirmationThreadId, {
                persistedId: done.assistant_message_id ?? undefined,
                runtimeId:
                  done.client_message_id ??
                  pendingConfirmation.assistantRuntimeId,
                diagnostic: confirmationDiagnostic(terminalReason),
              })
            : Promise.resolve(false);
        if (confirmationThreadId) {
          useChatStore.getState().markMessagesStale(confirmationThreadId);
        }
        setIsConfirming(true);
        const confirmStart = Date.now();
        // Same stamp as the main stream: a resumed turn is its own turn, with
        // its own wait before the answer resumes. The backend already writes
        // ttft_ms for this path, so without this the split would appear only
        // after a reload.
        let confirmFirstTokenAt: number | null = null;
        // Track tool steps for the resumed turn exactly like handleSubmit —
        // seed with the pre-interrupt steps so the live bubble and the
        // committed message both show the whole turn's tools, not just the
        // post-confirm ones (previously none rendered until a page reload).
        const confirmSteps: ActivityStep[] = [
          ...(pendingConfirmation.steps ?? []),
        ];
        const confirmToolStartTimes = new Map<string, number[]>();
        // Pre-interrupt provenance carried on the confirmation — the interrupt
        // exit cleared the live streaming state, so restore it here.
        let confirmCitations = pendingConfirmation.citations ?? [];
        let confirmPlan: PlanStep[] = [...(pendingConfirmation.plan ?? [])];
        let confirmPlanReasoning = pendingConfirmation.planReasoning ?? '';
        let confirmReasoning = pendingConfirmation.reasoningSummary ?? '';
        let confirmProgress: AgentProgressStep[] = [
          ...(pendingConfirmation.progress ?? []),
        ];
        // CX5: the confirm-resume path is a SEPARATE live-stream owner from
        // runStreamTurn (a resumed HITL turn belongs to the confirmation's
        // workspace thread, which may differ from whatever thread is
        // currently displayed) — stamp it the same way.
        const confirmStreamOwner = (streamSliceOwner.current += 1);
        const isConfirmStopped = (): boolean =>
          stopTargetRef.current === confirmStreamOwner;
        useChatStore.setState({
          isStreaming: true,
          streamingContent: '',
          streamingSteps: [...confirmSteps],
          // Seed from the pre-interrupt plan so it survives the HITL
          // resume — the interrupt exit already cleared streamingPlan.
          streamingPlan: [...confirmPlan],
          streamingPlanReasoning: confirmPlanReasoning,
          streamingProgress: [...confirmProgress],
          streamingReasoning: confirmReasoning,
          streamingCitations: confirmCitations,
          streamingPageFilter: pendingConfirmation.pageFilter ?? null,
          streamingElapsedMs: null,
          streamingPhase: 'accepted',
          streamingStatusDetail: null,
          isRetrievingRag: false,
          streamingThreadId: pendingConfirmation.workspaceThreadId || null,
        });

        let confirmContent = '';
        // `rag_context` events are cumulative snapshots for the interrupted
        // turn. `confirmCitations` starts with the carried pre-interrupt
        // snapshot and is replaced whenever the resume emits a newer one.
        // Token usage emitted by the confirm path (backend fires event: usage
        // before done). Without capturing this, confirmed turns showed no token
        // cost — inconsistent with the main stream.
        let confirmTokenUsage: { input: number; output: number } | null = null;
        // A resumed turn can hit ANOTHER destructive tool (nested interrupt):
        // the backend emits a fresh `confirmation` and ends the stream without
        // `done`. Captured here so `finally` re-arms the banner instead of
        // clearing it — previously the event was dropped and the graph was
        // left interrupted with no way to resume from the UI.
        let nestedConfirmation: PendingConfirmation | null = null;
        let confirmThrew = false;
        // Set when onDone/onError committed a bubble — the post-stream abort
        // path below must not double-commit.
        let confirmCommitted = false;
        let confirmHadError = false;
        let confirmDoneIds: {
          assistant_message_id?: string | null;
          client_message_id?: string | null;
          progress_steps?: AgentProgressStep[];
          reasoning_summary?: string | null;
        } = {};
        const confirmMessages = [...messages];
        const confirmRuntimeId =
          pendingConfirmation.assistantRuntimeId ?? crypto.randomUUID();

        const buildConfirmMessage = (
          content: string,
          stopped: boolean
        ): ChatPageMessage => {
          return {
            runtimeId: confirmRuntimeId,
            source: 'optimistic',
            role: 'assistant',
            content,
            timestamp: Date.now(),
            ...(confirmCitations.length > 0
              ? { citations: confirmCitations.map(normalizeCitation) }
              : {}),
            ...(confirmSteps.length > 0
              ? { toolExecutions: [...confirmSteps] }
              : {}),
            ...(confirmPlan.length > 0 ? { plan: [...confirmPlan] } : {}),
            ...(confirmPlanReasoning
              ? { planReasoning: confirmPlanReasoning }
              : {}),
            ...(confirmReasoning ? { reasoningSummary: confirmReasoning } : {}),
            ...(confirmProgress.length > 0
              ? { progressSteps: [...confirmProgress] }
              : {}),
            metadata: {
              responseTimeMs: Date.now() - confirmStart,
              ...(confirmFirstTokenAt !== null
                ? { ttftMs: confirmFirstTokenAt - confirmStart }
                : {}),
              ...(stopped ? { stopped: true } : {}),
              ...(confirmTokenUsage ? { tokenUsage: confirmTokenUsage } : {}),
              ...(confirmSteps.length > 0
                ? { toolsUsed: confirmSteps.map((s) => s.label) }
                : {}),
            },
          };
        };

        const confirmAbort = new AbortController();
        abortControllerRef.current = confirmAbort;
        const authRecoveryAttempt: StreamAuthRecoveryAttempt = {
          attemptId: crypto.randomUUID(),
          ownerUserId: ownerUserId ?? null,
          threadId: pendingConfirmation.workspaceThreadId,
          promptStaged: false,
          authRefreshStarted: false,
          navigationStarted: false,
        };
        authRecoveryAttemptRef.current = authRecoveryAttempt;

        try {
          await agentChatService.streamConfirm(
            {
              thread_id: pendingConfirmation.threadId,
              confirmed,
              approval_id: String(
                pendingConfirmation.confirmation.approval_id ?? ''
              ),
            },
            {
              onToken: (content) => {
                if (!isCurrentSession()) return;
                if (confirmFirstTokenAt === null) {
                  confirmFirstTokenAt = Date.now();
                }
                confirmContent += content;
                pendingStreamContentRef.current = confirmContent;
                if (streamingRafRef.current === null) {
                  streamingRafRef.current = requestAnimationFrame(() => {
                    streamingRafRef.current = null;
                    if (pendingStreamContentRef.current !== null) {
                      useChatStore.setState({
                        streamingContent: pendingStreamContentRef.current,
                        isRetrievingRag: false,
                      });
                      pendingStreamContentRef.current = null;
                    }
                  });
                }
              },
              onReasoningDelta: (content) => {
                if (!isCurrentSession()) return;
                confirmReasoning = (confirmReasoning + content).slice(
                  0,
                  MAX_REASONING_SUMMARY_CHARS
                );
                useChatStore.setState({
                  streamingReasoning: confirmReasoning,
                });
              },
              onHeartbeat: (elapsedMs) => {
                if (!isCurrentSession()) return;
                useChatStore.setState({ streamingElapsedMs: elapsedMs });
              },
              onStatus: (phase, detail) => {
                if (!isCurrentSession()) return;
                confirmProgress = appendProgressStep(
                  confirmProgress,
                  phase,
                  detail
                );
                useChatStore.setState({
                  streamingPhase: phase,
                  streamingStatusDetail: detail ?? null,
                  streamingProgress: [...confirmProgress],
                });
              },
              onArtifactVersion: (ref) => {
                if (!isCurrentSession()) return;
                if (confirmationThreadId)
                  void invalidateThreadArtifacts(confirmationThreadId, ref);
              },
              onRunId: (runId) => {
                if (!isCurrentSession()) return;
                if (
                  !confirmationThreadId ||
                  streamSliceOwner.current !== confirmStreamOwner
                ) {
                  return;
                }
                runIdByThreadRef.current[confirmationThreadId] = runId;
                useAgentActivityStore
                  .getState()
                  .setRunId(confirmationThreadId, runId);
                if (isConfirmStopped()) {
                  void requestDurableStop(confirmationThreadId, runId);
                }
              },
              // Same resume-cursor bookkeeping as the primary stream. Without
              // it the cursor froze at whatever seq the pre-interrupt turn
              // reached, so a disconnect mid-resume replayed the buffer from a
              // stale position instead of continuing after the last seen frame.
              onStreamId: (sid) => {
                if (!isCurrentSession()) return;
                const sidThreadId = pendingConfirmation.workspaceThreadId;
                if (!sidThreadId) return;
                streamIdByThreadRef.current[sidThreadId] = sid;
              },
              onSeq: (seq) => {
                if (!isCurrentSession()) return;
                const seqThreadId = pendingConfirmation.workspaceThreadId;
                if (!seqThreadId) return;
                pendingSeqRef.current = {
                  threadId: seqThreadId,
                  seq,
                  streamId: streamIdByThreadRef.current[seqThreadId],
                };
                if (seqRafRef.current === null) {
                  seqRafRef.current = requestAnimationFrame(() => {
                    seqRafRef.current = null;
                    const p = pendingSeqRef.current;
                    pendingSeqRef.current = null;
                    if (p) {
                      useAgentActivityStore
                        .getState()
                        .setStreamSeq(
                          p.threadId,
                          p.seq,
                          streamIdByThreadRef.current[p.threadId]
                        );
                    }
                  });
                }
              },
              onToolStart: (tool, args, callId) => {
                if (!isCurrentSession()) return;
                useAgentActivityStore
                  .getState()
                  .pushToolStart(
                    pendingConfirmation.workspaceThreadId,
                    tool,
                    callId
                  );
                const invocationKey = toolInvocationKey(tool, callId);
                confirmToolStartTimes.set(invocationKey, [
                  ...(confirmToolStartTimes.get(invocationKey) ?? []),
                  Date.now(),
                ]);
                confirmSteps.push({
                  ...(callId ? { id: callId } : {}),
                  tool,
                  label: toolLabel(tool),
                  status: 'running',
                  argsSummary: summarizeToolArgs(args),
                  ...(args && typeof args === 'object' ? { args } : {}),
                });
                useChatStore.setState({
                  streamingSteps: [...confirmSteps],
                  streamingStatusDetail: toolStatusLabel(tool, 'active'),
                });
              },
              onToolEnd: (tool, result, isError, callId) => {
                if (!isCurrentSession()) return;
                const remainsPending = isPendingToolResult(result, isError);
                const resultFailed = isFailedToolResult(result, isError);
                if (!remainsPending) {
                  useAgentActivityStore
                    .getState()
                    .pushToolEnd(
                      pendingConfirmation.workspaceThreadId,
                      tool,
                      !resultFailed,
                      callId
                    );
                }
                // HITL-confirmed tools are exactly the mutating ones (ingest,
                // create_note, create_draft) — refresh the rail here too.
                if (!remainsPending) {
                  invalidateProjectDataForTool(tool, result, resultFailed);
                }
                // create_project_note is destructive, so its successful
                // tool_end arrives HERE (post-approval resume stream), not on
                // the primary stream — auto-focus must run from this path.
                if (!remainsPending) {
                  maybeAutoFocusCreatedNote(
                    tool,
                    result,
                    resultFailed,
                    pendingConfirmation.workspaceThreadId
                  );
                }
                const invocationKey = toolInvocationKey(tool, callId);
                const startTime = confirmToolStartTimes
                  .get(invocationKey)
                  ?.pop();
                const durationMs = startTime
                  ? Date.now() - startTime
                  : undefined;
                const idx = findRunningToolStepIndex(
                  confirmSteps,
                  tool,
                  callId
                );
                if (idx !== undefined) {
                  confirmSteps[idx] = {
                    ...confirmSteps[idx],
                    status: remainsPending
                      ? 'running'
                      : resultFailed
                        ? 'error'
                        : 'done',
                    durationMs,
                    resultSummary: summarizeToolResult(result),
                    result,
                  };
                }
                useChatStore.setState({
                  streamingSteps: [...confirmSteps],
                  streamingStatusDetail: toolStatusLabel(
                    tool,
                    remainsPending ? 'active' : resultFailed ? 'error' : 'done'
                  ),
                });
              },
              onRagContext: (contexts, pageFilter) => {
                if (!isCurrentSession()) return;
                confirmCitations = contexts;
                useChatStore.setState({
                  streamingCitations: confirmCitations,
                  streamingPageFilter: pageFilter ?? null,
                  isRetrievingRag: false,
                  streamingStatusDetail: `Reading ${contexts.length} ${
                    contexts.length === 1 ? 'source' : 'sources'
                  }`,
                });
              },
              onPlan: (steps, reasoning) => {
                if (!isCurrentSession()) return;
                confirmPlan = toTurnPlan(steps);
                confirmPlanReasoning = reasoning;
                useChatStore.setState({
                  streamingPlan: [...confirmPlan],
                  streamingPlanReasoning: confirmPlanReasoning,
                  streamingStatusDetail: 'Working through the plan',
                });
                const items = toActivityPlanItems(steps);
                if (pendingConfirmation.workspaceThreadId && items.length > 0) {
                  useAgentActivityStore
                    .getState()
                    .setPlan(pendingConfirmation.workspaceThreadId, items);
                }
              },
              onConfirmation: (threadId, confirmation, runId) => {
                if (!isCurrentSession()) return;
                nestedConfirmation = {
                  threadId,
                  workspaceThreadId: pendingConfirmation.workspaceThreadId,
                  approvalId: crypto.randomUUID(),
                  confirmation,
                  steps: confirmSteps.filter((s) => s.status !== 'running'),
                  plan: [...confirmPlan],
                  planReasoning: confirmPlanReasoning || undefined,
                  pageFilter:
                    useChatStore.getState().streamingPageFilter ?? undefined,
                  reasoningSummary: confirmReasoning || undefined,
                  citations: [...confirmCitations],
                  progress: [...confirmProgress],
                  userRuntimeId: pendingConfirmation.userRuntimeId,
                  assistantRuntimeId: pendingConfirmation.assistantRuntimeId,
                  runId:
                    runId ??
                    carriedRunId ??
                    (confirmationThreadId
                      ? runIdByThreadRef.current[confirmationThreadId]
                      : undefined),
                };
              },
              onUsage: (inputTokens, outputTokens) => {
                if (!isCurrentSession()) return;
                confirmTokenUsage = {
                  input: inputTokens,
                  output: outputTokens,
                };
              },
              onContextUsage: (usage) => {
                if (!isCurrentSession() || !confirmationThreadId) return;
                recordContextUsage(confirmationThreadId, usage);
              },
              onContextCompacted: (compaction) => {
                if (!isCurrentSession() || !confirmationThreadId) return;
                recordContextCompaction(confirmationThreadId, compaction);
              },
              onReflection: (_passed, _issues, _round, revising) => {
                if (!isCurrentSession()) return;
                if (!revising) return;
                confirmContent = '';
                pendingStreamContentRef.current = '';
                useChatStore.setState({ streamingContent: '' });
              },
              onAuthRefreshAttempt: () => {
                if (!isCurrentSession()) return;
                if (
                  authRecoveryAttempt &&
                  authRecoveryAttemptRef.current === authRecoveryAttempt
                ) {
                  authRecoveryAttempt.authRefreshStarted = true;
                }
              },
              onAuthRefreshSuccess: () => {
                if (!isCurrentSession()) return;
                if (authRecoveryAttemptRef.current === authRecoveryAttempt) {
                  authRecoveryAttempt.authRefreshStarted = false;
                }
              },
              onDone: (payload) => {
                if (!isCurrentSession()) return;
                finishAuthRecoveryAttempt(authRecoveryAttempt);
                confirmDoneIds = payload ?? {};
                if (confirmationThreadId)
                  void invalidateThreadArtifacts(confirmationThreadId);
                const reasoningSummary =
                  payload?.reasoning_summary ?? confirmReasoning;
                if (confirmContent.trim() || reasoningSummary.trim()) {
                  const baseMessage = buildConfirmMessage(
                    confirmContent,
                    false
                  );
                  // The done payload carries the graph state's tool executions
                  // (parsed results, real durations) for the WHOLE turn —
                  // richer than the live SSE summaries, and identical to what
                  // a reload would show. Prefer them when present.
                  const serverSteps = mapDbToolExecutions(
                    payload?.tool_executions as DbToolExecution[] | undefined
                  );
                  const msg: ChatPageMessage = {
                    ...baseMessage,
                    ...(payload?.progress_steps?.length
                      ? { progressSteps: payload.progress_steps }
                      : {}),
                    ...(payload?.assistant_message_id
                      ? { id: payload.assistant_message_id }
                      : {}),
                    ...(reasoningSummary ? { reasoningSummary } : {}),
                    ...(serverSteps && serverSteps.length > 0
                      ? {
                          toolExecutions: serverSteps,
                          metadata: {
                            ...baseMessage.metadata,
                            toolsUsed: serverSteps.map((s) => s.label),
                          },
                        }
                      : {}),
                  };
                  confirmCommitted = true;
                  if (isConfirmDisplayed())
                    setMessages([...confirmMessages, msg]);
                }
              },
              onError: (error, category, localFailure) => {
                if (!isCurrentSession()) return;
                confirmHadError = true;
                if (
                  localFailure === 'authentication_required' &&
                  authRecoveryAttempt
                ) {
                  beginAuthRecovery(authRecoveryAttempt);
                  return;
                }
                finishAuthRecoveryAttempt(authRecoveryAttempt);
                // The confirm path used to commit a PLAIN content bubble for a
                // failure — no `error` block, so no Retry affordance and no
                // category. Same shape as the main stream now: server category
                // when the frame carried one, client fallback otherwise.
                const msg: ChatPageMessage = {
                  runtimeId: crypto.randomUUID(),
                  source: 'local-only',
                  role: 'assistant',
                  content: '',
                  timestamp: Date.now(),
                  error: {
                    message:
                      'This confirmation failed to complete. Please try again.',
                    category: localFailure ?? category ?? 'stream-error',
                  },
                };
                confirmCommitted = true;
                if (isConfirmDisplayed())
                  setMessages([...confirmMessages, msg]);
              },
            },
            confirmAbort.signal
          );
          if (!isCurrentSession()) return;

          // User hit Stop mid-resume: the abort swallows the stream so onDone
          // never fires — commit the partial answer tagged `stopped`, like
          // handleSubmit does. The backend's disconnect branch persists the
          // same partial server-side, so reload reconciles.
          if (
            !confirmCommitted &&
            isConfirmStopped() &&
            (confirmContent.trim() || confirmReasoning.trim())
          ) {
            confirmCommitted = true;
            if (isConfirmDisplayed())
              setMessages([
                ...confirmMessages,
                buildConfirmMessage(confirmContent, true),
              ]);
          }
          if (
            nestedConfirmation ||
            confirmHadError ||
            authRecoveryAttempt.navigationStarted
          ) {
            await reconcileConfirmationUser(
              nestedConfirmation ? 'confirmation-paused' : 'confirmation-error'
            );
          } else {
            await reconcileConfirmationAssistant(
              confirmDoneIds,
              isConfirmStopped()
                ? 'confirmation-stopped'
                : confirmed
                  ? 'confirmation-approved'
                  : 'confirmation-rejected'
            );
          }
        } catch {
          if (!isCurrentSession()) return;
          const msg: ChatPageMessage = {
            runtimeId: crypto.randomUUID(),
            source: 'local-only',
            role: 'assistant',
            content: '',
            timestamp: Date.now(),
            // Without the error block this bubble rendered as plain assistant
            // prose: no failure styling and no retry affordance, unlike every
            // other failed turn.
            error: {
              message: 'This action failed to complete. Please try again.',
              category: 'exception',
            },
          };
          if (isConfirmDisplayed()) setMessages([...confirmMessages, msg]);
          confirmThrew = true;
          await reconcileConfirmationUser('confirmation-exception');
        } finally {
          if (isCurrentSession()) {
            finishAuthRecoveryAttempt(authRecoveryAttempt);
            // Close out the agent activity rail — the interrupt left the run
            // "running" and neither onDone (confirm path) nor handleStop
            // (activeRunThreadRef is null here) ever finished it (round-3 M1).
            // A nested interrupt keeps the run open: the turn isn't over.
            // A failed attempt leaves the graph interrupted, so the run is not
            // over either — only finish it when the turn genuinely ended.
            const confirmFailed =
              confirmHadError ||
              confirmThrew ||
              authRecoveryAttempt.navigationStarted;
            if (
              !nestedConfirmation &&
              !confirmFailed &&
              pendingConfirmation.workspaceThreadId
            ) {
              // A user Stop is closed by requestDurableStop only after the
              // producer reports `cancelled`. The normal completion path can
              // finish immediately because onDone is the producer's terminal
              // acknowledgement.
              if (!isConfirmStopped()) {
                useAgentActivityStore
                  .getState()
                  .finishRun(pendingConfirmation.workspaceThreadId, 'done');
              }
            }
            // A nested interrupt re-arms the banner with the new confirmation
            // (carrying the turn's accumulated provenance).
            //
            // On failure KEEP the current gate. Clearing it on a 500 or a dropped
            // connection stranded the backend: the graph stays interrupted, the
            // card disappears, and the only remaining move is to retype — which
            // discards the interrupt server-side ("Abandoned HITL interrupt
            // silently dropped"). Retaining it lets the user press Approve again,
            // and handleStop is the escape hatch if they'd rather abandon it.
            setPendingConfirmation(
              nestedConfirmation ??
                (confirmFailed
                  ? {
                      ...pendingConfirmation,
                      approvalId: crypto.randomUUID(),
                      steps: confirmSteps.filter(
                        (step) => step.status !== 'running'
                      ),
                      plan: [...confirmPlan],
                      planReasoning: confirmPlanReasoning || undefined,
                      citations: [...confirmCitations],
                      progress: [...confirmProgress],
                    }
                  : null),
              pendingConfirmation.workspaceThreadId
            );
            setIsConfirming(false);
            confirmLockRef.current = false;
            if (stopTargetRef.current === confirmStreamOwner) {
              stopTargetRef.current = null;
            }
            // The confirm stream shares streamingRafRef/pendingStreamContentRef
            // with handleSubmit's onToken throttle. A token that lands just
            // before completion schedules a rAF that would otherwise fire AFTER
            // this reset and resurrect stale streamingContent into the store.
            // Owner-guarded like runStreamTurn's teardown: a newer stream that
            // claimed the shared slot must not lose its first scheduled flush.
            if (streamSliceOwner.current === confirmStreamOwner) {
              if (streamingRafRef.current !== null) {
                cancelAnimationFrame(streamingRafRef.current);
                streamingRafRef.current = null;
              }
              flushPendingSeq();
              pendingStreamContentRef.current = null;
            }
            // Same ownership rule as runStreamTurn: a nested interrupt (or any
            // newer stream started while this one was reconciling) owns the
            // slice now, and must not be wiped by this turn's teardown.
            if (streamSliceOwner.current === confirmStreamOwner) {
              resetStreamingTurnState();
            }
            if (activeRunThreadRef.current === confirmationThreadId) {
              activeRunThreadRef.current = null;
            }
          }
        }
      } catch (err) {
        // A throw between lock-set and the try/finally used to leave the
        // lock stuck true (Approve/Deny dead until remount). Reset and
        // rethrow — mirrors the existing finally's confirmLockRef/isConfirming
        // resets so behavior for previously-observed errors is unchanged.
        confirmLockRef.current = false;
        setIsConfirming(false);
        throw err;
      }
    },
    [
      ownsRenderedSession,
      flushPendingSeq,
      beginAuthRecovery,
      finishAuthRecoveryAttempt,
      pendingConfirmation,
      messages,
      setMessages,
      invalidateProjectDataForTool,
      maybeAutoFocusCreatedNote,
      setPendingConfirmation,
      requestDurableStop,
      invalidateThreadArtifacts,
    ]
  );

  // P4: mirror the active pending confirmation into an in-band approval
  // message the registered HitlApprovalToolUI renders in the transcript. Its
  // Approve/Deny call the runtime's respondToApproval, which routes through the
  // ExternalStore adapter (ChatRuntimeProvider's onRespondToToolApproval →
  // onApproval=handleConfirmation). handleConfirmation/streamConfirm internals
  // are untouched.
  useEffect(() => {
    if (!pendingConfirmation && !hadPendingApprovalRef.current) return;
    hadPendingApprovalRef.current = pendingConfirmation !== null;
    const active = confirmationBelongsToThread(
      pendingConfirmation,
      activeThreadId
    )
      ? pendingConfirmation
      : null;

    // Keep exactly one approval message in the transcript for the active gate.
    setMessages((prev) => {
      const withoutApproval = prev.filter((m) => !m.pendingApproval);
      if (!active) return withoutApproval;
      const preview = extractConfirmationPreview(active.confirmation);
      return [
        ...withoutApproval,
        {
          runtimeId: `approval:${active.workspaceThreadId}:${active.threadId}`,
          source: 'local-only',
          role: 'assistant' as const,
          content: '',
          timestamp: Date.now(),
          pendingApproval: { id: active.approvalId, tools: preview.tools },
        },
      ];
    });
  }, [pendingConfirmation, activeThreadId, setMessages]);

  return {
    harnessConnection,
    input,
    setInput,
    isLoading,
    isBusy,
    handleSubmit,
    handleStop,
    pendingConfirmation,
    isConfirming,
    handleConfirmation,
    chatInputRef,
    storeIsStreaming,
    storeStreamingContent,
    storeIsRetrievingRag,
    streamingThreadId,
    streamingTimestampRef,
  };
}
