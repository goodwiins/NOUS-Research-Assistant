// The `context.usage` / `context.compacted` frames land in the chat store,
// keyed by the thread that owns the turn, on both the main and the confirm
// path. The composer meter reads them from there.
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createElement, type ReactElement, type ReactNode } from 'react';
import type { ChatPageMessage } from '@/components/chat/shared/cloudMessageView';
import type { UseChatStreamingParams } from '@/hooks/chat/useChatStreaming';
import type { AgentStreamCallbacks } from '@/services/agentChatService';
import { useChatStore } from '@/store/chat-store';
import { useAgentActivityStore } from '@/stores/agentActivityStore';

function wrapper({ children }: { children: ReactNode }): ReactElement {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return createElement(QueryClientProvider, { client }, children);
}

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

const streamMessageMock = vi.fn();
const streamConfirmMock = vi.fn();
const resumeStreamMock = vi.fn();
vi.mock('@/services/agentChatService', () => ({
  agentChatService: {
    streamMessage: (...args: unknown[]) => streamMessageMock(...args),
    streamConfirm: (...args: unknown[]) => streamConfirmMock(...args),
    resumeStream: (...args: unknown[]) => resumeStreamMock(...args),
  },
}));

vi.mock('@/services/workspaceService', () => ({
  workspaceService: {
    createThread: vi.fn(),
    createMessage: vi.fn().mockResolvedValue({ id: 'db-msg-1' }),
    listMessages: vi.fn().mockResolvedValue({ messages: [], has_more: false }),
  },
}));

const THREAD_ID = 'thread-T';
const USAGE = { used: 12000, budget: 24000, reserved: 1500 };
const COMPACTION = { round: 1, tokensBefore: 9000, tokensAfter: 800 };

function makeParams(): UseChatStreamingParams {
  return {
    messages: [] as ChatPageMessage[],
    displayedMessages: [] as ChatPageMessage[],
    setMessages: vi.fn(),
    conversations: [],
    setConversations: vi.fn(),
    activeConversationId: THREAD_ID,
    setActiveConversationId: vi.fn(),
    activeConversationIdRef: { current: THREAD_ID as string | null },
    dbConversation: null,
    setCurrentThread: vi.fn(),
    enableRAG: false,
  };
}

async function submitTurn(): Promise<void> {
  const { useChatStreaming } = await import('@/hooks/chat/useChatStreaming');
  const { result } = renderHook(() => useChatStreaming(makeParams()), {
    wrapper,
  });
  await act(async () => {
    await result.current.handleSubmit('hello');
  });
}

describe('useChatStreaming maps context frames into the chat store', () => {
  beforeEach(() => {
    streamMessageMock.mockReset();
    streamConfirmMock.mockReset();
    resumeStreamMock.mockReset();
    resumeStreamMock.mockResolvedValue({ status: 'idle' });
    useAgentActivityStore.setState({ runs: {}, currentThreadId: null });
    useChatStore.getState().reset();
    useChatStore.setState({
      currentThreadId: THREAD_ID,
      isStreaming: false,
      streamingThreadId: null,
    });
  });

  it('stores the usage reading and the compaction for the turn thread', async () => {
    streamMessageMock.mockImplementation(
      (_req: unknown, cb: AgentStreamCallbacks) => {
        cb.onContextUsage?.(USAGE);
        cb.onContextCompacted?.(COMPACTION);
        cb.onToken?.('answer');
        cb.onDone?.({});
        return Promise.resolve();
      }
    );

    await submitTurn();

    expect(useChatStore.getState().contextUsage[THREAD_ID]).toEqual({
      used: 12000,
      budget: 24000,
      reserved: 1500,
      compaction: { round: 1, tokensBefore: 9000, tokensAfter: 800 },
    });
  });

  it('keeps the compaction when a later reading replaces the usage', async () => {
    streamMessageMock.mockImplementation(
      (_req: unknown, cb: AgentStreamCallbacks) => {
        cb.onContextCompacted?.(COMPACTION);
        // Before any reading, the entry is a zero "no reading" placeholder.
        expect(useChatStore.getState().contextUsage[THREAD_ID]).toEqual({
          used: 0,
          budget: 0,
          reserved: 0,
          compaction: COMPACTION,
        });
        cb.onContextUsage?.(USAGE);
        cb.onContextUsage?.({ used: 15000, budget: 24000, reserved: 1500 });
        cb.onToken?.('answer');
        cb.onDone?.({});
        return Promise.resolve();
      }
    );

    await submitTurn();

    expect(useChatStore.getState().contextUsage[THREAD_ID]).toEqual({
      used: 15000,
      budget: 24000,
      reserved: 1500,
      compaction: COMPACTION,
    });
  });

  it('maps the frames on the confirm path too', async () => {
    resumeStreamMock.mockImplementation(
      async (threadId: string, _after: number, cb: AgentStreamCallbacks) => {
        cb.onConfirmation?.(threadId, {
          tool_name: 'create_note',
          tool_args: { title: 'parked' },
        });
        return { status: 'resumed' };
      }
    );
    streamConfirmMock.mockImplementation(
      async (_body: unknown, cb: AgentStreamCallbacks) => {
        cb.onContextUsage?.(USAGE);
        cb.onContextCompacted?.(COMPACTION);
        return undefined;
      }
    );

    const { useChatStreaming } = await import('@/hooks/chat/useChatStreaming');
    const { result } = renderHook(() => useChatStreaming(makeParams()), {
      wrapper,
    });
    await waitFor(() =>
      expect(result.current.pendingConfirmation).not.toBeNull()
    );
    await act(async () => {
      await result.current.handleConfirmation(true);
    });

    expect(streamConfirmMock).toHaveBeenCalledTimes(1);
    expect(useChatStore.getState().contextUsage[THREAD_ID]).toEqual({
      ...USAGE,
      compaction: COMPACTION,
    });
  });
});
