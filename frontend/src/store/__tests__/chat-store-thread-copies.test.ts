/**
 * chat-store owns chat thread rows. reconcileThreadCopies (thread slice) is
 * the single place that reconciles the copies outside it: the thread-search
 * Query cache, the agent widget's threads and the project links
 * (docs/engineering/frontend.md, "Legacy server-state stores").
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { MockInstance } from 'vitest';

vi.mock('@/services/workspaceService', () => ({
  workspaceService: {
    createThread: vi.fn(),
    updateThread: vi.fn(),
    deleteThread: vi.fn(),
    listThreads: vi.fn(),
    bulkResolveThreads: vi.fn(),
    bulkArchiveThreads: vi.fn(),
    bulkDeleteThreads: vi.fn(),
  },
}));

vi.mock('@/services/projectChatService', () => ({
  projectChatService: {
    listProjectThreads: vi.fn(),
    startChatFromProject: vi.fn(),
    linkThreadToProject: vi.fn(),
    unlinkThreadFromProject: vi.fn(),
    saveThreadToNote: vi.fn(),
  },
}));

vi.mock('@/services/agentChatService', () => ({
  agentChatService: {
    streamMessage: vi.fn(),
    startJob: vi.fn(),
    pollJob: vi.fn(),
    confirmAction: vi.fn(),
    listThreads: vi.fn().mockResolvedValue({ threads: [], total: 0 }),
    getThreadMessages: vi.fn().mockResolvedValue({ messages: [], total: 0 }),
  },
}));

import { QueryClient } from '@tanstack/react-query';
import { setAppQueryClient } from '@/lib/query-client';
import { agentChatService } from '@/services/agentChatService';
import { projectChatService } from '@/services/projectChatService';
import { workspaceService } from '@/services/workspaceService';
import { useAgentChatStore } from '@/store/agentChatStore';
import { useChatStore } from '@/store/chat-store';
import { useProjectChatStore } from '@/store/projectChatStore';
import type { AgentThread, PendingConfirmation } from '@/types/agent-chat';
import type { ProjectThread } from '@/types/project-chat';
import type { BulkThreadResponse, Thread } from '@/types/workspace';

const mockWorkspace = vi.mocked(workspaceService);
const mockProjectChat = vi.mocked(projectChatService);
const mockAgentChat = vi.mocked(agentChatService);

// A real client with no queries: invalidation is a no-op the spy observes.
// The spy is made per test because the config restores mocks after each.
const queryClient = new QueryClient();
let invalidateQueries: MockInstance<QueryClient['invalidateQueries']>;
const SEARCH_KEY = { queryKey: ['chat-thread-search'] };

// updated_at and last_message_at differ so a test can tell which field the
// agent copy and the project links read.
const makeThread = (overrides: Partial<Thread> = {}): Thread => ({
  id: 't1',
  conversation_id: 'c1',
  title: 'Old',
  status: 'active',
  message_count: 1,
  token_count: 0,
  message_branching: false,
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-02T00:00:00Z',
  last_message_at: '2026-11-03T00:00:00Z',
  ...overrides,
});

const makeAgentThread = (id: string, title = 'Old'): AgentThread => ({
  id,
  title,
  createdAt: new Date('2026-11-01T00:00:00Z'),
  updatedAt: new Date('2026-11-02T00:00:00Z'),
  messageCount: 1,
  projectId: 'p1',
});

const makeLink = (
  projectId: string,
  threadId: string,
  title = 'Old'
): ProjectThread => ({
  id: `pt-${projectId}-${threadId}`,
  project_id: projectId,
  thread_id: threadId,
  thread_title: title,
  conversation_id: 'c1',
  link_type: 'manual',
  linked_at: '2026-11-01T00:00:00Z',
  message_count: 1,
  last_message_at: '2026-11-03T00:00:00Z',
});

const makeConfirmation = (threadId: string): PendingConfirmation => ({
  threadId,
  assistantMessageId: `a-${threadId}`,
  jobId: threadId,
  origin: 'sse',
  tools: [],
  message: 'Approve?',
});

const bulkResponse = (
  results: BulkThreadResponse['results']
): BulkThreadResponse => ({
  total: results.length,
  succeeded: results.filter((r) => r.success).length,
  failed: results.filter((r) => !r.success).length,
  queued: 0,
  results,
});

function seed(): void {
  useChatStore.setState({
    threads: { c1: [makeThread(), makeThread({ id: 't2', title: 'Other' })] },
    threadToConversation: { t1: 'c1', t2: 'c1' },
  });
  useAgentChatStore.setState({
    threads: [makeAgentThread('t1'), makeAgentThread('t2', 'Other')],
    activeThreadId: 't1',
    messages: [
      {
        id: 'm1',
        role: 'user',
        content: 'hello',
        timestamp: new Date('2026-11-03T00:00:00Z'),
      },
    ],
    inputValue: 'draft',
    pendingConfirmations: {
      t1: makeConfirmation('t1'),
      t2: makeConfirmation('t2'),
    },
  });
  useProjectChatStore.setState({
    linkedThreads: {
      p1: [makeLink('p1', 't1'), makeLink('p1', 't2', 'Other')],
      p2: [makeLink('p2', 't1')],
    },
  });
}

const agentThread = (id: string): AgentThread | undefined =>
  useAgentChatStore.getState().threads.find((t) => t.id === id);

const linksFor = (threadId: string): ProjectThread[] =>
  Object.values(useProjectChatStore.getState().linkedThreads)
    .flat()
    .filter((link) => link.thread_id === threadId);

describe('chat-store thread copies', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useChatStore.getState().reset();
    useAgentChatStore.getState().reset();
    useProjectChatStore.getState().reset();
    invalidateQueries = vi.spyOn(queryClient, 'invalidateQueries');
    setAppQueryClient(queryClient);
    mockWorkspace.listThreads.mockResolvedValue({ threads: [], total: 0 });
    mockProjectChat.listProjectThreads.mockResolvedValue({
      threads: [],
      total: 0,
    });
    seed();
  });

  afterEach(() => {
    setAppQueryClient(null);
  });

  describe('deleted', () => {
    it('reaches search, the agent widget and every project link', async () => {
      mockWorkspace.deleteThread.mockResolvedValue(undefined);

      const deleted = await useChatStore.getState().deleteThread('t1');

      expect(deleted).toBe(true);
      expect(invalidateQueries).toHaveBeenCalledWith(SEARCH_KEY);
      const agent = useAgentChatStore.getState();
      expect(agent.threads.map((t) => t.id)).toEqual(['t2']);
      expect(agent.activeThreadId).toBeNull();
      expect(agent.messages).toEqual([]);
      expect(agent.inputValue).toBe('draft');
      expect(agent.isStreaming).toBe(false);
      expect(agent.isConfirming).toBe(false);
      expect(agent.messagesError).toBeNull();
      expect(agent.currentPlan).toBeNull();
      expect(agent.pendingConfirmations.t1).toBeUndefined();
      expect(agent.pendingConfirmations.t2).toEqual(makeConfirmation('t2'));
      expect(linksFor('t1')).toEqual([]);
      expect(linksFor('t2')).toHaveLength(1);
      expect(useProjectChatStore.getState().linkedThreads.p2).toEqual([]);
    });

    it('aborts the in-flight generation of the deleted active thread', async () => {
      mockWorkspace.deleteThread.mockResolvedValue(undefined);
      const controller = new AbortController();
      useAgentChatStore.setState({
        _abortController: controller,
        isStreaming: true,
      });

      await useChatStore.getState().deleteThread('t1');

      expect(controller.signal.aborted).toBe(true);
      expect(useAgentChatStore.getState()._abortController).toBeNull();
      expect(useAgentChatStore.getState().isStreaming).toBe(false);
    });

    it('settles a transcript load that is pending when the active thread is deleted', async () => {
      mockWorkspace.deleteThread.mockResolvedValue(undefined);
      let settleLoad: (value: { messages: []; total: number }) => void = () =>
        undefined;
      mockAgentChat.getThreadMessages.mockReturnValueOnce(
        new Promise((resolve) => {
          settleLoad = resolve;
        })
      );
      useAgentChatStore.getState().selectThread('t1');
      const load = useAgentChatStore.getState().loadThreadMessages('t1');
      expect(useAgentChatStore.getState().isLoadingMessages).toBe(true);

      await useChatStore.getState().deleteThread('t1');
      settleLoad({ messages: [], total: 0 });
      await load;

      const agent = useAgentChatStore.getState();
      expect(agent.isLoadingMessages).toBe(false);
      expect(agent.activeThreadId).toBeNull();
      expect(agent.messages).toEqual([]);
    });

    it('leaves the transcript alone when the deleted thread is not active', async () => {
      mockWorkspace.deleteThread.mockResolvedValue(undefined);
      const { messages } = useAgentChatStore.getState();

      await useChatStore.getState().deleteThread('t2');

      const agent = useAgentChatStore.getState();
      expect(agent.threads.map((t) => t.id)).toEqual(['t1']);
      expect(agent.activeThreadId).toBe('t1');
      expect(agent.messages).toEqual(messages);
      expect(agent.pendingConfirmations.t1).toEqual(makeConfirmation('t1'));
      expect(agent.pendingConfirmations.t2).toBeUndefined();
      expect(linksFor('t2')).toEqual([]);
      expect(linksFor('t1')).toHaveLength(2);
    });
  });

  describe('updated', () => {
    const expectCopiesMatch = (thread: Thread): void => {
      expect(agentThread('t1')).toMatchObject({
        title: thread.title,
        messageCount: thread.message_count,
        updatedAt: new Date(thread.updated_at),
      });
      const links = linksFor('t1');
      expect(links).toHaveLength(2);
      for (const link of links) {
        expect(link).toMatchObject({
          thread_title: thread.title,
          message_count: thread.message_count,
          last_message_at: thread.last_message_at,
        });
      }
      expect(invalidateQueries).toHaveBeenCalledWith(SEARCH_KEY);
    };

    it('reaches every copy on rename, status update and resolve', async () => {
      const renamed = makeThread({
        title: 'Renamed',
        message_count: 7,
        updated_at: '2026-12-02T00:00:00Z',
        last_message_at: '2026-12-01T00:00:00Z',
      });
      mockWorkspace.updateThread.mockResolvedValueOnce(renamed);
      await useChatStore.getState().updateThread('t1', { title: 'Renamed' });
      expectCopiesMatch(renamed);

      invalidateQueries.mockClear();
      const archived = makeThread({
        title: 'Archived',
        status: 'archived',
        message_count: 8,
        updated_at: '2026-12-04T00:00:00Z',
        last_message_at: '2026-12-03T00:00:00Z',
      });
      mockWorkspace.updateThread.mockResolvedValueOnce(archived);
      await useChatStore.getState().updateThread('t1', {
        status: 'archived',
      });
      expectCopiesMatch(archived);

      invalidateQueries.mockClear();
      const resolved = makeThread({
        title: 'Resolved',
        status: 'resolved',
        message_count: 9,
        updated_at: '2026-12-06T00:00:00Z',
        last_message_at: '2026-12-05T00:00:00Z',
      });
      mockWorkspace.updateThread.mockResolvedValueOnce(resolved);
      await useChatStore.getState().resolveThread('t1');
      expectCopiesMatch(resolved);

      // Other agent fields stay as they were.
      expect(agentThread('t1')).toMatchObject({
        createdAt: new Date('2026-11-01T00:00:00Z'),
        projectId: 'p1',
      });
      expect(agentThread('t2')?.title).toBe('Other');
    });

    it('maps a null title to Untitled for the widget and keeps the link title', async () => {
      mockWorkspace.updateThread.mockResolvedValue(
        makeThread({ title: null, message_count: 4 })
      );

      await useChatStore.getState().updateThread('t1', { summary: 'x' });

      expect(agentThread('t1')?.title).toBe('Untitled');
      for (const link of linksFor('t1')) {
        expect(link.thread_title).toBe('Old');
        expect(link.message_count).toBe(4);
      }
    });

    it('does not add a thread the widget does not hold', async () => {
      useChatStore.setState({
        threads: { c1: [makeThread({ id: 't3' })] },
        threadToConversation: { t3: 'c1' },
      });
      mockWorkspace.updateThread.mockResolvedValue(
        makeThread({ id: 't3', title: 'New title' })
      );

      await useChatStore.getState().updateThread('t3', { title: 'New title' });

      expect(agentThread('t3')).toBeUndefined();
      expect(useAgentChatStore.getState().threads).toHaveLength(2);
      expect(invalidateQueries).toHaveBeenCalledWith(SEARCH_KEY);
    });
  });

  describe('bulk operations', () => {
    it('bulkDeleteThreads removes only the successful ids', async () => {
      mockWorkspace.bulkDeleteThreads.mockResolvedValue(
        bulkResponse([
          { thread_id: 't1', success: true, queued: false },
          { thread_id: 't2', success: false, queued: false, error: 'nope' },
        ])
      );

      await useChatStore.getState().bulkDeleteThreads(['t1', 't2']);

      expect(useAgentChatStore.getState().threads.map((t) => t.id)).toEqual([
        't2',
      ]);
      expect(linksFor('t1')).toEqual([]);
      expect(linksFor('t2')).toHaveLength(1);
      expect(invalidateQueries).toHaveBeenCalledWith(SEARCH_KEY);
    });

    it.each([
      ['bulkResolveThreads', 'resolved'],
      ['bulkArchiveThreads', 'archived'],
    ] as const)(
      '%s patches only successful results that carry a thread',
      async (action, status) => {
        const t1 = makeThread({
          status,
          title: 'Bulk',
          message_count: 5,
          updated_at: '2026-12-08T00:00:00Z',
          last_message_at: '2026-12-07T00:00:00Z',
        });
        const response = bulkResponse([
          { thread_id: 't1', success: true, queued: false, thread: t1 },
          // A failed result that still carries a row must not reach the
          // copies.
          {
            thread_id: 't2',
            success: false,
            queued: false,
            error: 'nope',
            thread: makeThread({
              id: 't2',
              title: 'Failed row',
              message_count: 99,
            }),
          },
          { thread_id: 't3', success: true, queued: false },
        ]);
        mockWorkspace[action].mockResolvedValue(response);
        // t3 has copies but its successful result carries no row: they stay.
        useAgentChatStore.setState((state) => ({
          threads: [...state.threads, makeAgentThread('t3', 'Third')],
        }));
        useProjectChatStore.setState((state) => ({
          linkedThreads: {
            ...state.linkedThreads,
            p2: [...state.linkedThreads.p2, makeLink('p2', 't3', 'Third')],
          },
        }));
        useChatStore.setState({
          selectedThreadIds: new Set(['t1', 't2', 't3']),
        });

        const result = await useChatStore.getState()[action]();

        expect(result).toEqual(response);
        expect(useChatStore.getState().error).toBeNull();

        expect(agentThread('t1')).toMatchObject({
          title: 'Bulk',
          messageCount: 5,
          updatedAt: new Date('2026-12-08T00:00:00Z'),
        });
        for (const link of linksFor('t1')) {
          expect(link.last_message_at).toBe('2026-12-07T00:00:00Z');
        }
        expect(agentThread('t2')).toMatchObject({
          title: 'Other',
          messageCount: 1,
        });
        expect(linksFor('t2')[0]).toMatchObject({
          thread_title: 'Other',
          message_count: 1,
        });
        expect(agentThread('t3')).toEqual(makeAgentThread('t3', 'Third'));
        expect(linksFor('t3')).toEqual([makeLink('p2', 't3', 'Third')]);
        expect(invalidateQueries).toHaveBeenCalledWith(SEARCH_KEY);
      }
    );
  });

  describe('failed mutations reconcile nothing', () => {
    it('keeps every copy when deleteThread rejects', async () => {
      mockWorkspace.deleteThread.mockRejectedValue(new Error('boom'));

      const deleted = await useChatStore.getState().deleteThread('t1');

      expect(deleted).toBe(false);
      expect(agentThread('t1')).toBeDefined();
      expect(useAgentChatStore.getState().activeThreadId).toBe('t1');
      expect(linksFor('t1')).toHaveLength(2);
      expect(invalidateQueries).not.toHaveBeenCalled();
    });

    it('keeps every copy when updateThread rejects', async () => {
      mockWorkspace.updateThread.mockRejectedValue(new Error('boom'));

      const thread = await useChatStore
        .getState()
        .updateThread('t1', { title: 'Renamed' });

      expect(thread).toBeNull();
      expect(agentThread('t1')?.title).toBe('Old');
      for (const link of linksFor('t1')) {
        expect(link.thread_title).toBe('Old');
      }
      expect(invalidateQueries).not.toHaveBeenCalled();
    });
  });

  describe('created', () => {
    it('createThread invalidates search and does not reload the list', async () => {
      mockWorkspace.createThread.mockResolvedValue(
        makeThread({ id: 't9', title: 'Fresh' })
      );

      await useChatStore.getState().createThread({ conversation_id: 'c1' });

      expect(invalidateQueries).toHaveBeenCalledWith(SEARCH_KEY);
      expect(mockWorkspace.listThreads).not.toHaveBeenCalled();
      expect(useChatStore.getState().threads.c1[0].id).toBe('t9');
    });

    it.each([
      ['reloads a list chat-store holds', 'c1', true],
      ['does not load a list chat-store has not loaded', 'c-unknown', false],
    ] as const)(
      'startChatFromProject %s',
      async (_label, conversationId, expectLoad) => {
        const loadThreads = vi.spyOn(useChatStore.getState(), 'loadThreads');
        mockProjectChat.startChatFromProject.mockResolvedValue({
          thread_id: 't9',
          conversation_id: conversationId,
          project_thread_id: 'pt-9',
          document_scope: [],
        });

        const response = await useProjectChatStore
          .getState()
          .startChatFromProject('p1', { initial_message: 'hi' });

        expect(response?.thread_id).toBe('t9');
        expect(invalidateQueries).toHaveBeenCalledWith(SEARCH_KEY);
        if (expectLoad) {
          expect(loadThreads).toHaveBeenCalledWith(conversationId);
        } else {
          expect(loadThreads).not.toHaveBeenCalled();
        }
        loadThreads.mockRestore();
      }
    );

    it('a failed startChatFromProject reconciles nothing', async () => {
      mockProjectChat.startChatFromProject.mockRejectedValue(new Error('boom'));

      await useProjectChatStore
        .getState()
        .startChatFromProject('p1', { initial_message: 'hi' });

      expect(invalidateQueries).not.toHaveBeenCalled();
      expect(mockWorkspace.listThreads).not.toHaveBeenCalled();
    });

    it('an agent send that starts a new thread invalidates search', async () => {
      useAgentChatStore.setState({ activeThreadId: null, messages: [] });
      mockAgentChat.streamMessage.mockImplementation(
        async (_request, callbacks) => {
          callbacks.onTrace?.('t-new');
          callbacks.onDone?.();
        }
      );

      useAgentChatStore.getState().setInputValue('hello');
      await useAgentChatStore.getState().sendMessage();

      expect(useAgentChatStore.getState().activeThreadId).toBe('t-new');
      expect(invalidateQueries).toHaveBeenCalledWith(SEARCH_KEY);
    });

    it('an agent send on an existing thread does not', async () => {
      useAgentChatStore.setState({ pendingConfirmations: {} });
      mockAgentChat.streamMessage.mockImplementation(
        async (_request, callbacks) => {
          callbacks.onTrace?.('t1');
          callbacks.onDone?.();
        }
      );

      useAgentChatStore.getState().setInputValue('hello');
      await useAgentChatStore.getState().sendMessage();

      expect(useAgentChatStore.getState().activeThreadId).toBe('t1');
      expect(invalidateQueries).not.toHaveBeenCalledWith(SEARCH_KEY);
    });
  });
});
