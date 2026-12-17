'use client';

import { useSyncExternalStore } from 'react';
import {
  useQuery,
  type QueryClient,
  type QueryFunction,
  type QueryKey,
  type UseQueryOptions,
  type UseQueryResult,
} from '@tanstack/react-query';

import {
  captureAccountSession,
  getAccountSessionRevision,
  onAccountSessionReset,
} from '@/lib/account-session';
import {
  getPendingReview,
  getRun,
  getRunManifest,
  listProjects,
  listSteps,
  type PendingReviewResponse,
  type RunResponse,
  type StepResponse,
} from '@/services/researchEngineService';
import type {
  ResearchProject,
  RunStepEvent,
  RunStepState,
} from '@/store/research-engine-store';

export type RunFinalStatus = 'verified' | 'unverified' | 'no_evidence';

type ResearchEngineQueryOptions<TData, TKey extends QueryKey> = UseQueryOptions<
  TData,
  Error,
  TData,
  TKey
> & {
  queryKey: TKey;
  queryFn: QueryFunction<TData, TKey>;
};

export const researchEngineKeys = {
  projects: () => ['research-engine', 'projects'] as const,
  run: (runId: string) => ['research-engine', 'run', runId] as const,
  steps: (runId: string) =>
    [...researchEngineKeys.run(runId), 'steps'] as const,
  pendingReview: (runId: string) =>
    [...researchEngineKeys.run(runId), 'pending-review'] as const,
  finalStatus: (runId: string) =>
    [...researchEngineKeys.run(runId), 'final-status'] as const,
};

const ACCOUNT_CHANGED =
  'The account changed while research-engine data loaded.';

// A response that lands after an account reset belongs to the old account:
// reject instead of resolving it into the new account's cache.
async function forCurrentAccount<T>(request: () => Promise<T>): Promise<T> {
  const isCurrentAccount = captureAccountSession();
  const value = await request();
  if (!isCurrentAccount()) throw new Error(ACCOUNT_CHANGED);
  return value;
}

function labelStepType(stepType: string): string {
  if (!stepType) return 'Unknown step';
  return stepType.charAt(0).toUpperCase() + stepType.slice(1);
}

function record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function hasCompleteReviewProjection(value: unknown): boolean {
  const projection = record(record(value)?.review_projection);
  return (
    projection?.projected === true &&
    projection.truncated === true &&
    projection.identity_complete === true
  );
}

export function resolveProjectedReview(
  review: PendingReviewResponse,
  steps: RunStepState[]
): PendingReviewResponse {
  const descriptor = review.descriptor;
  if (
    !review.pending ||
    !descriptor ||
    !hasCompleteReviewProjection(review.stage_output)
  ) {
    return review;
  }

  const matchedStep = steps.find(
    (step) =>
      step.run_id === descriptor.run_id &&
      step.step_index === descriptor.step_index &&
      step.step_type === descriptor.stage_type &&
      step.outputs_hash === descriptor.output_hash &&
      record(step.output) !== null
  );
  const persistedOutput = record(matchedStep?.output);
  if (!persistedOutput) return review;

  return {
    ...review,
    // The immutable descriptor remains the authority for submission identity;
    // only its bounded display projection is replaced from the matching owned
    // persisted step.
    stage_output: persistedOutput,
  };
}

function persistedStep(step: StepResponse): RunStepState {
  const status: RunStepState['status'] = step.completed_at
    ? 'complete'
    : step.started_at
      ? 'running'
      : 'pending';
  return {
    id: step.id,
    run_id: step.run_id,
    step_index: step.step_index,
    step_type: step.step_type,
    step_name: labelStepType(step.step_type),
    status,
    mode: step.mode,
    temperature: step.temperature,
    token_count: step.token_count,
    quality_marks: step.quality_marks ?? [],
    output: step.output ?? undefined,
    prompt: step.full_prompt ?? undefined,
    inputs_hash: step.inputs_hash ?? undefined,
    outputs_hash: step.outputs_hash ?? undefined,
    started_at: step.started_at,
    completed_at: step.completed_at,
  };
}

function sameStep(
  step: RunStepState,
  event: RunStepEvent,
  runId: string
): boolean {
  if (event.id) {
    if (step.id) return step.id === event.id;
    // A transient stream step has no persisted identity yet. Reconcile it once
    // by its durable run/index boundary, then retain the supplied id.
  }
  return step.run_id === runId && step.step_index === event.step_index;
}

function statusAfterEvent(
  current: RunStepState['status'],
  eventName: string
): RunStepState['status'] {
  if (eventName === 'step_complete') return 'complete';
  if (eventName === 'step_start') {
    return current === 'complete' || current === 'error' ? current : 'running';
  }
  if (eventName === 'step_error') {
    return current === 'complete' ? current : 'error';
  }
  return current;
}

/**
 * Merge persisted steps into the cached step view. Stream-only steps without
 * a persisted row stay, and a terminal status or output already seen on the
 * stream is never replaced by an older non-terminal persisted row.
 */
export function hydrateRunSteps(
  current: RunStepState[],
  steps: StepResponse[]
): RunStepState[] {
  const existingById = new Map(
    current.flatMap((item) => (item.id ? [[item.id, item]] : []))
  );
  const existingByIndex = new Map(
    current.map((item) => [`${item.run_id}:${item.step_index}`, item])
  );
  const hydrated = steps.map((item) => {
    const value = persistedStep(item);
    const existing =
      existingById.get(item.id) ??
      existingByIndex.get(`${item.run_id}:${item.step_index}`);
    if (!existing) return value;
    return {
      ...existing,
      ...value,
      id: item.id,
      output: value.output ?? existing.output,
      status:
        value.status === 'complete' || value.status === 'error'
          ? value.status
          : existing.status,
    };
  });

  const persistedKeys = new Set(
    hydrated.map((item) => `${item.run_id}:${item.step_index}`)
  );
  const unreconciled = current.filter(
    (item) => !persistedKeys.has(`${item.run_id}:${item.step_index}`)
  );

  return [...hydrated, ...unreconciled].sort(
    (a, b) => a.step_index - b.step_index
  );
}

/**
 * Apply a run lifecycle event. `completed` and `failed` never go back, and a
 * `run_complete` event carries the run's `final_status`.
 */
export function applyRunEvent(
  run: RunResponse | undefined,
  finalStatus: RunFinalStatus | null,
  event: RunStepEvent
): { run: RunResponse | undefined; finalStatus: RunFinalStatus | null } {
  if (!run) return { run, finalStatus };
  const terminal = run.status === 'completed' || run.status === 'failed';
  if (event.event === 'run_started' && !terminal) {
    return { run: { ...run, status: 'running' }, finalStatus };
  }
  if (event.event === 'run_paused' && !terminal) {
    return {
      run: {
        ...run,
        status: 'paused',
        pause_reason: event.pause_reason ?? run.pause_reason,
        review_kind: event.review_kind ?? run.review_kind,
        step_index: event.step_index ?? run.step_index,
        output_hash: event.output_hash ?? run.output_hash,
      },
      finalStatus,
    };
  }
  if (event.event === 'run_complete' && run.status !== 'failed') {
    return {
      run: { ...run, status: 'completed' },
      finalStatus: event.final_status ?? finalStatus,
    };
  }
  if (event.event === 'run_failed' && run.status !== 'completed') {
    return { run: { ...run, status: 'failed' }, finalStatus };
  }
  return { run, finalStatus };
}

/**
 * Apply a step event to the cached step view. Events reconcile by persisted
 * `id`, then by run/index; any other event returns the steps unchanged.
 */
export function applyStepEvent(
  steps: RunStepState[],
  event: RunStepEvent,
  runId: string
): RunStepState[] {
  if (
    event.step_index === undefined ||
    !['step_start', 'step_complete', 'step_error'].includes(event.event)
  ) {
    return steps;
  }

  const index = steps.findIndex((item) => sameStep(item, event, runId));
  const current: RunStepState =
    index >= 0
      ? steps[index]
      : {
          id: event.id,
          run_id: runId,
          step_index: event.step_index,
          step_type: event.step_type ?? 'unknown',
          step_name:
            event.step_name ?? labelStepType(event.step_type ?? 'unknown'),
          status: 'pending',
          token_count: 0,
          quality_marks: [],
        };

  const merged: RunStepState = {
    ...current,
    id: current.id ?? event.id,
    step_type: event.step_type ?? current.step_type,
    step_name:
      event.step_name ??
      (event.step_type ? labelStepType(event.step_type) : current.step_name),
    status: statusAfterEvent(current.status, event.event),
    mode: event.mode ?? current.mode,
    token_count: event.token_count ?? current.token_count,
    quality_marks: event.quality_marks ?? current.quality_marks,
    output: event.output ?? current.output,
    sources: event.sources ?? current.sources,
    prompt: event.full_prompt ?? event.prompt ?? current.prompt,
    inputs_hash: event.inputs_hash ?? current.inputs_hash,
    outputs_hash: event.outputs_hash ?? current.outputs_hash,
    error_message: event.error_message ?? event.error ?? current.error_message,
  };
  const next = [...steps];
  if (index >= 0) next[index] = merged;
  else next.push(merged);
  return next.sort((a, b) => a.step_index - b.step_index);
}

/**
 * Read a run and its persisted steps for one refresh. Both reads reject
 * after an account reset.
 */
export async function fetchRunSnapshot(
  runId: string
): Promise<{ run: RunResponse; steps: StepResponse[] }> {
  const [run, steps] = await Promise.all([
    forCurrentAccount(() => getRun(runId)),
    forCurrentAccount(() => listSteps(runId)),
  ]);
  return { run, steps };
}

export function fetchPendingReview(
  runId: string
): Promise<PendingReviewResponse> {
  return forCurrentAccount(() => getPendingReview(runId));
}

/**
 * Write a run and its persisted steps together, so a refresh whose run or
 * steps read failed leaves the last durable state in place. The steps merge
 * into the cached view with `hydrateRunSteps`.
 */
export function publishRunSnapshot(
  queryClient: QueryClient,
  runId: string,
  run: RunResponse,
  steps: StepResponse[]
): void {
  queryClient.setQueryData(researchEngineKeys.run(runId), run);
  queryClient.setQueryData<RunStepState[]>(
    researchEngineKeys.steps(runId),
    (current) => hydrateRunSteps(current ?? [], steps)
  );
}

// A review owned by another run never replaces this run's review.
function ownedReview(
  current: PendingReviewResponse | null,
  review: PendingReviewResponse,
  runId: string
): PendingReviewResponse | null {
  const descriptorRunId = review.descriptor?.run_id;
  return descriptorRunId && descriptorRunId !== runId ? current : review;
}

export function publishPendingReview(
  queryClient: QueryClient,
  runId: string,
  review: PendingReviewResponse
): void {
  queryClient.setQueryData<PendingReviewResponse | null>(
    researchEngineKeys.pendingReview(runId),
    (current) => ownedReview(current ?? null, review, runId)
  );
}

/**
 * Errors show at once; the app default `retry: 3` would delay them. Every
 * mount reads the list again, so a project created or changed elsewhere shows.
 */
export function researchEngineProjectsQuery(): ResearchEngineQueryOptions<
  ResearchProject[],
  ReturnType<typeof researchEngineKeys.projects>
> {
  return {
    queryKey: researchEngineKeys.projects(),
    queryFn: () => forCurrentAccount(async () => (await listProjects()) ?? []),
    retry: false,
    refetchOnMount: 'always',
  };
}

export function useResearchEngineProjects(): UseQueryResult<
  ResearchProject[],
  Error
> {
  // Clearing the query cache on an account reset does not re-render mounted
  // observers. Re-rendering here drops the previous account's list at once and
  // reads the list again under the new session.
  useSyncExternalStore(
    onAccountSessionReset,
    getAccountSessionRevision,
    () => 0
  );
  return useQuery(researchEngineProjectsQuery());
}

// Run queries are loaded by RunView's refresh, never by a stale cache. The
// refresh writes run, steps and review itself and reads only the final status
// with `fetchQuery`; `staleTime: 0` makes that read reach the server.
export function researchEngineRunQuery(
  runId: string
): ResearchEngineQueryOptions<
  RunResponse,
  ReturnType<typeof researchEngineKeys.run>
> {
  return {
    queryKey: researchEngineKeys.run(runId),
    queryFn: () => forCurrentAccount(() => getRun(runId)),
    retry: false,
    staleTime: 0,
  };
}

/** The cached value is the merged step view, including stream-only steps. */
export function researchEngineStepsQuery(
  queryClient: QueryClient,
  runId: string
): ResearchEngineQueryOptions<
  RunStepState[],
  ReturnType<typeof researchEngineKeys.steps>
> {
  const queryKey = researchEngineKeys.steps(runId);
  return {
    queryKey,
    queryFn: async () => {
      const steps = await forCurrentAccount(() => listSteps(runId));
      return hydrateRunSteps(
        queryClient.getQueryData<RunStepState[]>(queryKey) ?? [],
        steps
      );
    },
    retry: false,
    staleTime: 0,
  };
}

export function researchEnginePendingReviewQuery(
  queryClient: QueryClient,
  runId: string
): ResearchEngineQueryOptions<
  PendingReviewResponse | null,
  ReturnType<typeof researchEngineKeys.pendingReview>
> {
  const queryKey = researchEngineKeys.pendingReview(runId);
  return {
    queryKey,
    queryFn: async (): Promise<PendingReviewResponse | null> => {
      const review = await fetchPendingReview(runId);
      return ownedReview(
        queryClient.getQueryData<PendingReviewResponse | null>(queryKey) ??
          null,
        review,
        runId
      );
    },
    retry: false,
    staleTime: 0,
  };
}

/**
 * The manifest's `final_status`. Older manifests without it keep the value
 * a `run_complete` event already set.
 */
export function researchEngineFinalStatusQuery(
  queryClient: QueryClient,
  runId: string
): ResearchEngineQueryOptions<
  RunFinalStatus | null,
  ReturnType<typeof researchEngineKeys.finalStatus>
> {
  const queryKey = researchEngineKeys.finalStatus(runId);
  return {
    queryKey,
    queryFn: async (): Promise<RunFinalStatus | null> => {
      const manifest = await forCurrentAccount(() => getRunManifest(runId));
      const value = record(manifest)?.final_status;
      if (
        value === 'verified' ||
        value === 'unverified' ||
        value === 'no_evidence'
      ) {
        return value;
      }
      return queryClient.getQueryData<RunFinalStatus | null>(queryKey) ?? null;
    },
    retry: false,
    staleTime: 0,
  };
}
