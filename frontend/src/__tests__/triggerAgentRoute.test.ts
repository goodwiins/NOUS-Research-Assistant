import { beforeEach, describe, expect, it, vi } from 'vitest';

const auth = vi.hoisted(() => ({
  getUser: vi.fn(),
  getSession: vi.fn(),
}));
vi.mock('@/lib/supabase/server', () => ({ createClient: async () => ({ auth }) }));
vi.mock('next/server', () => ({
  NextResponse: { json: (body: unknown, init?: ResponseInit) => Response.json(body, init) },
}));

const fetchMock = vi.fn();
const userId = '11111111-1111-4111-8111-111111111111';
const messageId = '22222222-2222-4222-8222-222222222222';
const validBody = {
  messages: [{ role: 'user', content: 'Explain this', client_message_id: messageId }],
  page_context: { type: 'chat' },
};

async function post(body: unknown): Promise<Response> {
  const { POST } = await import('../../app/api/trigger/agent/execute/route');
  return POST(new Request('http://localhost/api/trigger/agent/execute', {
    method: 'POST',
    body: JSON.stringify(body),
  }) as never);
}

beforeEach(() => {
  vi.resetModules();
  vi.stubEnv('TRIGGER_SECRET_KEY', 'test-secret');
  vi.stubEnv('TRIGGER_AGENT_SIGNING_KEY', 'agent-task-signing-secret-at-least-32-chars');
  vi.stubEnv('BACKEND_URL', 'https://backend.example');
  vi.stubGlobal('fetch', fetchMock);
  fetchMock.mockReset();
  auth.getUser.mockResolvedValue({ data: { user: { id: userId } }, error: null });
  auth.getSession.mockResolvedValue({
    data: { session: { access_token: 'test-access-token', user: { id: userId } } },
  });
});

describe('Trigger agent admission', () => {
  it('rejects malformed payload before any external call', async () => {
    const response = await post({ messages: [{ role: 'user', content: 'x' }] });
    expect(response.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('rejects oversized payload before any external call', async () => {
    const response = await post({ ...validBody, padding: 'x'.repeat(2 * 1024 * 1024) });
    expect(response.status).toBe(413);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each(['gpt-6-luna', 'gpt-6.2-sol'])('requires backend admission for %s', async model => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 422 }));
    const response = await post({ ...validBody, model });
    expect(response.status).toBe(400);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body).model).toBe(model);
  });

  it('does not create a Trigger run when backend validation fails', async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 422 }));
    const response = await post(validBody);
    expect(response.status).toBe(400);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('does not create a Trigger run after backend 429', async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 429 }));
    const response = await post(validBody);
    expect(response.status).toBe(429);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(
      'https://backend.example/api/v1/agent/trigger-admission'
    );
  });

  it('creates exactly one run after admission with a stable key', async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    fetchMock.mockResolvedValueOnce(Response.json({ id: 'run_123' }));
    const response = await post(validBody);
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ runId: 'run_123' });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][0]).toContain('/tasks/execute-agent/trigger');
    expect(fetchMock.mock.calls[1][1].headers['Idempotency-Key']).toBe(
      `agent:${userId}:${messageId}`
    );
  });
});
