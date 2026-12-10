import { QueryClient } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  PendingReviewResponse,
  RunResponse,
  StepResponse,
} from '@/services/researchEngineService';
import {
  getPendingReview,
  getRun,
  listProjects,
  listSteps,
} from '@/services/researchEngineService';
import { resetAccountSession } from '@/lib/account-session';
import type { RunStepEvent, RunStepState } from '@/store/research-engine-store';
import {
  applyRunEvent,
  applyStepEvent,
  hydrateRunSteps,
  publishPendingReview,
  publishRunSnapshot,
  researchEngineKeys,
  researchEnginePendingReviewQuery,
  researchEngineProjectsQuery,
  researchEngineRunQuery,
  researchEngineStepsQuery,
  resolveProjectedReview,
} from '../useResearchEngine';

vi.mock('@/services/researchEngineService', () => ({
  getPendingReview: vi.fn(),
  getRun: vi.fn(),
  getRunManifest: vi.fn(),
  listProjects: vi.fn(),
  listSteps: vi.fn(),
}));

const RUN_ID = '11111111-1111-4111-8111-111111111111';
const OTHER_RUN_ID = '22222222-2222-4222-8222-222222222222';

function run(id = RUN_ID, overrides: Partial<RunResponse> = {}): RunResponse {
  return {
    id,
    blueprint_id: '33333333-3333-4333-8333-333333333333',
    blueprint_version: 1,
    status: 'running',
    total_tokens: 0,
    created_at: '2026-09-27T10:00:00Z',
    updated_at: '2026-09-27T10:00:01Z',
    ...overrides,
  };
}

function step(
  id: string,
  stepIndex: number,
  overrides: Partial<StepResponse> = {}
): StepResponse {
  return {
    id,
    run_id: RUN_ID,
    step_index: stepIndex,
    step_type: stepIndex === 0 ? 'search' : 'screen',
    mode: 'deterministic',
    temperature: 0,
    token_count: stepIndex + 1,
    started_at: '2026-09-27T10:00:01Z',
    completed_at: '2026-09-27T10:00:02Z',
    output: { version: 'persisted' },
    quality_marks: [],
    ...overrides,
  };
}

function applyRunEvents(
  current: RunResponse,
  events: RunStepEvent[]
): RunResponse | undefined {
  return events.reduce<RunResponse | undefined>(
    (value, event) => applyRunEvent(value, null, event).run,
    current
  );
}

describe('research engine run cache helpers', () => {
  it('keeps the query keys under the research-engine prefix', () => {
    expect(researchEngineKeys.projects()).toEqual([
      'research-engine',
      'projects',
    ]);
    expect(researchEngineKeys.run(RUN_ID)).toEqual([
      'research-engine',
      'run',
      RUN_ID,
    ]);
    expect(researchEngineKeys.steps(RUN_ID)).toEqual([
      'research-engine',
      'run',
      RUN_ID,
      'steps',
    ]);
    expect(researchEngineKeys.pendingReview(RUN_ID)).toEqual([
      'research-engine',
      'run',
      RUN_ID,
      'pending-review',
    ]);
    expect(researchEngineKeys.finalStatus(RUN_ID)).toEqual([
      'research-engine',
      'run',
      RUN_ID,
      'final-status',
    ]);
  });

  it('hydrates persisted steps in index order and keeps their database identities', () => {
    const runSteps = hydrateRunSteps(
      [],
      [
        step('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 1),
        step('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 0),
      ]
    );

    expect(runSteps.map(({ id, step_index }) => [id, step_index])).toEqual([
      ['aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 0],
      ['bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 1],
    ]);
    expect(runSteps.every(({ status }) => status === 'complete')).toBe(true);
  });

  it('keeps stream-only steps and terminal stream status when persisted steps refresh', () => {
    const streamed = applyStepEvent(
      applyStepEvent(
        [],
        {
          event: 'step_complete',
          run_id: RUN_ID,
          step_index: 0,
          step_type: 'search',
          output: { version: 'streamed' },
        },
        RUN_ID
      ),
      { event: 'step_start', run_id: RUN_ID, step_index: 1 },
      RUN_ID
    );

    const runSteps = hydrateRunSteps(streamed, [
      step('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 0, {
        completed_at: null,
        output: null,
      }),
    ]);

    expect(runSteps).toEqual([
      expect.objectContaining({
        id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
        step_index: 0,
        status: 'complete',
        output: { version: 'streamed' },
      }),
      expect.objectContaining({ step_index: 1, status: 'running' }),
    ]);
  });

  it('reconciles duplicate and out-of-order events by persisted id, then run/index fallback', () => {
    let runSteps = hydrateRunSteps(
      [],
      [step('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 0)]
    );

    const events: RunStepEvent[] = [
      {
        event: 'step_start',
        run_id: RUN_ID,
        step_index: 0,
        step_type: 'search',
        timestamp: '2026-09-27T10:00:03Z',
      },
      {
        event: 'step_complete',
        run_id: RUN_ID,
        step_index: 0,
        step_type: 'search',
        output: { version: 'streamed' },
        token_count: 8,
        timestamp: '2026-09-27T10:00:04Z',
      },
      {
        event: 'step_complete',
        run_id: RUN_ID,
        step_index: 0,
        step_type: 'search',
        output: { version: 'streamed' },
        token_count: 8,
        timestamp: '2026-09-27T10:00:04Z',
      },
      {
        event: 'step_start',
        run_id: RUN_ID,
        step_index: 0,
        timestamp: '2026-09-27T10:00:02Z',
      },
    ];
    for (const event of events) {
      runSteps = applyStepEvent(runSteps, event, RUN_ID);
    }

    expect(runSteps).toEqual([
      expect.objectContaining({
        id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
        run_id: RUN_ID,
        step_index: 0,
        status: 'complete',
        output: { version: 'streamed' },
        token_count: 8,
      }),
    ]);
  });

  it('uses a supplied persisted id before the run/index fallback', () => {
    const runSteps = applyStepEvent(
      hydrateRunSteps(
        [],
        [
          step('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 0),
          step('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 1),
        ]
      ),
      {
        event: 'step_complete',
        id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
        run_id: RUN_ID,
        step_index: 0,
        output: { matched: 'persisted-id' },
      },
      RUN_ID
    );

    expect(runSteps).toHaveLength(2);
    expect(runSteps[0].output).toEqual({ version: 'persisted' });
    expect(runSteps[1].output).toEqual({ matched: 'persisted-id' });
  });

  it('clears run-owned state on a run switch and ignores late hydration for the old run', () => {
    const queryClient = new QueryClient();
    const review: PendingReviewResponse = {
      pending: true,
      descriptor: {
        run_id: RUN_ID,
        step_index: 1,
        stage_type: 'screen',
        review_kind: 'screening',
        contract_version: 1,
        output_hash: 'a'.repeat(64),
        status: 'pending',
      },
      stage_output: { screening: [] },
    };

    queryClient.setQueryData(researchEngineKeys.run(RUN_ID), run());
    queryClient.setQueryData(
      researchEngineKeys.steps(RUN_ID),
      hydrateRunSteps([], [step('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 0)])
    );
    queryClient.setQueryData(researchEngineKeys.pendingReview(RUN_ID), review);
    // RunView removes the old run's queries when it switches runs.
    queryClient.removeQueries({ queryKey: researchEngineKeys.run(RUN_ID) });

    expect(
      queryClient.getQueryData(researchEngineKeys.run(OTHER_RUN_ID))
    ).toBeUndefined();
    expect(
      queryClient.getQueryData(researchEngineKeys.steps(OTHER_RUN_ID))
    ).toBeUndefined();
    expect(
      queryClient.getQueryData(researchEngineKeys.pendingReview(OTHER_RUN_ID))
    ).toBeUndefined();
    expect(
      queryClient.getQueryData(researchEngineKeys.pendingReview(RUN_ID))
    ).toBeUndefined();

    // A late hydration for the old run lands only under the old run's keys.
    queryClient.setQueryData(researchEngineKeys.run(RUN_ID), run(RUN_ID));
    queryClient.setQueryData(
      researchEngineKeys.run(OTHER_RUN_ID),
      run(OTHER_RUN_ID)
    );
    queryClient.setQueryData(
      researchEngineKeys.steps(OTHER_RUN_ID),
      hydrateRunSteps(
        [],
        [
          step('cccccccc-cccc-4ccc-8ccc-cccccccccccc', 0, {
            run_id: OTHER_RUN_ID,
          }),
        ]
      )
    );
    expect(
      queryClient.getQueryData<RunResponse>(
        researchEngineKeys.run(OTHER_RUN_ID)
      )?.id
    ).toBe(OTHER_RUN_ID);
    expect(
      queryClient
        .getQueryData<RunStepState[]>(researchEngineKeys.steps(OTHER_RUN_ID))
        ?.map(({ run_id }) => run_id)
    ).toEqual([OTHER_RUN_ID]);
  });

  it('keeps pending review state server-owned', () => {
    const review: PendingReviewResponse = {
      pending: true,
      descriptor: {
        run_id: RUN_ID,
        step_index: 2,
        stage_type: 'extract',
        review_kind: 'extraction',
        contract_version: 1,
        output_hash: 'b'.repeat(64),
        status: 'pending',
      },
      stage_output: { extractions: [] },
    };

    expect(resolveProjectedReview(review, [])).toBe(review);
  });

  it('keeps terminal lifecycle states monotonic while allowing a real paused resume', () => {
    expect(
      applyRunEvents(run(RUN_ID, { status: 'completed' }), [
        { event: 'run_started', run_id: RUN_ID },
        { event: 'run_paused', run_id: RUN_ID, pause_reason: 'user_paused' },
        { event: 'run_complete', run_id: RUN_ID },
        { event: 'run_failed', run_id: RUN_ID },
      ])?.status
    ).toBe('completed');

    expect(
      applyRunEvents(run(RUN_ID, { status: 'failed' }), [
        { event: 'run_started', run_id: RUN_ID },
        {
          event: 'run_paused',
          run_id: RUN_ID,
          pause_reason: 'review_required',
        },
        { event: 'run_failed', run_id: RUN_ID },
        { event: 'run_complete', run_id: RUN_ID },
      ])?.status
    ).toBe('failed');

    expect(
      applyRunEvents(
        run(RUN_ID, { status: 'paused', pause_reason: 'user_paused' }),
        [{ event: 'run_started', run_id: RUN_ID }]
      )?.status
    ).toBe('running');
  });

  it('takes the final status from a run_complete event unless the run failed', () => {
    expect(
      applyRunEvent(run(), null, {
        event: 'run_complete',
        run_id: RUN_ID,
        final_status: 'verified',
      })
    ).toEqual({
      run: expect.objectContaining({ status: 'completed' }),
      finalStatus: 'verified',
    });
    expect(
      applyRunEvent(run(RUN_ID, { status: 'failed' }), null, {
        event: 'run_complete',
        run_id: RUN_ID,
        final_status: 'verified',
      }).finalStatus
    ).toBeNull();
  });
});

describe('research engine query functions', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('merges fetched steps into the cached step view', async () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(
      researchEngineKeys.steps(RUN_ID),
      applyStepEvent(
        [],
        { event: 'step_start', run_id: RUN_ID, step_index: 1 },
        RUN_ID
      )
    );
    vi.mocked(listSteps).mockResolvedValue([
      step('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 0),
    ]);

    const steps = await queryClient.fetchQuery(
      researchEngineStepsQuery(queryClient, RUN_ID)
    );

    expect(steps.map(({ step_index }) => step_index)).toEqual([0, 1]);
  });

  it('publishes run and steps together and keeps another run out of the review', () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(
      researchEngineKeys.steps(RUN_ID),
      applyStepEvent(
        [],
        { event: 'step_start', run_id: RUN_ID, step_index: 1 },
        RUN_ID
      )
    );

    publishRunSnapshot(queryClient, RUN_ID, run(), [
      step('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 0),
    ]);
    expect(
      queryClient.getQueryData<RunResponse>(researchEngineKeys.run(RUN_ID))?.id
    ).toBe(RUN_ID);
    expect(
      queryClient
        .getQueryData<RunStepState[]>(researchEngineKeys.steps(RUN_ID))
        ?.map(({ step_index }) => step_index)
    ).toEqual([0, 1]);

    const review: PendingReviewResponse = { pending: false };
    publishPendingReview(queryClient, RUN_ID, review);
    publishPendingReview(queryClient, RUN_ID, {
      pending: true,
      descriptor: {
        run_id: OTHER_RUN_ID,
        step_index: 1,
        stage_type: 'screen',
        review_kind: 'screening',
        contract_version: 1,
        output_hash: 'a'.repeat(64),
        status: 'pending',
      },
    });
    expect(
      queryClient.getQueryData(researchEngineKeys.pendingReview(RUN_ID))
    ).toBe(review);
  });

  it('rejects responses that land after an account reset', async () => {
    const queryClient = new QueryClient();
    let resolveRun!: (value: RunResponse) => void;
    let resolveProjects!: (value: never[]) => void;
    let resolveSteps!: (value: StepResponse[]) => void;
    let resolveReview!: (value: PendingReviewResponse) => void;
    vi.mocked(getRun).mockReturnValue(
      new Promise((resolve) => {
        resolveRun = resolve;
      })
    );
    vi.mocked(listProjects).mockReturnValue(
      new Promise((resolve) => {
        resolveProjects = resolve;
      })
    );
    vi.mocked(listSteps).mockReturnValue(
      new Promise((resolve) => {
        resolveSteps = resolve;
      })
    );
    vi.mocked(getPendingReview).mockReturnValue(
      new Promise((resolve) => {
        resolveReview = resolve;
      })
    );

    const requests = [
      queryClient.fetchQuery(researchEngineRunQuery(RUN_ID)),
      queryClient.fetchQuery(researchEngineProjectsQuery()),
      queryClient.fetchQuery(researchEngineStepsQuery(queryClient, RUN_ID)),
      queryClient.fetchQuery(
        researchEnginePendingReviewQuery(queryClient, RUN_ID)
      ),
    ];
    resetAccountSession();
    resolveRun(run());
    resolveProjects([{ id: 'A-only-project' } as never]);
    resolveSteps([step('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 0)]);
    resolveReview({ pending: false });

    for (const request of requests) {
      await expect(request).rejects.toThrow(/account changed/i);
    }
    expect(
      queryClient.getQueryData(researchEngineKeys.run(RUN_ID))
    ).toBeUndefined();
    expect(
      queryClient.getQueryData(researchEngineKeys.projects())
    ).toBeUndefined();
    expect(
      queryClient.getQueryData(researchEngineKeys.steps(RUN_ID))
    ).toBeUndefined();
    expect(
      queryClient.getQueryData(researchEngineKeys.pendingReview(RUN_ID))
    ).toBeUndefined();
  });
});
