// @vitest-environment node
import { NextRequest } from 'next/server';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const getSession = vi.fn();
const getUser = vi.fn();
vi.mock('@/lib/supabase/server', () => ({
  createClient: async () => ({ auth: { getUser, getSession } }),
}));

const fetchMock = vi.fn();
const userId = '11111111-1111-4111-8111-111111111111';
const messageId = '22222222-2222-4222-8222-222222222222';
const userAccessToken = 'user-access-token-must-stay-off-trigger';

beforeEach(() => {
  getUser.mockResolvedValue({
    data: { user: { id: userId, email: 'user@example.org' } },
    error: null,
  });
  getSession.mockResolvedValue({
    data: { session: { access_token: userAccessToken, user: { id: userId } } },
  });
  // First call: backend admission. Second call: Trigger.dev run creation.
  fetchMock
    .mockReset()
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(
      new Response(JSON.stringify({ id: 'run_123' }), { status: 200 })
    );
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('TRIGGER_SECRET_KEY', 'trigger-secret');
  vi.stubEnv('BACKEND_URL', 'https://backend.example');
  vi.stubEnv(
    'TRIGGER_AGENT_SIGNING_KEY',
    'agent-task-signing-secret-at-least-32-chars'
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

function request(): NextRequest {
  return new NextRequest('http://localhost/api/trigger/agent/execute', {
    method: 'POST',
    body: JSON.stringify({
      messages: [
        { role: 'user', content: 'hello', client_message_id: messageId },
      ],
    }),
  });
}

it('sends Trigger only a short-lived agent ticket bound to the user and run', async () => {
  vi.resetModules();
  const { POST } = await import('../../../app/api/trigger/agent/execute/route');
  const response = await POST(request());
  expect(response.status).toBe(200);
  expect(fetchMock).toHaveBeenCalledTimes(2);
  const [triggerUrl, triggerInit] = fetchMock.mock.calls[1];
  expect(triggerUrl).toContain('/tasks/execute-agent/trigger');
  // Neither the user's access token nor any other user credential may reach
  // the third-party run history (payload, headers).
  expect(JSON.stringify(triggerInit)).not.toContain(userAccessToken);
  const body = JSON.parse(triggerInit.body);
  expect(body.payload.userId).toBe(userId);
  expect(body.payload).not.toHaveProperty('accessToken');
  const claims = JSON.parse(
    Buffer.from(body.payload.backendToken.split('.')[1], 'base64url').toString()
  );
  expect(claims).toMatchObject({
    sub: userId,
    iss: 'nous-trigger',
    aud: 'nous-backend',
    scope: 'trigger:agent',
    run: messageId,
  });
  expect(claims).not.toHaveProperty('email');
  expect(claims.exp - claims.iat).toBe(90 * 60);
});

it('does not log or return the Trigger error body that saw the ticket', async () => {
  fetchMock
    .mockReset()
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(new Response('echo: secret-ticket', { status: 400 }));
  const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.resetModules();
  const { POST } = await import('../../../app/api/trigger/agent/execute/route');
  const response = await POST(request());
  expect(response.status).toBe(502);
  expect(await response.text()).not.toContain('secret-ticket');
  expect(JSON.stringify(errorSpy.mock.calls)).not.toContain('secret-ticket');
  errorSpy.mockRestore();
});

it('fails closed when the agent signing key is absent', async () => {
  vi.stubEnv('TRIGGER_AGENT_SIGNING_KEY', '');
  vi.resetModules();
  const { POST } = await import('../../../app/api/trigger/agent/execute/route');
  const response = await POST(request());
  expect(response.status).toBe(503);
  expect(fetchMock).not.toHaveBeenCalled();
});

it('fails closed when the agent signing key is shorter than 32 bytes', async () => {
  vi.stubEnv('TRIGGER_AGENT_SIGNING_KEY', 'short-key');
  vi.resetModules();
  const { POST } = await import('../../../app/api/trigger/agent/execute/route');
  const response = await POST(request());
  expect(response.status).toBe(503);
  expect(fetchMock).not.toHaveBeenCalled();
});
