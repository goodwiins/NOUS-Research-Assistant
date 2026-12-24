'use client';

import { GeneratedArtifactCards } from '@/components/chat/aui/GeneratedArtifactCards';
import { MessageBranchControls } from './MessageBranchControls';
import React, {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactElement,
  type ReactNode,
} from 'react';
import {
  ActionBarPrimitive,
  ErrorPrimitive,
  MessagePartPrimitive,
  MessagePrimitive,
  ThreadPrimitive,
  useAuiState,
} from '@assistant-ui/react';
import {
  AlertTriangle,
  Check,
  Copy,
  FileText,
  Image as ImageIcon,
  Pencil,
  RotateCcw,
  X,
} from 'lucide-react';

import { ToolFallback } from '@/components/assistant-ui/tool-fallback';
import { CitationRenderer } from '@/components/chat/CitationRenderer';
import { PageFilterDetails } from '@/components/chat/PageFilterDetails';
import { MessageTiming } from '@/components/elements/message-timing';
import { ReasoningPanel } from '@/components/elements/reasoning-panel';
import { RetrievalChunks } from '@/components/elements/retrieval-chunks';
import { ChatInlinePlan } from '@/components/chat/shared/ChatInlinePlan';
import {
  CitationChips,
  numberCitations,
  partitionCitations,
} from '@/components/chat/shared/CitationChips';
import { formatStreamingElapsed } from '@/components/chat/shared/formatStreamingElapsed';
import { InlineAgentSummary } from '@/components/chat/shared/InlineAgentSummary';
import { MessageFeedback } from '@/components/chat/shared/MessageFeedback';
import { AuiToolParts, toPartStatus } from '@/components/chat/aui/AuiToolParts';
import {
  ToolStrip,
  getToolStripProps,
} from '@/components/chat/shared/ToolStrip';
import type {
  ActivityStep,
  ChatPageMessage,
} from '@/components/chat/shared/cloudMessageView';
import {
  BOUND_TO_ANOTHER_CHAT_MESSAGE,
  NOT_CONNECTED_TO_PROJECT_MESSAGE,
} from '@/hooks/chat/useHarnessConnection';
import { completeStreamingMarkdown } from '@/lib/markdown-utils';
import { cn } from '@/lib/utils';
import { useChatStore } from '@/store/chat-store';
import { useAgentActivityStore } from '@/store/agentActivityStore';
import { normalizeCitation } from '@/utils/citationNormalizer';
import type { Citation } from '@/utils/citationParser';
import { stripHighlightTags } from '@/utils/searchHighlight';
import { toToolCallParts } from './convertMessage';
import {
  DraftTaskStatus,
  draftTasksFromMessage,
  removeStaleDraftStatus,
} from './DraftTaskStatus';

export type OnCitationClick = (
  citations: Citation[],
  clickedCitation: Citation,
  traceId?: string
) => void;

function TextPart({ className }: { className?: string }): ReactElement {
  return (
    <p
      className={cn(
        'whitespace-pre-wrap text-[14px] leading-relaxed',
        className
      )}
    >
      <MessagePartPrimitive.Text />
      <MessagePartPrimitive.InProgress>
        <span
          className="ml-0.5 inline-block h-4 w-[3px] rounded-sm align-text-bottom animate-pulse bg-(--nous-sol) dark:bg-(--nous-helios)"
          data-testid="streaming-cursor"
        />
      </MessagePartPrimitive.InProgress>
    </p>
  );
}

function ImagePart(): ReactElement {
  return (
    <MessagePartPrimitive.Image className="max-h-72 max-w-full rounded-xl border border-(--nous-border-1) object-contain" />
  );
}

function FilePart({ filename }: { filename?: string }): ReactElement {
  return (
    <div className="inline-flex max-w-full items-center gap-2 rounded-lg border border-(--nous-border-1) bg-(--nous-bg-2) px-3 py-2 text-sm text-(--nous-fg-1)">
      <FileText className="h-4 w-4 shrink-0 text-(--nous-fg-3)" />
      <span className="truncate">{filename ?? 'File attachment'}</span>
    </div>
  );
}

function MessageParts({
  assistant,
  assistantText,
  executionByToolCallId,
}: {
  assistant?: boolean;
  /** When provided, replaces the plain text part for assistant messages —
   * used to route committed content through CitationRenderer (markdown +
   * clickable inline citations) instead of raw MessagePartPrimitive.Text. */
  assistantText?: ReactNode;
  /** Authoritative /chat execution state, keyed to the projected runtime part. */
  executionByToolCallId?: ReadonlyMap<string, ActivityStep>;
}): ReactElement {
  // MessagePrimitive.Parts snapshots its registered tool UI before the
  // registry effect runs. Subscribe here so the enriched part is rebuilt.
  useAuiState((state) => state.tools);
  return (
    <MessagePrimitive.Parts>
      {({ part }) => {
        switch (part.type) {
          case 'text':
            if (assistant && assistantText !== undefined) {
              return <>{assistantText}</>;
            }
            return (
              <TextPart className={assistant ? 'font-serif' : undefined} />
            );
          case 'image':
            return <ImagePart />;
          case 'file':
            return <FilePart filename={part.filename} />;
          case 'tool-call': {
            const execution = executionByToolCallId?.get(part.toolCallId);
            const status = execution
              ? toPartStatus(execution, false)
              : part.status;
            const fallback = (
              <ToolFallback
                {...part}
                status={status}
                result={execution?.resultSummary ?? part.result}
              />
            );
            // assistant-ui 0.14.29 derives failed calls with truthy results as
            // complete. Keep failures/cancelled rows on the truthful fallback;
            // running and successful calls retain their registered renderer.
            if (execution && status.type === 'incomplete') return fallback;
            return part.toolUI ?? fallback;
          }
          case 'data':
            return part.dataRendererUI ?? null;
          default:
            return null;
        }
      }}
    </MessagePrimitive.Parts>
  );
}

function AttachmentBadge({ type }: { type: string }): ReactElement {
  if (type === 'image') {
    return <ImageIcon className="h-3.5 w-3.5 text-(--nous-fg-3)" />;
  }

  return (
    <span className="rounded bg-(--nous-aurum) px-1.5 py-0.5 text-[10px] font-semibold uppercase text-(--nous-sol-safe) dark:bg-(--nous-ember) dark:text-(--nous-helios)">
      {type === 'document' ? 'PDF' : 'File'}
    </span>
  );
}

function MessageAttachments(): ReactElement {
  return (
    <MessagePrimitive.Attachments>
      {({ attachment }) => {
        const imageSrc = attachment.content?.find(
          (part) => part.type === 'image'
        )?.image;

        if (attachment.type === 'image' && imageSrc) {
          return (
            <img
              src={imageSrc}
              alt={attachment.name}
              className="mb-2 max-h-64 max-w-xs rounded-xl border border-(--nous-border-1) object-contain"
            />
          );
        }

        return (
          <div className="mb-2 inline-flex max-w-xs items-center gap-2 rounded-lg border border-(--nous-border-1) bg-(--nous-bg-2) px-3 py-2 text-sm text-(--nous-fg-1)">
            <AttachmentBadge type={attachment.type} />
            <span className="truncate">{attachment.name}</span>
          </div>
        );
      }}
    </MessagePrimitive.Attachments>
  );
}

function MessageError(): ReactElement {
  return (
    <MessagePrimitive.Error>
      <ErrorPrimitive.Root
        className="mt-2 rounded-md border border-destructive/20 bg-destructive/5 p-3 text-sm text-destructive"
        role="alert"
      >
        <ErrorPrimitive.Message />
      </ErrorPrimitive.Root>
    </MessagePrimitive.Error>
  );
}

function MessageActions({
  assistant,
  onRetry,
  retryDisabled,
  onEdit,
  editButtonRef,
}: {
  assistant?: boolean;
  onRetry?: () => void;
  /** True while a regenerate cannot be accepted (a turn is in flight). */
  retryDisabled?: boolean;
  /** Enter edit-and-resend mode for a user message (user messages only). */
  onEdit?: () => void;
  /** Focus target the inline editor returns to on cancel/save. */
  editButtonRef?: React.Ref<HTMLButtonElement>;
}): ReactElement {
  return (
    <ActionBarPrimitive.Root
      data-slot="aui-message-actions"
      data-aui-autohide="not-last"
      autohide="not-last"
      autohideFloat="single-branch"
      hideWhenRunning
      className={cn('nous-msg-actions', !assistant && 'justify-end')}
    >
      <ActionBarPrimitive.Copy
        className="nous-msg-action"
        aria-label={assistant ? 'Copy assistant message' : 'Copy user message'}
        title="Copy message"
      >
        {/* The action confirms itself rather than relying on a toast. */}
        <MessagePrimitive.If copied={false}>
          <Copy className="h-3.5 w-3.5" />
        </MessagePrimitive.If>
        <MessagePrimitive.If copied>
          <Check className="h-3.5 w-3.5 text-(--nous-terra)" />
        </MessagePrimitive.If>
        <span>Copy</span>
      </ActionBarPrimitive.Copy>
      {!assistant && onEdit ? (
        <button
          type="button"
          ref={editButtonRef}
          onClick={onEdit}
          className="nous-msg-action"
          aria-label="Edit and resend"
          title="Edit and resend"
        >
          <Pencil className="h-3.5 w-3.5" />
          <span>Edit</span>
        </button>
      ) : null}
      {assistant && onRetry ? (
        <button
          type="button"
          onClick={onRetry}
          disabled={retryDisabled}
          className="nous-msg-action"
          aria-label="Regenerate response"
          title={
            retryDisabled ? RETRY_UNAVAILABLE_REASON : 'Regenerate response'
          }
        >
          <RotateCcw className="h-3.5 w-3.5" />
          <span>Regenerate</span>
        </button>
      ) : assistant ? (
        <ActionBarPrimitive.Reload
          className="nous-msg-action"
          aria-label="Regenerate response"
          title="Regenerate response"
        >
          <RotateCcw className="h-3.5 w-3.5" />
          <span>Regenerate</span>
        </ActionBarPrimitive.Reload>
      ) : null}
    </ActionBarPrimitive.Root>
  );
}

export const EDIT_UNAVAILABLE_REASON =
  'Wait for the current response to finish';

export const RETRY_UNAVAILABLE_REASON =
  'Wait for the current response to finish';

export function AuiUserMessage({
  message,
  onEdit,
  editDisabled = false,
}: {
  /** Source ChatPageMessage — needed to seed the editor with the original
   * text and to gate the edit affordance off while a turn is streaming. */
  message?: ChatPageMessage;
  /** Edit-and-resend handler. When omitted (e.g. plain AuiMessages usage) the
   * edit affordance is hidden. */
  onEdit?: (newContent: string) => void;
  /** True while the session cannot accept a resend (a turn is in flight).
   * The editor stays OPEN and disables Save rather than closing on a save the
   * caller would silently drop — the draft must never vanish without a word. */
  editDisabled?: boolean;
}): ReactElement {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState('');
  const editButtonRef = useRef<HTMLButtonElement>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const wasEditingRef = useRef(false);
  // Set by saveEdit so the focus-restore effect can tell a SAVE exit from a
  // cancel/Escape exit — the two need different landing targets (below).
  const savedRef = useRef(false);

  const canEdit =
    !!onEdit && !!message?.content && !message?.isStreaming && !editing;

  const canSubmitEdit = !editDisabled && !!draft.trim();

  // Leaving edit mode unmounts the focused textarea; without this, focus drops
  // to <body> (Escape/cancel/save) and keyboard users lose their place.
  // On cancel/Escape the edit trigger is the precise target and it stays
  // mounted. On SAVE the resend starts immediately and the action bar hides
  // its buttons while the turn runs, so focusing the trigger is transient —
  // it unmounts a frame later and focus falls to <body> anyway. The message
  // container (tabIndex -1) persists across the resend, so save lands there.
  useEffect(() => {
    if (wasEditingRef.current && !editing) {
      const target = savedRef.current
        ? (containerRef.current ?? editButtonRef.current)
        : (editButtonRef.current ?? containerRef.current);
      target?.focus();
      savedRef.current = false;
    }
    wasEditingRef.current = editing;
  }, [editing]);

  const startEdit = (): void => {
    setDraft(message?.content ?? '');
    setEditing(true);
  };

  const cancelEdit = (): void => setEditing(false);

  const saveEdit = (): void => {
    const next = draft.trim();
    if (!next || editDisabled) return;
    savedRef.current = true;
    setEditing(false);
    onEdit?.(next);
  };

  return (
    <MessagePrimitive.Root
      data-role="user"
      className="group relative mb-7 flex justify-end sm:mb-8"
    >
      <div className="min-w-0 text-right" ref={containerRef} tabIndex={-1}>
        {editing ? (
          <div className="nous-bubble-user relative inline-block w-full max-w-[92%] px-4 py-2.5 text-left sm:max-w-[540px]">
            <textarea
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                // isComposing guards IME input (Japanese/Chinese/Korean):
                // Enter confirms a candidate rather than submitting, and
                // preventDefault would break the composition itself.
                if (
                  e.key === 'Enter' &&
                  !e.shiftKey &&
                  !e.nativeEvent.isComposing
                ) {
                  e.preventDefault();
                  saveEdit();
                } else if (e.key === 'Escape') {
                  e.preventDefault();
                  cancelEdit();
                }
              }}
              aria-label="Edit your message"
              rows={Math.min(8, Math.max(2, draft.split('\n').length))}
              autoFocus
              className="w-full resize-none rounded-md border border-(--nous-border-1) bg-(--nous-bg-1) px-2 py-1 text-[14px] leading-relaxed text-(--nous-fg-1) focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-(--nous-sol)"
            />
            {editDisabled ? (
              <p
                role="note"
                className="mt-1.5 text-[11px] text-(--nous-fg-3)"
                data-testid="edit-unavailable-reason"
              >
                {EDIT_UNAVAILABLE_REASON}
              </p>
            ) : null}
            <div className="mt-2 flex justify-end gap-2">
              <button
                type="button"
                onClick={cancelEdit}
                className="inline-flex items-center gap-1 rounded-md border border-(--nous-border-1) px-2.5 py-1 text-[11px] font-medium text-(--nous-fg-2) hover:bg-(--nous-bg-2)"
              >
                <X className="h-3 w-3" />
                Cancel
              </button>
              <button
                type="button"
                onClick={saveEdit}
                disabled={!canSubmitEdit}
                aria-disabled={!canSubmitEdit}
                title={editDisabled ? EDIT_UNAVAILABLE_REASON : undefined}
                className="inline-flex items-center gap-1 rounded-md bg-(--nous-sol) px-2.5 py-1 text-[11px] font-semibold text-(--nous-erebus) hover:opacity-90 disabled:opacity-50"
              >
                <Check className="h-3 w-3" />
                Save &amp; resend
              </button>
            </div>
          </div>
        ) : (
          <>
            <div className="nous-bubble-user relative inline-block max-w-[92%] px-4 py-2.5 text-left transition-shadow hover:shadow-md sm:max-w-[540px]">
              <MessageAttachments />
              <div className="nous-chat-body">
                <MessageParts />
              </div>
              <MessageError />
            </div>
            {/* The action bar mounts on hover; keep persistent alternatives
                ahead of it so revealing Edit cannot move their click target. */}
            {message?.sendFailed ? (
              // Always visible, not on hover: the server never accepted this
              // turn, and these are the only ways to send it (GOO-772).
              <div
                data-testid="send-failed"
                className="mt-1.5 flex flex-wrap items-center justify-end gap-x-3 gap-y-1 text-[12px] text-(--nous-fg-2)"
              >
                <span className="inline-flex items-center gap-1 font-medium text-destructive">
                  <AlertTriangle aria-hidden="true" className="h-3.5 w-3.5" />
                  Not sent
                </span>
                <span className="text-left">{message.sendFailed.message}</span>
                {onEdit ? (
                  <span className="inline-flex gap-2">
                    <button
                      type="button"
                      onClick={() => onEdit(message.content)}
                      disabled={editDisabled}
                      title={editDisabled ? RETRY_UNAVAILABLE_REASON : undefined}
                      aria-label="Retry sending this message"
                      className="inline-flex items-center gap-1 rounded-md border border-(--nous-border-1) px-2 py-0.5 font-medium text-(--nous-fg-1) hover:bg-(--nous-bg-2) disabled:opacity-50"
                    >
                      <RotateCcw aria-hidden="true" className="h-3 w-3" />
                      Retry
                    </button>
                    <button
                      type="button"
                      onClick={startEdit}
                      aria-label="Edit unsent message"
                      className="inline-flex items-center gap-1 rounded-md border border-(--nous-border-1) px-2 py-0.5 font-medium text-(--nous-fg-1) hover:bg-(--nous-bg-2)"
                    >
                      <Pencil aria-hidden="true" className="h-3 w-3" />
                      Edit
                    </button>
                  </span>
                ) : null}
              </div>
            ) : null}
            <MessageBranchControls message={message} />
            <MessageActions
              onEdit={canEdit ? startEdit : undefined}
              editButtonRef={editButtonRef}
            />
          </>
        )}
      </div>
    </MessagePrimitive.Root>
  );
}

// Re-exported so existing `from '../AuiMessage'` test imports keep working —
// the implementation now lives in shared/formatStreamingElapsed.ts (moving it
// INTO ChatInlinePlan, which this file imports, would create an import cycle).
export { formatStreamingElapsed };

function LiveMessageTiming({
  heartbeatMs,
}: {
  heartbeatMs: number | null;
}): ReactElement {
  const [startedAt] = useState(() => Date.now());
  const [elapsedMs, setElapsedMs] = useState(0);

  useEffect(() => {
    const tick = (): void =>
      setElapsedMs(Math.max(Date.now() - startedAt, heartbeatMs ?? 0));
    tick();
    const timer = window.setInterval(tick, 100);
    return () => window.clearInterval(timer);
  }, [heartbeatMs, startedAt]);

  return (
    <MessageTiming
      stats={[{ label: 'total', value: `${(elapsedMs / 1000).toFixed(1)}s` }]}
      streaming
      aria-live="off"
      className="mt-2 w-auto max-w-none [&>span>span:first-child]:text-(--nous-fg-3)"
    />
  );
}

/**
 * Always-present live reasoning surface. Ordinary turns show the truthful
 * server activity while explicit agent plans keep their existing detail view.
 */
function StreamingReasoningSection({ label }: { label: string }): ReactElement {
  const streamingPlan = useChatStore((s) => s.streamingPlan);
  const streamingPlanReasoning = useChatStore((s) => s.streamingPlanReasoning);
  const streamingSteps = useChatStore((s) => s.streamingSteps);
  const progress = useChatStore((s) => s.streamingProgress);
  const reasoning = useChatStore((s) => s.streamingReasoning);
  const [open, setOpen] = useState(true);

  const reasoningSteps = (
    progress.length > 0
      ? progress
      : [{ phase: 'accepted' as const, detail: label }]
  ).map((step, index, all) => ({
    title: step.detail,
    body: index === all.length - 1 ? 'In progress' : 'Completed',
  }));
  if (reasoning) {
    reasoningSteps.push({ title: 'Reasoning summary', body: reasoning });
  }

  return (
    <>
      <ReasoningPanel
        steps={reasoningSteps}
        visibleSteps={reasoningSteps.length}
        streaming
        open={open}
        onOpenChange={setOpen}
        restingLabel={reasoning ? 'Reasoning summary' : label}
        aria-live="off"
        className="mb-2 max-w-none"
      />
      {streamingPlan.length > 0 || streamingPlanReasoning ? (
        <ChatInlinePlan
          plan={streamingPlan}
          reasoning={streamingPlanReasoning || undefined}
          toolExecutions={streamingSteps}
          streaming
        />
      ) : null}
    </>
  );
}

function CompletedProgressSection({
  message,
}: {
  message: ChatPageMessage;
}): ReactElement | null {
  // Provider-authored summaries are the public reasoning surface. Keep them
  // visible after the stream commits; ordinary lifecycle progress remains
  // collapsed so existing transcripts stay compact.
  const [open, setOpen] = useState(Boolean(message.reasoningSummary));
  const steps = [
    ...(message.progressSteps ?? []).map((step) => ({
      title: step.detail,
      body: 'Completed',
    })),
    ...(message.reasoningSummary
      ? [{ title: 'Reasoning summary', body: message.reasoningSummary }]
      : []),
  ];
  if (steps.length === 0) return null;

  return (
    <ReasoningPanel
      steps={steps}
      visibleSteps={steps.length}
      streaming={false}
      open={open}
      onOpenChange={setOpen}
      restingLabel={
        message.reasoningSummary
          ? 'Reasoning summary'
          : 'How this answer was prepared'
      }
      className="mb-2 max-w-none"
    />
  );
}

/**
 * Body of the in-flight assistant turn path. The message itself is
 * a stable placeholder in the transcript; its live text/steps/citations are
 * read from the streaming store here, so token updates re-render only this
 * component (a store-selector subscription) and never remount the message row.
 * Faithfully mirrors the render the legacy streaming ChatBubble produced.
 */
function AuiStreamingBody(): ReactElement {
  const content = useChatStore((s) => s.streamingContent);
  const steps = useChatStore((s) => s.streamingSteps);
  const isRetrievingRag = useChatStore((s) => s.isRetrievingRag);
  const elapsedMs = useChatStore((s) => s.streamingElapsedMs);
  const streamingPhase = useChatStore((s) => s.streamingPhase);
  const statusDetail = useChatStore((s) => s.streamingStatusDetail);
  const streamingCitations = useChatStore((s) => s.streamingCitations);
  const pageFilter = useChatStore((s) => s.streamingPageFilter);
  const normalizedStreamingCitations = useMemo(
    () => streamingCitations.map(normalizeCitation),
    [streamingCitations]
  );
  const retrievalChunks = useMemo(
    () =>
      normalizedStreamingCitations.flatMap((citation, index) => {
        const score = streamingCitations[index]?.score;
        if (typeof score !== 'number' || !Number.isFinite(score)) return [];
        const sourceId =
          citation.documentId ?? citation.externalReferenceId ?? 'passage';
        return [
          {
            id: `${sourceId}-${index + 1}`,
            source: citation.title,
            locator: citation.pageNumber
              ? `p. ${citation.pageNumber}`
              : `passage ${index + 1}`,
            score,
            text: stripHighlightTags(citation.content) ?? '',
          },
        ];
      }),
    [normalizedStreamingCitations, streamingCitations]
  );
  const threadId = useAgentActivityStore((s) => s.currentThreadId);
  const phaseLabel = streamingPhase
    ? {
        accepted: 'Starting',
        routing: 'Choosing approach',
        retrieving: 'Reading sources',
        planning: 'Planning',
        writing: 'Writing',
        finalizing: 'Saving response',
      }[streamingPhase]
    : undefined;
  const thinkingLabel =
    statusDetail ??
    phaseLabel ??
    (isRetrievingRag ? 'Reading sources' : 'Thinking');

  return (
    <>
      <InlineAgentSummary threadId={threadId} />
      <StreamingReasoningSection label={thinkingLabel} />
      {pageFilter && <PageFilterDetails filter={pageFilter} />}
      {(isRetrievingRag || retrievalChunks.length > 0) && (
        <RetrievalChunks
          query="Relevant project sources"
          chunks={retrievalChunks}
          visibleCount={retrievalChunks.length}
          searching={isRetrievingRag}
          aria-live="off"
          className="mb-3"
        />
      )}
      {steps.length > 0 && (
        <AuiToolParts messageId="streaming" steps={steps} isStreaming />
      )}
      {content && (
        <div className="nous-chat-body">
          <CitationRenderer
            content={completeStreamingMarkdown(content)}
            freshTail
            citations={normalizedStreamingCitations}
            onCitationClick={() => {}}
          />
          <span
            className="ml-0.5 inline-block h-4 w-[3px] rounded-sm align-text-bottom animate-pulse bg-(--nous-sol) dark:bg-(--nous-helios)"
            data-testid="streaming-cursor"
          />
        </div>
      )}
      <LiveMessageTiming heartbeatMs={elapsedMs} />
    </>
  );
}

/**
 * Short, honest helper line under an error message, keyed by the SERVER's
 * `category` (see `AgentErrorCategory` in services/agentStreamEvents.ts).
 *
 * Unknown or absent categories use a stable retryable message. Raw stream
 * diagnostics are never rendered in the product surface.
 */
const ERROR_CATEGORY_HELP: Readonly<Record<string, string>> = {
  rate_limited: 'The service is busy. Try again in a moment.',
  upstream_timeout: 'The model took too long. Retry usually works.',
  invalid_request: "This request can't be retried as-is.",
  conflict: 'A confirmation is already in progress.',
  permission_denied: "You don't have permission to complete this action.",
  model_error: 'The model could not complete this response. Please retry.',
  tool_error: 'A tool failed while preparing this response. Please retry.',
  checkpoint_unavailable:
    'The saved response state is unavailable. Please retry.',
  internal: 'The response could not be completed. Please retry.',
  cancelled: 'The response was stopped.',
  device_bound_to_another_chat: BOUND_TO_ANOTHER_CHAT_MESSAGE,
  device_not_connected_to_project: NOT_CONNECTED_TO_PROJECT_MESSAGE,
};
const DEFAULT_ERROR_HELP =
  'The response could not be completed. Please try again.';

/**
 * Categories where an identical retry cannot succeed: the request itself is
 * rejected, or another confirmation already holds the claim. Offering Retry
 * there is a button that is guaranteed to fail — worse than no button.
 *
 * `device_bound_to_another_chat` stays retryable: Retry re-sends with the
 * computer selected in the composer at that moment, so it works once the user
 * picks a computer that can run in this chat. A computer connected to this
 * chat since (`nous-harness connect --chat` registers a new device) appears
 * in the picker after its list refreshes, which opening the picker does.
 *
 * `device_not_connected_to_project` stays retryable for the same reason:
 * Retry uses whichever computer and folder are selected when it is pressed.
 */
const NON_RETRYABLE_ERROR_CATEGORIES: ReadonlySet<string> = new Set([
  'invalid_request',
  'conflict',
  'permission_denied',
]);

export function AuiAssistantMessage({
  message,
  isLatestAssistant,
  onRetry,
  retryDisabled,
  onCitationClick,
}: {
  /** Source ChatPageMessage for the committed turn. Drives the provenance
   * chrome the legacy ChatBubble rendered: plan, tool strip (incl. token
   * usage), markdown + inline citations, and citation footer chips. When
   * absent (e.g. plain AuiMessages usage), falls back to primitive text. */
  message?: ChatPageMessage;
  /** Last assistant row in the thread; anchors generated files whose
   * message has not landed (or failed). */
  isLatestAssistant?: boolean;
  onRetry?: () => void;
  /** True while a regenerate cannot be accepted (a turn is in flight). */
  retryDisabled?: boolean;
  onCitationClick?: OnCitationClick;
}): ReactElement {
  const draftTasks =
    message && !message.isStreaming ? draftTasksFromMessage(message) : [];
  const allCitations = useMemo(
    () => message?.citations ?? [],
    [message?.citations]
  );

  // "Sources" is what an inline marker points at. Everything else the backend
  // attached was only retrieved: it goes to the collapsed "Retrieved, not
  // cited" group, never under the "Sources" heading.
  const { cited, uncited } = useMemo(
    () => partitionCitations(message?.content ?? '', allCitations),
    [message?.content, allCitations]
  );

  // One numbering for the whole turn: the inline superscripts and the sources
  // list below the reply must agree, so both read it off the same map.
  const citationNumbers = useMemo(
    () => numberCitations(cited).indexByKey,
    [cited]
  );

  const executionByToolCallId = message?.toolExecutions?.length
    ? new Map(
        toToolCallParts(message.runtimeId, message.toolExecutions).map(
          (part, index) => [part.toolCallId, message.toolExecutions![index]]
        )
      )
    : undefined;

  const assistantText = message ? (
    // Committed assistant prose is quotable (see QuoteToolbar). Streaming
    // content is deliberately excluded — the text is still moving.
    <div data-quotable>
      <CitationRenderer
        content={
          draftTasks.length > 0
            ? removeStaleDraftStatus(message.content)
            : message.content
        }
        citations={allCitations}
        citationNumbers={citationNumbers}
        onCitationClick={(citation) => {
          if (onCitationClick) {
            onCitationClick(cited, citation, message.diagnosticsTraceId);
          }
        }}
      />
    </div>
  ) : undefined;

  // In-flight turn: render the store-driven streaming body instead of the
  // committed chrome. Branches AFTER the hooks above so hook order is
  // stable across the streaming→committed transition.
  if (message?.isStreaming) {
    return (
      <MessagePrimitive.Root
        data-role="assistant"
        className="group relative mb-7 flex justify-start sm:mb-8"
      >
        <div className="min-w-0 flex-1 text-left">
          <AuiStreamingBody />
        </div>
      </MessagePrimitive.Root>
    );
  }

  // Recoverable failure (network error / empty response / stream exception):
  // render an error block with a prominent Retry button instead of an
  // ambiguous blank bubble. onRetry re-sends the prior user turn.
  if (message?.error) {
    const helperLine =
      ERROR_CATEGORY_HELP[message.error.category ?? ''] ?? DEFAULT_ERROR_HELP;
    const retryable = !NON_RETRYABLE_ERROR_CATEGORIES.has(
      message.error.category ?? ''
    );
    return (
      <MessagePrimitive.Root
        data-role="assistant"
        className="group relative mb-7 flex justify-start sm:mb-8"
      >
        <div className="min-w-0 flex-1 text-left">
          <div
            role="alert"
            className="inline-flex max-w-[92%] items-start gap-2 rounded-xl border border-(--nous-mars)/30 bg-(--nous-mars)/5 px-4 py-3 sm:max-w-[540px]"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-(--nous-mars)" />
            <div className="min-w-0">
              <p className="text-sm font-medium text-(--nous-fg-1)">
                This response failed to generate. Please try again.
              </p>
              {helperLine ? (
                <p className="mt-1 text-[12px] text-(--nous-fg-3)">
                  {helperLine}
                </p>
              ) : null}
            </div>
          </div>
          {retryable ? (
            <div className="mt-2 flex items-center gap-2">
              <button
                type="button"
                onClick={onRetry}
                disabled={retryDisabled}
                title={retryDisabled ? RETRY_UNAVAILABLE_REASON : undefined}
                className="inline-flex items-center gap-1.5 rounded-lg border border-(--nous-border-1) bg-(--nous-bg-2) px-3 py-1.5 text-[12px] font-medium text-(--nous-fg-1) transition-colors hover:border-(--nous-sol)/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-(--nous-sol) disabled:opacity-50"
              >
                <RotateCcw className="h-3.5 w-3.5" />
                Retry
              </button>
            </div>
          ) : null}
          <GeneratedArtifactCards
            message={message}
            isLatestAssistant={isLatestAssistant}
          />
        </div>
      </MessagePrimitive.Root>
    );
  }

  return (
    <MessagePrimitive.Root
      data-role="assistant"
      className="group relative mb-7 flex justify-start sm:mb-8"
    >
      <div className="min-w-0 flex-1 text-left">
        {message && <CompletedProgressSection message={message} />}
        {/* Execution plan — committed provenance for agent turns */}
        {(message?.plan && message.plan.length > 0) ||
        message?.planReasoning ? (
          <ChatInlinePlan
            plan={message.plan ?? []}
            reasoning={message.planReasoning}
            toolExecutions={message.toolExecutions}
          />
        ) : null}
        {/* Tool strip — tools/sources/time/tokens/stopped */}
        {message && (
          <ToolStrip
            {...getToolStripProps(
              message,
              // Unchanged count: cited sources, or every attached one when
              // the answer cited none.
              cited.length > 0 ? cited.length : allCitations.length
            )}
          />
        )}
        <MessageAttachments />
        <div className="nous-chat-body max-w-[720px] space-y-2">
          <MessageParts
            assistant
            assistantText={assistantText}
            executionByToolCallId={executionByToolCallId}
          />
        </div>
        {draftTasks.map((task) => (
          <DraftTaskStatus key={`${task.projectId}:${task.taskId}`} {...task} />
        ))}
        <GeneratedArtifactCards
          message={message}
          isLatestAssistant={isLatestAssistant}
        />
        <MessageError />
        {/* Citations footer chips — provenance over assertion */}
        {(cited.length > 0 || uncited.length > 0) && (
          <CitationChips
            citations={cited}
            uncited={uncited}
            diagnosticsTraceId={message?.diagnosticsTraceId}
            onCitationClick={onCitationClick}
          />
        )}
        {/* Copy / regenerate / rate read as one row, but rating sits beside
         * the action bar rather than inside it: ActionBarPrimitive.Root
         * *unmounts* when the message is not hovered, which would discard a
         * half-typed feedback note and hide a rating the reader already gave.
         *
         * Rating renders first so the bar mounting on hover extends the row
         * to the right instead of shifting the thumbs under the pointer.
         * Persisted (server-canonical) turns only — optimistic rows have no
         * id to PATCH. */}
        <div className="nous-msg-actionrow">
          {message?.id ? (
            <MessageFeedback
              messageId={message.id}
              feedback={message.feedback}
            />
          ) : null}
          <MessageActions
            assistant
            onRetry={onRetry}
            retryDisabled={retryDisabled}
          />
        </div>
      </div>
    </MessagePrimitive.Root>
  );
}

/**
 * Backstop for the transient out-of-bounds throw a message row can hit when
 * the external-store runtime's message array desyncs from the page list on
 * thread switch. {@link AuiMessageByIndex} now addresses rows by identity
 * (Unstable_MessageById renders null instead of resolving a missing
 * message), so this boundary no longer carries the crash — it remains as
 * defense in depth for the render-phase transient lookup throw that
 * @assistant-ui/react@0.15.37 still emits (see
 * {@link TRANSIENT_INDEX_ERROR_PATTERN} for the exact wording and source).
 * Anything else is a real bug — rethrow it to the app's error boundary rather
 * than silently swallow.
 */
function MessageByIndexRetry({
  resetKey,
  onRetry,
}: {
  resetKey: string;
  onRetry: (resetKey: string) => void;
}): null {
  const [adapterSettled, setAdapterSettled] = useState(false);

  useEffect(() => {
    // useExternalStoreRuntime installs its latest adapter in a parent passive
    // effect. The frame commits this sentinel after that adapter notification;
    // the following passive effect retries against the settled client lookup.
    let active = true;
    const frame = window.requestAnimationFrame(() => {
      if (active) setAdapterSettled(true);
    });
    return () => {
      active = false;
      window.cancelAnimationFrame(frame);
    };
  }, []);

  useEffect(() => {
    if (adapterSettled) onRetry(resetKey);
  }, [adapterSettled, onRetry, resetKey]);

  return null;
}

/**
 * The SDK's transient client-lookup error, version-coupled to the upstream
 * wording. Verified against @assistant-ui/react@0.15.37, whose nested
 * @assistant-ui/store@0.3.24 throws from `useClientLookup`
 * (dist/useClientLookup.js):
 *   `useClientLookup: index ${i} out of bounds (length: ${n}) (ignore if recovered)`
 *   `useClientLookup: key "${key}" not found (ignore if recovered)`
 * Guarded by `MessageByIndexBoundary SDK contract` in
 * __tests__/MessageByIndexBoundary.sdkContract.test.tsx, which drives the real
 * runtime into the index throw. On an @assistant-ui bump, run that test; if it
 * fails, match the new wording here and update the versions above.
 */
export const TRANSIENT_INDEX_ERROR_PATTERN = /out of bounds|useClientLookup/i;

export class MessageByIndexBoundary extends React.Component<
  { resetKey: string; children: ReactNode },
  { error: Error | null; lastResetKey: string }
> {
  private retriedResetKey: string | null = null;

  constructor(props: { resetKey: string; children: ReactNode }) {
    super(props);
    this.state = { error: null, lastResetKey: props.resetKey };
  }

  private static isTransientIndexError(error: Error): boolean {
    return TRANSIENT_INDEX_ERROR_PATTERN.test(error.message);
  }

  static getDerivedStateFromError(error: Error): { error: Error } {
    return { error };
  }

  static getDerivedStateFromProps(
    props: { resetKey: string },
    state: { error: Error | null; lastResetKey: string }
  ): { error: Error | null; lastResetKey: string } | null {
    // Runtime settled (count / message identity changed) — drop the transient
    // error and re-attempt on the next render. Does not remount children.
    if (props.resetKey !== state.lastResetKey) {
      return { error: null, lastResetKey: props.resetKey };
    }
    return null;
  }

  private retryTransientError = (retryKey: string): void => {
    if (this.props.resetKey !== retryKey || this.retriedResetKey === retryKey) {
      return;
    }
    this.retriedResetKey = retryKey;
    this.setState({ error: null });
  };

  componentDidUpdate(prevProps: { resetKey: string }): void {
    if (prevProps.resetKey === this.props.resetKey) return;
    if (this.retriedResetKey !== this.props.resetKey) {
      this.retriedResetKey = null;
    }
  }

  render(): ReactNode {
    const { error } = this.state;
    if (error) {
      // Retry only the SDK's transient client index lookup error (wording
      // pinned to @assistant-ui/react@0.15.37 / @assistant-ui/store@0.3.24,
      // see TRANSIENT_INDEX_ERROR_PATTERN). Other errors go to the
      // surrounding error boundary.
      if (MessageByIndexBoundary.isTransientIndexError(error)) {
        return this.retriedResetKey === this.props.resetKey ? null : (
          <MessageByIndexRetry
            resetKey={this.props.resetKey}
            onRetry={this.retryTransientError}
          />
        );
      }
      throw error;
    }
    return this.props.children;
  }
}

/** Per-row bindings for the runtime-rendered message components. The
 * components themselves are module-level (stable identity — see
 * {@link BOUND_MESSAGE_COMPONENTS}); the row's data reaches them through this
 * context instead of through closures baked into freshly-created functions. */
interface BoundMessageContextValue {
  message?: ChatPageMessage;
  /** True for the last assistant row in the runtime thread, including a
   * local error row with no persisted id. Anchors late generated files. */
  isLatestAssistant?: boolean;
  onRetry?: () => void;
  retryDisabled?: boolean;
  onEdit?: (newContent: string) => void;
  editDisabled?: boolean;
  onCitationClick?: OnCitationClick;
}

const BoundMessageContext = createContext<BoundMessageContextValue>({});

function BoundUserMessage(): ReactElement {
  const { message, onEdit, editDisabled } = useContext(BoundMessageContext);
  return (
    <AuiUserMessage
      message={message}
      onEdit={message?.role === 'user' ? onEdit : undefined}
      editDisabled={editDisabled}
    />
  );
}

function BoundAssistantMessage(): ReactElement {
  const {
    message,
    isLatestAssistant,
    onRetry,
    retryDisabled,
    onCitationClick,
  } = useContext(BoundMessageContext);
  return (
    <AuiAssistantMessage
      message={message}
      isLatestAssistant={isLatestAssistant}
      onRetry={onRetry}
      retryDisabled={retryDisabled}
      onCitationClick={onCitationClick}
    />
  );
}

// Module-level and frozen: a components map rebuilt per render (or per
// message/handler change) hands React a NEW component type, which unmounts and
// remounts the whole message subtree — resetting action-bar state, re-parsing
// markdown, and discarding an in-progress inline edit draft.
const BOUND_MESSAGE_COMPONENTS = {
  UserMessage: BoundUserMessage,
  AssistantMessage: BoundAssistantMessage,
} as const;

export function AuiMessageByIndex({
  index,
  message,
  onRetry,
  retryDisabled,
  onEdit,
  editDisabled,
  onCitationClick,
}: {
  index: number;
  /** Source message for this index — threaded through so the assistant
   * renderer can show plan/strip/citations from the committed data. */
  message?: ChatPageMessage;
  onRetry?: () => void;
  /** True while a regenerate cannot be accepted (a turn is in flight). */
  retryDisabled?: boolean;
  /** Edit-and-resend handler for user messages at this index. */
  onEdit?: (newContent: string) => void;
  /** True while a resend cannot be accepted (a turn is in flight). */
  editDisabled?: boolean;
  onCitationClick?: OnCitationClick;
}): ReactElement | null {
  // The external-store runtime syncs in a useEffect (post-commit), so on the
  // render where the page's message list changes (thread load/switch, first
  // send, pagination) the runtime can still hold the previous — possibly
  // empty — thread. Address the row by message identity, never by index: an
  // index-addressed scope re-resolves inside the runtime's store
  // notification (the passive-effect adapter swap) and throws
  // "useClientLookup: Index N out of bounds" from a non-render path that no
  // error boundary can catch. Unstable_MessageById renders null while its
  // id is absent from the runtime thread, so the stale frame renders
  // nothing and the effect-driven runtime sync re-renders this row in place.
  const runtimeMessageCount = useAuiState((s) => s.thread.messages.length);
  const runtimeMessageId = useAuiState((s) => s.thread.messages[index]?.id);
  // The page row's runtimeId IS the runtime message id (convertMessage).
  // Fall back to the runtime's own id at this index only when the caller
  // did not thread a page message through (e.g. a post-edit rerun).
  const rowMessageId = message?.runtimeId ?? runtimeMessageId;
  // Synchronous blanking on the runtime thread read: when the id has
  // left the runtime thread (empty store, thread switch, reconciliation),
  // render nothing THIS frame. Unstable_MessageById enforces the same
  // invariant on the tap store it reads, whose notification settles a tick
  // later — belt and suspenders, and neither path resolves an index.
  const runtimeHasRowId = useAuiState(
    (s) =>
      rowMessageId !== undefined &&
      s.thread.messages.some((m) => m.id === rowMessageId)
  );
  const isLatestAssistant = useAuiState(({ thread }) => {
    for (let i = thread.messages.length - 1; i >= 0; i -= 1) {
      const row = thread.messages[i];
      if (row?.role === 'assistant') return row.id === rowMessageId;
    }
    return false;
  });

  // The components map is module-level (stable identity); only the row's DATA
  // changes, and it travels by context so a message refresh re-renders the
  // subtree instead of remounting it.
  const bindings = useMemo<BoundMessageContextValue>(
    () => ({
      message,
      isLatestAssistant,
      onRetry,
      retryDisabled,
      onEdit,
      editDisabled,
      onCitationClick,
    }),
    [
      message,
      isLatestAssistant,
      onRetry,
      retryDisabled,
      onEdit,
      editDisabled,
      onCitationClick,
    ]
  );

  // Runtime empty and no row identity to address — render nothing for this
  // frame. The runtime's post-commit sync re-renders the row.
  if (!rowMessageId || !runtimeHasRowId) return null;

  // resetKey settles the boundary if a transient throw still occurs: count
  // changes on grow/shrink, and the row id changes on thread switch even
  // when counts match.
  return (
    <MessageByIndexBoundary resetKey={`${runtimeMessageCount}:${rowMessageId}`}>
      <BoundMessageContext.Provider value={bindings}>
        <ThreadPrimitive.Unstable_MessageById
          messageId={rowMessageId}
          components={BOUND_MESSAGE_COMPONENTS}
        />
      </BoundMessageContext.Provider>
    </MessageByIndexBoundary>
  );
}

export function AuiMessages(): ReactElement {
  return (
    <ThreadPrimitive.Messages>
      {({ message }): ReactNode => {
        if (message.role === 'user') return <AuiUserMessage />;
        if (message.role === 'assistant') return <AuiAssistantMessage />;
        return null;
      }}
    </ThreadPrimitive.Messages>
  );
}
