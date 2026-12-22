/**
 * Thread CRUD + bulk thread actions.
 *
 * Split out of chat-store.ts (Task 5.4) with no behavior change. Deleting a
 * thread must also clear its cached messages/pagination/freshness (the
 * message-slice's coupled triple) and abort its in-flight newest-page
 * request — that cross-cutting cleanup lives here because thread deletion
 * owns the "when", even though the fields belong to the message slice.
 */
import {
  BulkThreadResponse,
  ThreadCreate,
  ThreadStatus,
  ThreadUpdate,
} from '@/types/workspace';
import type { Thread } from '@/types/workspace';
import { getErrorStatus } from '@/lib/error-status';
import { getAppQueryClient } from '@/lib/query-client';
import { workspaceService } from '@/services/workspaceService';
import { useAgentChatStore } from '@/store/agentChatStore';
import { useChatStore } from '@/store/chat-store';
import { useProjectChatStore } from '@/store/projectChatStore';
import { dropConversationLocally } from '../conversationCache';
import { captureChatSession } from '../requestCoordinator';
import type { ChatSliceCreator } from '../types';
import { removeItemFromRecord, updateItemInRecord } from '../recordIndex';
import {
  abortNewestPageRequest,
  markThreadDeleted,
} from '../requestCoordinator';

export interface ThreadSlice {
  loadThreads: (conversationId: string) => Promise<void>;
  createThread: (data: ThreadCreate) => Promise<Thread | null>;
  updateThread: (id: string, data: ThreadUpdate) => Promise<Thread | null>;
  deleteThread: (id: string) => Promise<boolean>;
  resolveThread: (id: string) => Promise<Thread | null>;
  reopenThread: (id: string) => Promise<Thread | null>;

  toggleSelectMode: () => void;
  toggleThreadSelection: (threadId: string) => void;
  selectAllThreads: (threadIds?: string[]) => void;
  clearSelection: () => void;
  bulkResolveThreads: () => Promise<BulkThreadResponse | null>;
  bulkArchiveThreads: () => Promise<BulkThreadResponse | null>;
  bulkSummarizeThreads: () => Promise<BulkThreadResponse | null>;
  bulkDeleteThreads: (ids?: string[]) => Promise<BulkThreadResponse | null>;
}

/** A change to a chat thread row that copies outside chat-store mirror. */
export type ThreadCopyChange =
  | { type: 'updated'; thread: Thread }
  | { type: 'deleted'; threadId: string }
  | { type: 'created'; conversationId?: string };

/**
 * The single place that reconciles copies of a chat thread outside
 * chat-store (docs/engineering/frontend.md, "Legacy server-state stores"):
 * the thread-search Query cache, the agent widget's thread list and the
 * project links. The owning stores apply the change through their own
 * actions. Not ordering-safe against concurrent list loads or delayed
 * mutation responses. Cross-store reads happen only inside this body: the
 * stores import each other in a cycle.
 */
export function reconcileThreadCopies(change: ThreadCopyChange): void {
  void getAppQueryClient()?.invalidateQueries({
    queryKey: ['chat-thread-search'],
  });
  if (change.type === 'created') {
    // A thread created outside chat-store reaches a conversation list only
    // when chat-store already holds that list.
    const { conversationId } = change;
    if (
      conversationId &&
      useChatStore.getState().threads[conversationId] !== undefined
    ) {
      void useChatStore.getState().loadThreads(conversationId);
    }
    return;
  }
  useAgentChatStore.getState().reconcileChatThread(change);
  useProjectChatStore.getState().reconcileThreadLinks(change);
}

// Identity for in-flight loadThreads calls, keyed by conversation. Module
// scope (outside Immer) like requestCoordinator. A superseded request —
// same conversation re-loaded (A → B → A) — must not commit a stale thread
// list, set a stale error, or fire stale-data recovery over the newer load's
// state. Unique token objects (not counters): the latest request deletes its
// entry on settle, and object identity can't be recycled the way a reset
// counter can, so a slow request from an earlier cycle can never match.
const loadThreadsRequestTokens = new Map<string, object>();

export const createThreadSlice: ChatSliceCreator<ThreadSlice> = (set, get) => ({
  loadThreads: async (conversationId) => {
    const isCurrentSession = captureChatSession();
    const requestToken = {};
    loadThreadsRequestTokens.set(conversationId, requestToken);
    set((state) => {
      state.isLoadingThreads = true;
      state.error = null;
    });

    try {
      console.log(
        '[ChatStore] Loading threads for conversation:',
        conversationId
      );
      const response = await workspaceService.listThreads(conversationId);
      if (!isCurrentSession()) return;
      if (loadThreadsRequestTokens.get(conversationId) !== requestToken) {
        return; // superseded by a newer load — the newer request owns state
      }
      console.log(
        '[ChatStore] Loaded threads:',
        response.threads.length,
        response.threads
      );
      set((state) => {
        state.threads[conversationId] = response.threads;
        // Populate reverse index for O(1) lookup (GOO-86)
        for (const thread of response.threads) {
          state.threadToConversation[thread.id] = conversationId;
        }
        state.isLoadingThreads = false;
      });
    } catch (error) {
      if (!isCurrentSession()) return;
      if (loadThreadsRequestTokens.get(conversationId) !== requestToken) {
        return; // superseded — no stale error, no stale-data recovery
      }
      console.error('[ChatStore] Error loading threads:', error);

      // Handle 404 - conversation not found (stale data)
      if (getErrorStatus(error) === 404) {
        // A late 404 for a conversation the user has already navigated away
        // from must not nuke the (valid) current selection — only recover
        // when the failed load still targets the current conversation.
        if (get().currentConversationId !== conversationId) {
          console.warn(
            '[ChatStore] Ignoring stale 404 for superseded conversation:',
            conversationId
          );
          set((state) => {
            state.isLoadingThreads = false;
          });
          return;
        }
        console.warn(
          '[ChatStore] Conversation not found (404) - dropping it and reloading the workspace conversations'
        );
        // Recover only the conversation (it may be deleted elsewhere, or
        // access-denied which the backend also reports as 404). Keep the
        // workspace selection and list; a workspace-level 404 is handled by
        // loadConversations.
        const workspaceId = get().currentWorkspaceId;
        dropConversationLocally(get, set, conversationId, 'not-found');
        set((state) => {
          state.isLoadingThreads = false;
        });
        if (workspaceId) {
          await get().loadConversations(workspaceId);
        }
        return;
      }

      set((state) => {
        state.error = 'Failed to load threads';
        state.isLoadingThreads = false;
      });
    } finally {
      // Bound the map: the latest request removes its entry on settle. Any
      // still-in-flight older request already fails the token check.
      if (loadThreadsRequestTokens.get(conversationId) === requestToken) {
        loadThreadsRequestTokens.delete(conversationId);
      }
    }
  },

  createThread: async (data) => {
    const isCurrentSession = captureChatSession();
    try {
      const thread = await workspaceService.createThread(data);
      if (!isCurrentSession()) return null;
      set((state) => {
        const conversationId = data.conversation_id;
        if (!state.threads[conversationId]) {
          state.threads[conversationId] = [];
        }
        state.threads[conversationId].unshift(thread);
        // Populate reverse index (GOO-86)
        state.threadToConversation[thread.id] = conversationId;
      });
      // The row is already in its list: invalidate search only.
      reconcileThreadCopies({ type: 'created' });
      return thread;
    } catch (error) {
      if (!isCurrentSession()) return null;
      console.error('[ChatStore] Error creating thread:', error);
      set((state) => {
        state.error = 'Failed to create thread';
      });
      return null;
    }
  },

  updateThread: async (id, data) => {
    const isCurrentSession = captureChatSession();
    try {
      const thread = await workspaceService.updateThread(id, data);
      if (!isCurrentSession()) return null;
      set((state) => {
        const conversationId = thread.conversation_id;
        const threads = state.threads[conversationId] || [];
        const index = threads.findIndex((t) => t.id === id);
        if (index !== -1) {
          state.threads[conversationId][index] = thread;
        }
      });
      reconcileThreadCopies({ type: 'updated', thread });
      return thread;
    } catch (error) {
      if (!isCurrentSession()) return null;
      console.error('[ChatStore] Error updating thread:', error);
      set((state) => {
        state.error = 'Failed to update thread';
      });
      return null;
    }
  },

  deleteThread: async (id) => {
    const isCurrentSession = captureChatSession();
    try {
      await workspaceService.deleteThread(id);
      if (!isCurrentSession()) return false;
      markThreadDeleted(id);
      abortNewestPageRequest(id);
      set((state) => {
        // Use O(1) reverse index lookup (GOO-86)
        removeItemFromRecord(state.threads, id, state.threadToConversation);
        for (const message of state.messages[id] || []) {
          delete state.messageToThread[message.id];
        }
        delete state.messages[id];
        delete state.messagePagination[id];
        delete state.messageFreshness[id];
        if (state.currentThreadId === id) {
          state.currentThreadId = null;
        }
      });
      reconcileThreadCopies({ type: 'deleted', threadId: id });
      return true;
    } catch (error) {
      if (!isCurrentSession()) return false;
      console.error('[ChatStore] Error deleting thread:', error);
      set((state) => {
        state.error = 'Failed to delete thread';
      });
      return false;
    }
  },

  resolveThread: async (id) => {
    return get().updateThread(id, { status: ThreadStatus.RESOLVED });
  },

  reopenThread: async (id) => {
    return get().updateThread(id, { status: ThreadStatus.ACTIVE });
  },

  toggleSelectMode: () => {
    set((state) => {
      state.isSelectMode = !state.isSelectMode;
      if (!state.isSelectMode) {
        state.selectedThreadIds = new Set();
      }
    });
  },

  toggleThreadSelection: (threadId) => {
    set((state) => {
      const newSet = new Set(state.selectedThreadIds);
      if (newSet.has(threadId)) {
        newSet.delete(threadId);
      } else {
        newSet.add(threadId);
      }
      state.selectedThreadIds = newSet;
    });
  },

  selectAllThreads: (threadIds) => {
    set((state) => {
      if (threadIds) {
        state.selectedThreadIds = new Set(threadIds);
      } else {
        const conversationId = state.currentConversationId;
        if (!conversationId) return;
        const threads = state.threads[conversationId] || [];
        state.selectedThreadIds = new Set(threads.map((t) => t.id));
      }
    });
  },

  clearSelection: () => {
    set((state) => {
      state.selectedThreadIds = new Set();
    });
  },

  bulkResolveThreads: async () => {
    const isCurrentSession = captureChatSession();
    const state = get();
    const threadIds = Array.from(state.selectedThreadIds);
    if (threadIds.length === 0) return null;

    try {
      const response = await workspaceService.bulkResolveThreads(threadIds);
      if (!isCurrentSession()) return null;

      // Update local state for successful threads
      set((state) => {
        for (const result of response.results) {
          if (result.success && result.thread) {
            // Use O(1) reverse index lookup (GOO-86)
            updateItemInRecord(
              state.threads,
              result.thread_id,
              result.thread,
              state.threadToConversation
            );
          }
        }
        state.selectedThreadIds = new Set();
        state.isSelectMode = false;
      });
      for (const result of response.results) {
        if (result.success && result.thread) {
          reconcileThreadCopies({ type: 'updated', thread: result.thread });
        }
      }

      return response;
    } catch (error) {
      if (!isCurrentSession()) return null;
      console.error('[ChatStore] Error bulk resolving threads:', error);
      set((state) => {
        state.error = 'Failed to resolve threads';
      });
      return null;
    }
  },

  bulkArchiveThreads: async () => {
    const isCurrentSession = captureChatSession();
    const state = get();
    const threadIds = Array.from(state.selectedThreadIds);
    if (threadIds.length === 0) return null;

    try {
      const response = await workspaceService.bulkArchiveThreads(threadIds);
      if (!isCurrentSession()) return null;

      set((state) => {
        for (const result of response.results) {
          if (result.success && result.thread) {
            // Use O(1) reverse index lookup (GOO-86)
            updateItemInRecord(
              state.threads,
              result.thread_id,
              result.thread,
              state.threadToConversation
            );
          }
        }
        state.selectedThreadIds = new Set();
        state.isSelectMode = false;
      });
      for (const result of response.results) {
        if (result.success && result.thread) {
          reconcileThreadCopies({ type: 'updated', thread: result.thread });
        }
      }

      return response;
    } catch (error) {
      if (!isCurrentSession()) return null;
      console.error('[ChatStore] Error bulk archiving threads:', error);
      set((state) => {
        state.error = 'Failed to archive threads';
      });
      return null;
    }
  },

  bulkSummarizeThreads: async () => {
    const isCurrentSession = captureChatSession();
    const state = get();
    const threadIds = Array.from(state.selectedThreadIds);
    if (threadIds.length === 0) return null;

    try {
      const response = await workspaceService.bulkSummarizeThreads(threadIds);
      if (!isCurrentSession()) return null;

      // Summarization is async, so we just clear selection and wait for WebSocket updates
      // or return the response so the UI can show a toast
      set((state) => {
        state.selectedThreadIds = new Set();
        state.isSelectMode = false;
      });

      return response;
    } catch (error) {
      if (!isCurrentSession()) return null;
      console.error('[ChatStore] Error bulk summarizing threads:', error);
      set((state) => {
        state.error = 'Failed to summarize threads';
      });
      return null;
    }
  },

  bulkDeleteThreads: async (ids) => {
    const isCurrentSession = captureChatSession();
    const state = get();
    // Explicit ids come from the delete dialog; fall back to the sidebar's
    // select-mode set when invoked without arguments.
    const threadIds = ids ?? Array.from(state.selectedThreadIds);
    if (threadIds.length === 0) return null;

    try {
      const response = await workspaceService.bulkDeleteThreads(threadIds);
      if (!isCurrentSession()) return null;
      for (const result of response.results) {
        if (result.success) {
          abortNewestPageRequest(result.thread_id);
        }
      }

      set((state) => {
        for (const result of response.results) {
          if (result.success) {
            // Use O(1) reverse index lookup + cleanup (GOO-86)
            removeItemFromRecord(
              state.threads,
              result.thread_id,
              state.threadToConversation
            );
            for (const message of state.messages[result.thread_id] || []) {
              delete state.messageToThread[message.id];
            }
            delete state.messages[result.thread_id];
            delete state.messagePagination[result.thread_id];
            delete state.messageFreshness[result.thread_id];
          }
        }

        // Clear current thread only if its delete actually SUCCEEDED — a
        // failed delete leaves the thread alive server-side and still
        // validly selected (clearing on requested ids deselected it anyway).
        const deletedIds = new Set(
          response.results
            .filter((result) => result.success)
            .map((result) => result.thread_id)
        );
        if (state.currentThreadId && deletedIds.has(state.currentThreadId)) {
          state.currentThreadId = null;
        }

        state.selectedThreadIds = new Set();
        state.isSelectMode = false;
      });
      for (const result of response.results) {
        if (result.success) {
          reconcileThreadCopies({
            type: 'deleted',
            threadId: result.thread_id,
          });
        }
      }

      return response;
    } catch (error) {
      if (!isCurrentSession()) return null;
      console.error('[ChatStore] Error bulk deleting threads:', error);
      set((state) => {
        state.error = 'Failed to delete threads';
      });
      return null;
    }
  },
});
