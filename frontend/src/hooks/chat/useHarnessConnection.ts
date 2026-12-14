'use client';

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { agentChatService } from '@/services/agentChatService';
import { harnessService } from '@/services/harnessService';
import type {
  HarnessDevice,
  HarnessWorkspace,
  NativeDecision,
  NativeRequestView,
} from '@/services/harnessService';
import { useAuthStore } from '@/store/authStore';

export type HarnessProvider = 'nous' | 'codex';
export type HarnessConnectionState =
  'idle' | 'connecting' | 'connected' | 'lost' | 'reconciling' | 'stopping';

interface HarnessSelection {
  executionProvider: HarnessProvider;
  deviceId: string | null;
  workspaceId: string | null;
}

const EMPTY_SELECTION: HarnessSelection = {
  executionProvider: 'nous',
  deviceId: null,
  workspaceId: null,
};

interface HarnessRuntimeState {
  connectionState: HarnessConnectionState;
  runId: string | null;
  pendingRequests: NativeRequestView[];
}

const EMPTY_RUNTIME_STATE: HarnessRuntimeState = {
  connectionState: 'idle',
  runId: null,
  pendingRequests: [],
};

function selectionKey(userId: string | null, threadId: string | null): string {
  return `nous:harness-selection:${userId ?? 'anonymous'}:${threadId ?? 'draft'}`;
}

function readSelection(key: string): HarnessSelection {
  if (typeof window === 'undefined') return EMPTY_SELECTION;
  try {
    const value = JSON.parse(window.localStorage.getItem(key) ?? 'null');
    if (!value || typeof value !== 'object') return EMPTY_SELECTION;
    return {
      executionProvider: value.executionProvider === 'codex' ? 'codex' : 'nous',
      deviceId: typeof value.deviceId === 'string' ? value.deviceId : null,
      workspaceId:
        typeof value.workspaceId === 'string' ? value.workspaceId : null,
    };
  } catch {
    return EMPTY_SELECTION;
  }
}

function hasStoredSelection(key: string): boolean {
  if (typeof window === 'undefined') return false;
  try {
    return window.localStorage.getItem(key) !== null;
  } catch {
    return false;
  }
}

function isTerminal(type: string): boolean {
  return type === 'done' || type === 'error' || type === 'confirmation';
}

/** Shown in the composer and in the chat bubble for the server's
 * `device_bound_to_another_chat` error category. */
export const BOUND_TO_ANOTHER_CHAT_MESSAGE =
  'This computer is bound to another chat — connect it to this chat or pick another computer.';

/** Shown in the chat bubble for the server's `device_not_connected_to_project`
 * error category: the computer holds neither an account approval nor an
 * approval for this chat's project, or the folder cannot be used here. */
export const NOT_CONNECTED_TO_PROJECT_MESSAGE =
  "This computer isn't connected to this project.";

/** Query key prefix of the paired-computer list; the user id follows. */
const DEVICES_QUERY_KEY = ['harness', 'devices'] as const;

/**
 * A computer whose every run consent is bound to other chats (Plan 06 slice 2)
 * cannot run Codex in this one: the server refuses to mint for it. A draft
 * (threadId null) is a new chat, so it is another chat too. Data missing from
 * an older backend never blocks.
 */
function boundToAnotherChat(
  device: HarnessDevice,
  threadId: string | null
): boolean {
  const bound: unknown = device.bound_thread_ids;
  return (
    Array.isArray(bound) &&
    bound.length > 0 &&
    (threadId === null || !bound.includes(threadId))
  );
}

const NO_PROJECT_MESSAGE = 'Codex runs only in chats that belong to a project.';
const NO_CONNECTED_COMPUTER_MESSAGE =
  'None of your paired computers is connected to this project.';

/**
 * Whether this computer may run Codex for the chat's project: it holds an
 * account approval, a project approval for that project, or a project
 * approval bound to this chat (the server names a chat-bound approval only in
 * bound_thread_ids, not in project_ids). A backend older than account
 * connections sends neither account field; missing data never hides a
 * computer, and the server still refuses one that cannot run here.
 */
function servesProject(
  device: HarnessDevice,
  projectId: string,
  threadId: string | null
): boolean {
  const accountWide: unknown = device.account_wide;
  const projectIds: unknown = device.project_ids;
  if (typeof accountWide !== 'boolean' || !Array.isArray(projectIds)) {
    return true;
  }
  const bound: unknown = device.bound_thread_ids;
  const boundHere =
    threadId !== null && Array.isArray(bound) && bound.includes(threadId);
  return accountWide || projectIds.includes(projectId) || boundHere;
}

/**
 * A folder this chat can use: one tied to the chat's project, or an account
 * folder (no project) on a computer that holds an account approval.
 */
function usableFolder(
  folder: HarnessWorkspace,
  device: HarnessDevice | undefined,
  projectId: string
): boolean {
  if (folder.project_id === projectId) return true;
  return folder.project_id === null && device?.account_wide === true;
}

export interface HarnessConnectionController extends HarnessSelection {
  devices: HarnessDevice[];
  workspaces: HarnessWorkspace[];
  pendingRequests: NativeRequestView[];
  connectionState: HarnessConnectionState;
  statusLabel: string;
  disabledReason: string | null;
  canSend: boolean;
  runId: string | null;
  selectProvider(provider: HarnessProvider): void;
  selectDevice(deviceId: string | null): void;
  selectWorkspace(workspaceId: string | null): void;
  /** True when this computer can only run Codex in other chats. */
  isBoundToAnotherChat(deviceId: string): boolean;
  /** Refetch the paired computers, e.g. when the picker opens: each
   * `nous-harness connect` registers a new device id. */
  refreshDevices(): void;
  receive(
    event: { type: string; runId?: string; detail?: string },
    targetThreadId?: string | null
  ): void;
  markConnectionLost(targetThreadId?: string | null): void;
  loadApproval(
    requestId: string,
    targetThreadId?: string | null
  ): Promise<NativeRequestView>;
  decideRequest(requestId: string, decision: NativeDecision): Promise<void>;
  stop(): Promise<void>;
}

/**
 * Thread-owned bridge controls. Only display preferences are persisted in the
 * browser; grant tokens and native process state remain server/device-owned.
 *
 * `projectId` is the chat's project. A string keeps only the computers and
 * folders that can run Codex for it; `null` is a chat with no project, where
 * Codex cannot run; `undefined` means not known yet and filters nothing.
 */
export function useHarnessConnection(
  threadId: string | null,
  projectId?: string | null
): HarnessConnectionController {
  const userId = useAuthStore((state) => state.user?.id ?? null);
  const queryClient = useQueryClient();
  const key = selectionKey(userId, threadId);
  const draftKey = selectionKey(userId, null);
  const previousThreadId = useRef(threadId);
  const [selections, setSelections] = useState<
    Record<string, HarnessSelection>
  >(() => ({ [key]: readSelection(key) }));
  const selection = selections[key] ?? readSelection(key);
  const [runtimeByKey, setRuntimeByKey] = useState<
    Record<string, HarnessRuntimeState>
  >({});
  const runtime = runtimeByKey[key] ?? EMPTY_RUNTIME_STATE;
  const { connectionState, runId, pendingRequests } = runtime;

  useEffect(() => {
    if (
      previousThreadId.current === null &&
      threadId !== null &&
      !hasStoredSelection(key)
    ) {
      const draftSelection = selections[draftKey] ?? readSelection(draftKey);
      setSelections((current) =>
        current[key] ? current : { ...current, [key]: draftSelection }
      );
    }
    previousThreadId.current = threadId;
  }, [draftKey, key, selections, threadId]);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    window.localStorage.setItem(key, JSON.stringify(selection));
  }, [key, selection]);

  const patchRuntime = useCallback(
    (
      patch:
        | Partial<HarnessRuntimeState>
        | ((current: HarnessRuntimeState) => Partial<HarnessRuntimeState>),
      targetThreadId?: string | null
    ) => {
      const targetKey = selectionKey(
        userId,
        targetThreadId === undefined ? threadId : targetThreadId
      );
      setRuntimeByKey((current) => ({
        ...current,
        [targetKey]: {
          ...(current[targetKey] ?? EMPTY_RUNTIME_STATE),
          ...(typeof patch === 'function'
            ? patch(current[targetKey] ?? EMPTY_RUNTIME_STATE)
            : patch),
        },
      }));
    },
    [threadId, userId]
  );

  const devicesQuery = useQuery({
    queryKey: [...DEVICES_QUERY_KEY, userId],
    queryFn: () => harnessService.listDevices(),
    enabled: Boolean(userId && selection.executionProvider === 'codex'),
    staleTime: 30_000,
  });
  const workspacesQuery = useQuery({
    queryKey: ['harness', 'workspaces', userId, selection.deviceId],
    queryFn: () => harnessService.listFolders(selection.deviceId!),
    enabled: Boolean(
      userId && selection.executionProvider === 'codex' && selection.deviceId
    ),
    staleTime: 30_000,
  });

  const stopMutation = useMutation({
    mutationFn: async () => {
      if (!threadId || !runId) throw new Error('No active harness run to stop');
      await agentChatService.cancelActiveRun(threadId, runId);
    },
  });
  const decisionMutation = useMutation({
    mutationFn: async ({
      requestId,
      decision,
    }: {
      requestId: string;
      decision: NativeDecision;
    }) => harnessService.decideRequest(requestId, decision),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ['harness', 'requests'] });
    },
  });

  const refreshDevices = useCallback(() => {
    // cancelRefetch: false joins a fetch already in flight, so the mousedown
    // and focus of one click fetch once.
    void queryClient.invalidateQueries(
      { queryKey: [...DEVICES_QUERY_KEY, userId] },
      { cancelRefetch: false }
    );
  }, [queryClient, userId]);

  const updateSelection = useCallback(
    (next: Partial<HarnessSelection>) =>
      setSelections((current) => ({
        ...current,
        [key]: { ...(current[key] ?? selection), ...next },
      })),
    [key, selection, setSelections]
  );
  const receive = useCallback(
    (
      event: { type: string; runId?: string; detail?: string },
      targetThreadId?: string | null
    ) => {
      const patch: Partial<HarnessRuntimeState> = {};
      if (event.runId) patch.runId = event.runId;
      if (
        event.type === 'stopping' ||
        event.detail?.toLowerCase().includes('stop requested')
      ) {
        patch.connectionState = 'stopping';
      } else if (event.type === 'accepted' || event.type === 'status') {
        patch.connectionState = 'connected';
      } else if (event.type === 'interrupt_ack') {
        // Receipt means the targeted interrupt reached the device. It is not
        // evidence that Codex stopped; keep the composer locked until terminal.
        patch.connectionState = 'stopping';
      } else if (event.type === 'reconciling') {
        patch.connectionState = 'reconciling';
      } else if (isTerminal(event.type)) {
        patch.connectionState = 'idle';
        patch.runId = null;
      }
      patchRuntime(patch, targetThreadId);
    },
    [patchRuntime]
  );
  const markConnectionLost = useCallback(
    (targetThreadId?: string | null) => {
      patchRuntime({ connectionState: 'lost' }, targetThreadId);
    },
    [patchRuntime]
  );
  const loadApproval = useCallback(
    async (requestId: string, targetThreadId?: string | null) => {
      const request = await harnessService.readRequest(requestId);
      if (!request.consumed && !request.expired) {
        patchRuntime(
          (current) => ({
            pendingRequests: [
              ...current.pendingRequests.filter(
                (item) => item.id !== request.id
              ),
              request,
            ],
          }),
          targetThreadId
        );
      }
      return request;
    },
    [patchRuntime]
  );
  const decideRequest = useCallback(
    async (requestId: string, decision: NativeDecision) => {
      // Fetch the challenge immediately before deciding so a changed target
      // cannot inherit an earlier approval click.
      const current = await harnessService.readRequest(requestId);
      if (current.consumed || current.expired) {
        throw new Error('This native request is no longer available.');
      }
      await decisionMutation.mutateAsync({
        requestId,
        decision: { ...decision, targetHash: current.targetHash },
      });
      patchRuntime((current) => ({
        pendingRequests: current.pendingRequests.filter(
          (request) => request.id !== requestId
        ),
      }));
    },
    [decisionMutation, patchRuntime]
  );
  const stop = useCallback(async () => {
    if (!threadId || !runId) return;
    patchRuntime({ connectionState: 'stopping' });
    await stopMutation.mutateAsync();
  }, [patchRuntime, runId, stopMutation, threadId]);

  const pairedDevices = devicesQuery.data;
  const devices = useMemo(
    () =>
      projectId === undefined
        ? (pairedDevices ?? [])
        : projectId === null
          ? []
          : (pairedDevices ?? []).filter((device) =>
              servesProject(device, projectId, threadId)
            ),
    [pairedDevices, projectId, threadId]
  );
  const selectedDevice = devices.find(
    (device) => device.id === selection.deviceId
  );
  const boundFolders = workspacesQuery.data;
  const workspaces = useMemo(
    () =>
      projectId === undefined
        ? (boundFolders ?? [])
        : projectId === null
          ? []
          : (boundFolders ?? []).filter((folder) =>
              usableFolder(folder, selectedDevice, projectId)
            ),
    [boundFolders, projectId, selectedDevice]
  );
  const workspaceExists = workspaces.some(
    (workspace) => workspace.workspace_id === selection.workspaceId
  );
  const disabledReason =
    selection.executionProvider === 'nous'
      ? null
      : !userId
        ? 'Sign in to connect Codex.'
        : projectId === null
          ? NO_PROJECT_MESSAGE
          : !pairedDevices?.length
            ? 'Pair this computer with NOUS before using Codex.'
            : !devices.length
              ? NO_CONNECTED_COMPUTER_MESSAGE
              : !selection.deviceId || !selectedDevice
                ? 'Choose a paired computer.'
                : boundToAnotherChat(selectedDevice, threadId)
                  ? BOUND_TO_ANOTHER_CHAT_MESSAGE
                  : !workspaces.length
                    ? 'Bind a project workspace to this computer.'
                    : !selection.workspaceId || !workspaceExists
                      ? 'Choose a bound project workspace.'
                      : null;
  const blocked =
    connectionState === 'lost' ||
    connectionState === 'reconciling' ||
    connectionState === 'stopping';
  const statusLabel =
    connectionState === 'lost'
      ? 'Connection lost — checking execution state'
      : connectionState === 'reconciling'
        ? 'Reconciling execution state'
        : connectionState === 'stopping'
          ? 'Stopping'
          : connectionState === 'connected'
            ? 'Connected'
            : selection.executionProvider === 'codex'
              ? (disabledReason ?? 'Codex ready')
              : 'NOUS';

  return useMemo(
    () => ({
      ...selection,
      devices,
      workspaces,
      pendingRequests,
      connectionState,
      statusLabel,
      disabledReason,
      canSend: !blocked && !disabledReason && !runId,
      runId,
      selectProvider: (executionProvider: HarnessProvider) =>
        updateSelection({ executionProvider }),
      selectDevice: (deviceId: string | null) =>
        updateSelection({ deviceId, workspaceId: null }),
      selectWorkspace: (workspaceId: string | null) =>
        updateSelection({ workspaceId }),
      isBoundToAnotherChat: (deviceId: string) => {
        const device = pairedDevices?.find((item) => item.id === deviceId);
        return device !== undefined && boundToAnotherChat(device, threadId);
      },
      refreshDevices,
      receive,
      markConnectionLost,
      loadApproval,
      decideRequest,
      stop,
    }),
    [
      blocked,
      connectionState,
      decideRequest,
      devices,
      disabledReason,
      loadApproval,
      markConnectionLost,
      pairedDevices,
      pendingRequests,
      receive,
      refreshDevices,
      runId,
      selection,
      statusLabel,
      stop,
      threadId,
      updateSelection,
      workspaces,
    ]
  );
}
