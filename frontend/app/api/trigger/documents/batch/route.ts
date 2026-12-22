import { NextRequest, NextResponse } from 'next/server';
import { z } from 'zod';
import { resolveBackendUrl } from '../../../../../config/resolveBackendUrl';
import { createClient } from '@/lib/supabase/server';
import type { components } from '@/types/generated/api';

const TRIGGER_API_URL =
  process.env.TRIGGER_API_URL ?? 'https://api.trigger.dev';
const TRIGGER_SECRET_KEY = process.env.TRIGGER_SECRET_KEY;
const MAX_BODY_BYTES = 4096;
const batchRequest = z.object({
  documentIds: z
    .array(z.uuid())
    .min(1)
    .max(25)
    .refine((ids) => new Set(ids).size === ids.length),
  idempotencyKey: z.uuid(),
  priority: z.enum(['low', 'normal', 'high']).default('normal'),
});

type AdmissionRequest = components['schemas']['BatchTriggerAdmissionRequest'];
type AdmissionResponse = components['schemas']['BatchTriggerAdmissionResponse'];
type CompletionRequest = components['schemas']['BatchTriggerCompletionRequest'];

export async function POST(request: NextRequest) {
  if (!TRIGGER_SECRET_KEY) {
    return NextResponse.json(
      { error: 'Trigger.dev not configured' },
      { status: 503 }
    );
  }
  const supabase = await createClient();
  const {
    data: { user },
    error: authError,
  } = await supabase.auth.getUser();
  if (authError || !user) {
    return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
  }
  // getUser verifies the identity; only then use the matching session token
  // for backend-owned admission and the worker's per-document authorization.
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
        return NextResponse.json(
          { error: 'Batch request too large' },
          { status: 413 }
        );
      }
      text += decoder.decode(value, { stream: true });
    }
    raw = JSON.parse(text + decoder.decode());
  } catch {
    return NextResponse.json(
      { error: 'Invalid batch request' },
      { status: 400 }
    );
  }
  const parsed = batchRequest.safeParse(raw);
  if (!parsed.success) {
    return NextResponse.json(
      { error: 'Invalid batch request' },
      { status: 400 }
    );
  }
  const body = parsed.data;
  const admissionBody: AdmissionRequest = {
    document_ids: body.documentIds,
    idempotency_key: body.idempotencyKey,
    priority: body.priority,
  };
  const backendUrl = resolveBackendUrl();
  const userHeaders = {
    'Content-Type': 'application/json',
    Authorization: `Bearer ${session.access_token}`,
  };

  let admission: Response;
  try {
    admission = await fetch(
      `${backendUrl}/api/v1/processing/trigger-batch-admission`,
      {
        method: 'POST',
        headers: userHeaders,
        body: JSON.stringify(admissionBody),
        cache: 'no-store',
        signal: AbortSignal.timeout(3000),
      }
    );
  } catch {
    return NextResponse.json(
      { error: 'Batch service unavailable' },
      { status: 503 }
    );
  }
  if (admission.status === 404) {
    return NextResponse.json({ error: 'Document not found' }, { status: 404 });
  }
  if (admission.status === 409) {
    return NextResponse.json(
      { error: 'Batch cannot be queued' },
      { status: 409 }
    );
  }
  if (admission.status === 429) {
    return NextResponse.json(
      { error: 'Batch work limit exceeded' },
      { status: 429 }
    );
  }
  if (admission.status === 422) {
    return NextResponse.json(
      { error: 'Invalid batch request' },
      { status: 400 }
    );
  }
  if (!admission.ok) {
    return NextResponse.json(
      { error: 'Batch service unavailable' },
      { status: 503 }
    );
  }

  let decision: AdmissionResponse;
  try {
    decision = await admission.json();
  } catch {
    return NextResponse.json(
      { error: 'Batch service unavailable' },
      { status: 503 }
    );
  }
  if (decision.state === 'existing' && typeof decision.run_id === 'string') {
    return NextResponse.json({ runId: decision.run_id });
  }
  if (decision.state !== 'new' && decision.state !== 'resume') {
    return NextResponse.json(
      { error: 'Batch service unavailable' },
      { status: 503 }
    );
  }
  if (
    typeof decision.capability !== 'string' ||
    !/^[A-Za-z0-9_-]{43}$/.test(decision.capability)
  ) {
    return NextResponse.json(
      { error: 'Batch service unavailable' },
      { status: 503 }
    );
  }

  const payload = {
    documentIds: body.documentIds,
    priority: body.priority,
    capability: decision.capability,
  };
  let res: Response;
  try {
    res = await fetch(
      `${TRIGGER_API_URL}/api/v1/tasks/batch-process-documents/trigger`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${TRIGGER_SECRET_KEY}`,
          'idempotency-key': `batch:${user.id.toLowerCase()}:${body.idempotencyKey.toLowerCase()}`,
          'idempotency-key-ttl': '24h',
        },
        body: JSON.stringify({ payload }),
        signal: AbortSignal.timeout(10000),
      }
    );
  } catch {
    return NextResponse.json(
      { error: 'Batch queue unavailable' },
      { status: 503 }
    );
  }
  if (!res.ok) {
    // This upstream has seen the scoped capability in the request payload.
    // An error body could echo it, so do not read, forward, or log the body.
    console.error(`Trigger.dev document batch trigger failed: ${res.status}`);
    return NextResponse.json(
      { error: 'Batch queue unavailable' },
      { status: res.status === 404 ? 404 : 502 }
    );
  }

  let runId: unknown;
  try {
    runId = (await res.json()).id;
  } catch {
    return NextResponse.json(
      { error: 'Batch queue unavailable' },
      { status: 503 }
    );
  }
  if (typeof runId !== 'string' || !/^run_[A-Za-z0-9_-]+$/.test(runId)) {
    return NextResponse.json(
      { error: 'Batch queue unavailable' },
      { status: 503 }
    );
  }
  const completionBody: CompletionRequest = { ...admissionBody, run_id: runId };
  try {
    const completion = await fetch(
      `${backendUrl}/api/v1/processing/trigger-batch-completion`,
      {
        method: 'POST',
        headers: userHeaders,
        body: JSON.stringify(completionBody),
        cache: 'no-store',
        signal: AbortSignal.timeout(3000),
      }
    );
    if (!completion.ok) console.error('Failed to record document batch run');
  } catch {
    // The run exists; the pending reservation prevents another enqueue with
    // this key. Return its run ID even when completion recording is unavailable.
    console.error('Failed to record document batch run');
  }
  return NextResponse.json({ runId });
}
