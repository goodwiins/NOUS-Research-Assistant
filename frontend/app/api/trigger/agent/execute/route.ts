import { NextRequest, NextResponse } from 'next/server';
import { z } from 'zod';
import { triggerUpstreamError } from '@/lib/trigger-proxy';
import { createClient } from '@/lib/supabase/server';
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
  model: z.enum(['', 'model-router', 'gpt-5-mini', 'gpt-5.6-luna']).optional(),
  use_rag: z.boolean().optional(),
  max_context_docs: z.number().int().min(1).max(10).optional(),
  thread_id: uuid.optional(),
});

export async function POST(request: NextRequest) {
  if (!TRIGGER_SECRET_KEY) {
    return NextResponse.json(
      { error: 'Trigger.dev not configured' },
      { status: 503 }
    );
  }

  const supabase = await createClient();
  // getUser() verifies the JWT with Supabase; getSession() only reads the
  // (forgeable) cookie. Validate first, then pull the session for the access
  // token we forward downstream.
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
    accessToken: session.access_token,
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
    return triggerUpstreamError(res, 'agent run trigger');
  }

  const data = await res.json();
  return NextResponse.json({ runId: data.id });
}
