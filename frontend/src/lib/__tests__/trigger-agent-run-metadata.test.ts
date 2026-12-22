// @vitest-environment node
import { beforeEach, expect, it, vi } from 'vitest';
import type { AgentExecutePayload } from '../../../../src/trigger/_lib/schemas';

type TaskRun = (
  input: AgentExecutePayload,
  params: { ctx: { run: { id: string } } }
) => Promise<unknown>;

// The mocked `task` records each definition by id, so the test reaches the
// task's `run` function without casting the SDK's task type.
const { postMock, getMock, metadataSetMock, taskRuns } = vi.hoisted(() => ({
  postMock: vi.fn(),
  getMock: vi.fn(),
  metadataSetMock: vi.fn(),
  taskRuns: new Map<string, TaskRun>(),
}));

vi.mock('@trigger.dev/sdk', () => ({
  task: (definition: { id: string; run: TaskRun }) => {
    taskRuns.set(definition.id, definition.run);
    return definition;
  },
  logger: { info: vi.fn(), error: vi.fn() },
  metadata: { set: metadataSetMock, del: vi.fn() },
  wait: { for: vi.fn(), createToken: vi.fn(), forToken: vi.fn() },
}));

vi.mock('../../../../src/trigger/_lib/backend-client', () => ({
  backendClient: { post: postMock, get: getMock },
  backendTokenHeaders: (token: string) => ({
    Authorization: `Bearer ${token}`,
  }),
  BackendApiError: class BackendApiError extends Error {
    constructor(public readonly status: number) {
      super(`Backend API ${status}`);
    }
  },
}));

beforeEach(() => {
  postMock.mockReset();
  getMock.mockReset();
  metadataSetMock.mockReset();
});

it('records the verified user before backend job creation can fail', async () => {
  const userId = 'user-1';
  const backendToken = `x.${Buffer.from(JSON.stringify({ sub: userId })).toString('base64url')}.x`;
  const payload: AgentExecutePayload = {
    userId,
    backendToken,
    messages: [{ role: 'user', content: 'hello' }],
    pageContext: { type: 'chat' },
  };
  postMock.mockRejectedValue(new Error('backend unavailable'));

  await import('../../../../src/trigger/agent/execute-agent');
  const run = taskRuns.get('execute-agent');
  if (!run) throw new Error('execute-agent task was not registered');

  await expect(run(payload, { ctx: { run: { id: 'run_1' } } })).rejects.toThrow(
    'backend unavailable'
  );
  expect(metadataSetMock).toHaveBeenCalledWith('userId', userId);
});

it('reports a 401 after the run has waited as an expired agent ticket', async () => {
  const userId = 'user-1';
  const backendToken = `x.${Buffer.from(JSON.stringify({ sub: userId })).toString('base64url')}.x`;
  const { BackendApiError } =
    await import('../../../../src/trigger/_lib/backend-client');
  postMock.mockResolvedValue({ job_id: 'job-1' });
  getMock
    .mockResolvedValueOnce({ status: 'running' })
    .mockRejectedValueOnce(
      new BackendApiError(401, 'expired', '/api/v1/agent/jobs/job-1')
    );

  await import('../../../../src/trigger/agent/execute-agent');
  const run = taskRuns.get('execute-agent');
  if (!run) throw new Error('execute-agent task was not registered');

  await expect(
    run(
      {
        userId,
        backendToken,
        messages: [{ role: 'user', content: 'hi' }],
        pageContext: { type: 'chat' },
      },
      { ctx: { run: { id: 'run_1' } } }
    )
  ).resolves.toEqual({
    status: 'failed',
    result: { error: 'agent ticket expired' },
  });
});
