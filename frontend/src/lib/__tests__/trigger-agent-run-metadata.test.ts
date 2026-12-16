// @vitest-environment node
import { beforeEach, expect, it, vi } from 'vitest';
import type { AgentExecutePayload } from '../../../../src/trigger/_lib/schemas';

type TaskRun = (
  input: AgentExecutePayload,
  params: { ctx: { run: { id: string } } }
) => Promise<unknown>;

// The mocked `task` records each definition by id, so the test reaches the
// task's `run` function without casting the SDK's task type.
const { postMock, metadataSetMock, taskRuns } = vi.hoisted(() => ({
  postMock: vi.fn(),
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
  backendClient: { post: postMock, get: vi.fn() },
  backendTokenHeaders: (token: string) => ({
    Authorization: `Bearer ${token}`,
  }),
  BackendApiError: class BackendApiError extends Error {},
}));

beforeEach(() => {
  postMock.mockReset();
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
