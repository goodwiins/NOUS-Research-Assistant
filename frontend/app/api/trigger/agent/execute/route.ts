import { NextRequest, NextResponse } from 'next/server';
import { z } from 'zod';
import { createClient } from '@/lib/supabase/server';
import { createHmac } from 'node:crypto';
import { resolveBackendUrl } from '../../../../../config/resolveBackendUrl';

const TRIGGER_API_URL =
  process.env.TRIGGER_API_URL ?? 'https://api.trigger.dev';
const TRIGGER_SECRET_KEY = process.env.TRIGGER_SECRET_KEY;
const MAX_BODY_BYTES = 2 * 1024 * 1024;
const uuid = z.uuid();
const agentRequest = z.object({
  messages: z.array(z.object({
    role: z.enum(['user', 'assistant']),
    content: z.string().max(32_000),
    client_message_id: uuid.optional(),
  })).min(1).max(50).refine(messages => messages.some(m => m.role === 'user')),
  page_context: z.object({ type: z.string().max(64) }).catchall(z.unknown()).optional(),
  model: z.enum(['', 'model-router', 'gpt-5-mini', 'gpt-5.6-luna', 'gpt-6-luna', 'gpt-6.2-sol']).optional(),
  use_rag: z.boolean().optional(),
  max_context_docs: z.number().int().min(1).max(10).optional(),
  thread_id: uuid.optional(),
});

// The ticket is bound to one user and one run: `run` is the newest user
// turn's client_message_id, the key the backend dedupes /agent/execute on.
function agentTicket(userId: string, runKey: string): string {
  const key = process.env.TRIGGER_AGENT_SIGNING_KEY;
  if (!key || Buffer.byteLength(key) < 32) {
    throw new Error('Trigger agent signing key is not configured');
  }
  const now = Math.floor(Date.now() / 1000);
  const header = Buffer.from(
    JSON.stringify({ alg: 'HS256', typ: 'JWT' })
  ).toString('base64url');
  const claims = Buffer.from(
    JSON.stringify({
      iss: 'nous-trigger',
      aud: 'nous-backend',
      sub: userId,
      scope: 'trigger:agent',
      run: runKey,
      iat: now,
      exp: now + 90 * 60,
    })
  ).toString('base64url');
  const signingInput = `${header}.${claims}`;
  const signature = createHmac('sha256', key)
    .update(signingInput)
    .digest('base64url');
  return `${signingInput}.${signature}`;
}

export async function POST(request: NextRequest): Promise<NextResponse> {
  if (
    !TRIGGER_SECRET_KEY ||
    !process.env.TRIGGER_AGENT_SIGNING_KEY ||
    Buffer.byteLength(process.env.TRIGGER_AGENT_SIGNING_KEY) < 32
  ) {
    return NextResponse.json(
      { error: 'Trigger.dev not configured' },
      { status: 503 }
    );
  }

  const supabase = await createClient();
  // getUser() verifies the session with Supabase before we mint a scoped ticket.
  const {
    data: { user },
    error: authError,
  } = await supabase.auth.getUser();
  if (authError || !user) {
    return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
  }
  const {
    data: { session },
  } = await supabase.auth.getSession();
  if (!session?.access_token || session.user?.id !== user.id) {
    return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
  }

  let raw: unknown;
  try {
    const reader = request.body?.getReader();
    if (!reader) throw new Error('Empty body');
    const decoder = new TextDecoder();
    let text = '';
    let bytes = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > MAX_BODY_BYTES) {
        await reader.cancel();
        return NextResponse.json({ error: 'Agent request too large' }, { status: 413 });
      }
      text += decoder.decode(value, { stream: true });
    }
    raw = JSON.parse(text + decoder.decode());
  } catch {
    return NextResponse.json({ error: 'Invalid agent request' }, { status: 400 });
  }
  const parsed = agentRequest.safeParse(raw);
  if (!parsed.success) {
    return NextResponse.json({ error: 'Invalid agent request' }, { status: 400 });
  }
  const body = parsed.data;
  const lastUserMessage = [...body.messages].reverse().find(m => m.role === 'user');
  if (!lastUserMessage?.client_message_id) {
    return NextResponse.json({ error: 'Invalid agent request' }, { status: 400 });
  }

  // The backend authenticates this token and owns the shared per-user quota.
  // Fail closed: no external Trigger run may be created without admission.
  let admission: Response;
  try {
    admission = await fetch(`${resolveBackendUrl()}/api/v1/agent/trigger-admission`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${session.access_token}`,
      },
      body: JSON.stringify(body),
      cache: 'no-store',
      signal: AbortSignal.timeout(3000),
    });
  } catch {
    return NextResponse.json({ error: 'Agent run service unavailable' }, { status: 503 });
  }
  if (admission.status === 429) {
    return NextResponse.json({ error: 'Agent run rate limit exceeded' }, { status: 429 });
  }
  if (admission.status === 422) {
    return NextResponse.json({ error: 'Invalid agent request' }, { status: 400 });
  }
  if (!admission.ok) {
    return NextResponse.json({ error: 'Agent run service unavailable' }, { status: 503 });
  }

  const payload = {
    messages: body.messages,
    pageContext: body.page_context,
    model: body.model,
    useRag: body.use_rag,
    maxContextDocs: body.max_context_docs,
    threadId: body.thread_id,
    userId: user.id,
    backendToken: agentTicket(user.id, lastUserMessage.client_message_id),
  };

  const res = await fetch(
    `${TRIGGER_API_URL}/api/v1/tasks/execute-agent/trigger`,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${TRIGGER_SECRET_KEY}`,
        'Idempotency-Key': `agent:${user.id}:${lastUserMessage.client_message_id}`,
      },
      body: JSON.stringify({ payload }),
    }
  );

  if (!res.ok) {
    // This upstream has seen the agent ticket in the request payload. An error
    // body could echo it, so do not read, forward, or log the body.
    console.error(`Trigger.dev agent run trigger failed: ${res.status}`);
    return NextResponse.json(
      { error: 'Agent run service request failed' },
      { status: res.status === 404 ? 404 : 502 }
    );
  }

  const data = await res.json();
  return NextResponse.json({ runId: data.id });
}
