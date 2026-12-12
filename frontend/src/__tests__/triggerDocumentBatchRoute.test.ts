import { beforeEach, describe, expect, it, vi } from 'vitest';

const auth = vi.hoisted(() => ({ getUser: vi.fn(), getSession: vi.fn() }));
vi.mock('@/lib/supabase/server', () => ({
  createClient: async () => ({ auth }),
}));
vi.mock('next/server', () => ({
  NextResponse: {
    json: (body: unknown, init?: ResponseInit) => Response.json(body, init),
  },
}));

const fetchMock = vi.fn();
const userId = '11111111-1111-4111-8111-111111111111';
const documentId = '22222222-2222-4222-8222-222222222222';
const requestKey = '33333333-3333-4333-8333-333333333333';
const capability = 'c'.repeat(43);
const body = { documentIds: [documentId], idempotencyKey: requestKey };

async function post(value: unknown): Promise<Response> {
  const { POST } = await import('../../app/api/trigger/documents/batch/route');
  return POST(
    new Request('http://localhost/api/trigger/documents/batch', {
      method: 'POST',
      body: JSON.stringify(value),
    }) as never
  );
}

beforeEach(() => {
  vi.resetModules();
  vi.stubEnv('TRIGGER_SECRET_KEY', 'test-secret');
  vi.stubEnv('BACKEND_URL', 'https://backend.example');
  vi.stubGlobal('fetch', fetchMock);
  fetchMock.mockReset();
  auth.getUser.mockResolvedValue({
    data: { user: { id: userId } },
    error: null,
  });
  auth.getSession.mockResolvedValue({
    data: {
      session: { access_token: 'verified-user-token', user: { id: userId } },
    },
  });
});

describe('Trigger document batch admission', () => {
  it('requires verified identity and a matching user session', async () => {
    auth.getUser.mockResolvedValueOnce({ data: { user: null }, error: null });
    expect((await post(body)).status).toBe(401);
    auth.getSession.mockResolvedValueOnce({
      data: { session: { access_token: 'token', user: { id: documentId } } },
    });
    expect((await post(body)).status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('rejects oversized, duplicate, and over-cap requests before admission', async () => {
    expect((await post({ ...body, padding: 'x'.repeat(4096) })).status).toBe(
      413
    );
    expect(
      (await post({ ...body, documentIds: [documentId, documentId] })).status
    ).toBe(400);
    expect(
      (
        await post({
          ...body,
          documentIds: Array.from(
            { length: 26 },
            (_, i) => `00000000-0000-4000-8000-${String(i).padStart(12, '0')}`
          ),
        })
      ).status
    ).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('does not reach Trigger when any document is unauthorized', async () => {
    fetchMock.mockResolvedValueOnce(
      Response.json({ detail: 'Document not found' }, { status: 404 })
    );
    expect((await post(body)).status).toBe(404);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(
      'https://backend.example/api/v1/processing/trigger-batch-admission'
    );
  });

  it('does not reach Trigger when the shared user budget is exhausted', async () => {
    fetchMock.mockResolvedValueOnce(
      Response.json({ detail: 'limit' }, { status: 429 })
    );
    expect((await post(body)).status).toBe(429);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('queues once with a stable key and records the run ID', async () => {
    fetchMock.mockResolvedValueOnce(
      Response.json({ state: 'new', run_id: null, capability })
    );
    fetchMock.mockResolvedValueOnce(Response.json({ id: 'run_123' }));
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    const response = await post({ ...body, userId: documentId });
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ runId: 'run_123' });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    const triggerOptions = fetchMock.mock.calls[1][1];
    expect(triggerOptions.headers['idempotency-key']).toBe(
      `batch:${userId}:${requestKey}`
    );
    expect(triggerOptions.headers['idempotency-key-ttl']).toBe('24h');
    expect(JSON.parse(triggerOptions.body).payload).toMatchObject({
      documentIds: [documentId],
      capability,
    });
    expect(JSON.stringify(fetchMock.mock.calls[1])).not.toContain(
      'verified-user-token'
    );
    expect(fetchMock.mock.calls[2][0]).toContain(
      '/processing/trigger-batch-completion'
    );
  });

  it('fails closed when admission omits the scoped capability', async () => {
    fetchMock.mockResolvedValueOnce(
      Response.json({ state: 'new', run_id: null, capability: null })
    );
    expect((await post(body)).status).toBe(503);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('never reads, logs, or returns an upstream error that echoes the capability', async () => {
    fetchMock.mockResolvedValueOnce(
      Response.json({ state: 'new', run_id: null, capability })
    );
    const upstream = new Response(`failed: ${capability}`, { status: 502 });
    fetchMock.mockResolvedValueOnce(upstream);
    const errorLog = vi.spyOn(console, 'error').mockImplementation(() => {});

    try {
      const response = await post(body);
      expect(response.status).toBe(502);
      expect(JSON.stringify(await response.json())).not.toContain(capability);
      expect(JSON.stringify(errorLog.mock.calls)).not.toContain(capability);
      expect(upstream.bodyUsed).toBe(false);
    } finally {
      errorLog.mockRestore();
    }
  });

  it('returns the original run for a repeated key without contacting Trigger', async () => {
    fetchMock.mockResolvedValueOnce(
      Response.json({ state: 'existing', run_id: 'run_original' })
    );
    const response = await post(body);
    expect(await response.json()).toEqual({ runId: 'run_original' });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('rejects an in-flight duplicate without contacting Trigger', async () => {
    fetchMock.mockResolvedValueOnce(
      Response.json({ detail: 'pending' }, { status: 409 })
    );
    expect((await post(body)).status).toBe(409);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('replays a pending submission with the same capability and Trigger key', async () => {
    fetchMock.mockResolvedValueOnce(
      Response.json({ state: 'resume', run_id: null, capability })
    );
    fetchMock.mockResolvedValueOnce(Response.json({ id: 'run_original', isCached: true }));
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    const response = await post(body);
    expect(await response.json()).toEqual({ runId: 'run_original' });
    expect(fetchMock.mock.calls[1][1].headers['idempotency-key']).toBe(
      `batch:${userId}:${requestKey}`
    );
    expect(JSON.parse(fetchMock.mock.calls[1][1].body).payload.capability).toBe(
      capability
    );
  });

  it('recovers an ambiguous Trigger timeout on the same user key', async () => {
    fetchMock.mockResolvedValueOnce(Response.json({ state: 'new', capability }));
    fetchMock.mockRejectedValueOnce(new Error('timeout'));
    expect((await post(body)).status).toBe(503);
    fetchMock.mockResolvedValueOnce(Response.json({ state: 'resume', capability }));
    fetchMock.mockResolvedValueOnce(Response.json({ id: 'run_original', isCached: true }));
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    expect(await (await post(body)).json()).toEqual({ runId: 'run_original' });
    expect(fetchMock.mock.calls[1][1].headers['idempotency-key']).toBe(
      fetchMock.mock.calls[3][1].headers['idempotency-key']
    );
  });

  it('uses one Trigger key when an ambiguous submission is retried with different UUID case', async () => {
    // Mutation proof: remove idempotencyKey.toLowerCase() from
    // frontend/app/api/trigger/documents/batch/route.ts:183, run
    // pnpm --dir frontend exec vitest run src/__tests__/triggerDocumentBatchRoute.test.ts -t 'different UUID case'
    const upperKey = 'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA';
    const lowerKey = upperKey.toLowerCase();
    fetchMock.mockResolvedValueOnce(Response.json({ state: 'new', capability }));
    fetchMock.mockRejectedValueOnce(new Error('ambiguous timeout'));
    expect((await post({ ...body, idempotencyKey: upperKey })).status).toBe(
      503
    );

    fetchMock.mockResolvedValueOnce(
      Response.json({ state: 'resume', capability })
    );
    fetchMock.mockResolvedValueOnce(
      Response.json({ id: 'run_original', isCached: true })
    );
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    expect(
      await (await post({ ...body, idempotencyKey: lowerKey })).json()
    ).toEqual({ runId: 'run_original' });

    const firstAdmission = JSON.parse(fetchMock.mock.calls[0][1].body);
    const secondAdmission = JSON.parse(fetchMock.mock.calls[2][1].body);
    expect(firstAdmission.idempotency_key.toLowerCase()).toBe(
      secondAdmission.idempotency_key.toLowerCase()
    );
    expect(fetchMock.mock.calls[1][1].headers['idempotency-key']).toBe(
      fetchMock.mock.calls[3][1].headers['idempotency-key']
    );
    expect(fetchMock.mock.calls[3][1].headers['idempotency-key']).toBe(
      `batch:${userId}:${lowerKey}`
    );
  });
});
