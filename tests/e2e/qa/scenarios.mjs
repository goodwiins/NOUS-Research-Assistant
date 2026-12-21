import { createHash, randomUUID } from 'node:crypto';
import { capabilityProbe, responsiveNavigation } from './release.mjs';
import { assertPdfPersistence, assertPdfQuoteRequest, assertPdfRequest, makeSelectionPdf, observePdfUi, verifyPdfResult } from './pdf-chat.mjs';

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const SAFE_STREAM_EVENT_TYPES = new Set(['status', 'token', 'done', 'error', 'confirmation', 'tool_call', 'tool_result', 'metadata']);

function assertThat(condition, message, evidence = []) {
  if (!condition) {
    const error = new Error(message);
    error.evidence = evidence;
    throw error;
  }
}

/** Join only the public token payloads from a stream for deterministic QA. */
export function extractAnswerText(events = []) {
  return events
    .filter((item) => item?.event === 'token')
    .map((item) => item?.data?.content)
    .filter((content) => typeof content === 'string')
    .join('');
}

function streamDiagnostics(events, phase) {
  const values = Array.isArray(events) ? events : [];
  const eventTypes = values.map((item) => SAFE_STREAM_EVENT_TYPES.has(item?.event) ? item.event : 'other');
  const acceptedRunIds = values
    .filter((item) => item?.event === 'status' && item?.data?.phase === 'accepted')
    .map((item) => item?.data?.run_id)
    .filter((runId) => typeof runId === 'string' && UUID.test(runId));
  return {
    phase: String(phase ?? 'stream').replace(/[^A-Za-z0-9._-]/g, '_').slice(0, 64),
    eventCount: Math.min(values.length, 100),
    eventTypes: [...new Set(eventTypes)].slice(0, 20),
    tokenEventCount: Math.min(values.filter((item) => item?.event === 'token').length, 100),
    acceptedRunIds: [...new Set(acceptedRunIds)].slice(0, 8),
  };
}

function normalizedAnswer(value) {
  return String(value ?? '').replace(/\s+/g, ' ').trim();
}

/**
 * Remove only presentation wrappers that a model may add around an exact
 * token. Prose, prefixes, suffixes, and partial tokens remain mismatches.
 */
function boundedTokenAnswer(value) {
  let answer = String(value ?? '').trim();
  answer = answer
    .replace(/^```(?:text|plaintext)?\s*/i, '')
    .replace(/\s*```$/i, '')
    .trim();
  answer = answer.replace(/[.,;:!?]+$/g, '').trim();
  answer = answer.replace(/^[`'"“”‘’]+|[`'"“”‘’]+$/g, '').trim();
  return answer.replace(/[.,;:!?]+$/g, '').trim();
}

function answerDiagnostics(events, expected, phase) {
  const rawAnswer = extractAnswerText(events);
  return {
    ...streamDiagnostics(events, phase),
    exactMatch: rawAnswer === expected,
    formattingNormalizedMatch: normalizedAnswer(rawAnswer) === normalizedAnswer(expected),
    boundedFormattingMatch: boundedTokenAnswer(rawAnswer) === boundedTokenAnswer(expected),
    answerEmpty: rawAnswer.trim().length === 0,
    answerLength: Math.min(rawAnswer.length, 4000),
    trimmedAnswerLength: Math.min(rawAnswer.trim().length, 4000),
    expectedLength: Math.min(String(expected ?? '').length, 4000),
  };
}

function assertStreamDone(stream, phase) {
  const events = Array.isArray(stream?.events) ? stream.events : [];
  const diagnostic = {
    ...streamDiagnostics(events, phase),
    terminal: stream?.terminal === true,
    done: events.some((item) => item?.event === 'done'),
    errorCategory: 'stream',
    errorCode: 'MISSING_DONE',
  };
  assertThat(diagnostic.done, 'Stream did not emit a done event', diagnostic);
  return diagnostic;
}

/** Exact answer oracle: only bounded presentation wrappers may vary. */
export function assertExactAnswer(events, expected, phase = 'answer') {
  const diagnostic = answerDiagnostics(events, expected, phase);
  if (diagnostic.answerEmpty) {
    assertThat(false, 'Model answer was empty', { ...diagnostic, errorCategory: 'answer', errorCode: 'ANSWER_EMPTY' });
  }
  if (!diagnostic.exactMatch && !diagnostic.boundedFormattingMatch) {
    assertThat(false, 'Model answer did not exactly equal the expected token', { ...diagnostic, errorCategory: 'answer', errorCode: 'ANSWER_MISMATCH' });
  }
  return extractAnswerText(events);
}

export function isCanonicalEmptyThreadMessageList(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) return false;
  const keys = Object.keys(data).sort();
  if (keys.join('|') !== 'has_more|limit|messages|page|total') return false;
  return Array.isArray(data.messages)
    && data.messages.length === 0
    && data.total === 0
    && data.has_more === false
    && data.page === 1
    && Number.isInteger(data.limit)
    && data.limit >= 1;
}

/** Idempotency oracle used by the lifecycle case and its local negative test. */
export function assertIdempotentMessage({ firstId, secondId, messages, clientMessageId, content }) {
  assertThat(firstId === secondId, 'Duplicate client_message_id returned a different message ID');
  const matching = (Array.isArray(messages) ? messages : [])
    .filter((item) => item?.client_message_id === clientMessageId);
  assertThat(matching.length === 1, `Expected exactly one persisted message for client_message_id (found ${matching.length})`);
  assertThat(matching[0]?.content === content, 'Idempotent message content was not persisted exactly');
}

function threadUrl(threadId) {
  return `/chat?thread=${encodeURIComponent(threadId)}`;
}

function messageComposer(page) {
  return page.getByRole('textbox', { name: 'Message', exact: true });
}

/** Scope transient transport failures to the newest alert in a long chat. */
export function latestAlertLocator(page) {
  return page.getByRole('alert').last();
}

async function waitForCondition(check, timeoutMs, message) {
  const deadline = Date.now() + timeoutMs;
  let lastError;
  while (Date.now() < deadline) {
    try {
      const result = await check();
      if (result) return result;
    } catch (error) {
      lastError = error;
    }
    await new Promise((resolve) => setTimeout(resolve, Math.min(100, Math.max(1, deadline - Date.now()))));
  }
  if (lastError) throw lastError;
  throw new Error(message);
}

function responseId(response, key = 'id') {
  const id = response?.data?.[key] ?? response?.data?.document_id;
  assertThat(typeof id === 'string' && UUID.test(id), `Expected a UUID ${key} in the API response`);
  return id;
}

async function makeThread(session, evidence, title = 'lifecycle', options = {}) {
  // All fixture mutations use the same authenticated browser session that
  // owns the campaign. The API must never be exercised anonymously and then
  // mislabeled as an authenticated workflow pass.
  if (typeof session.login === 'function') await session.login();
  const prefix = evidence.fixturePrefix;
  let workspaceId = options.workspaceId ?? null;
  if (workspaceId) {
    // The chat UI resolves /chat against the account's default workspace. A
    // second workspace would be invisible in the same sidebar, so callers
    // that exercise history/drafts must explicitly reuse an owned workspace.
    session.ledger.requireOwned('workspace', workspaceId);
  } else {
    const workspaceResponse = await session.request('/api/v2/workspaces', {
      target: 'backend',
      method: 'POST',
      json: { name: `${prefix} workspace`, description: 'Synthetic QA fixture' },
    });
    workspaceId = responseId(workspaceResponse);
    session.registerFixture('workspace', workspaceId, { title: `${prefix} workspace` });
  }

  const conversationResponse = await session.request('/api/v2/workspaces/' + encodeURIComponent(workspaceId) + '/conversations', {
    target: 'backend',
    method: 'POST',
    json: { workspace_id: workspaceId, title: `${prefix} ${title}` },
  });
  const conversationId = responseId(conversationResponse);
  session.registerFixture('conversation', conversationId, { title: `${prefix} ${title}`, workspaceId });

  const threadResponse = await session.request('/api/v2/threads', {
    target: 'backend',
    method: 'POST',
    json: { conversation_id: conversationId, title: `${prefix} ${title}` },
  });
  const threadId = responseId(threadResponse);
  session.registerFixture('thread', threadId, { title: `${prefix} ${title}`, conversationId });
  return { workspaceId, conversationId, threadId };
}

// Must match frontend/src/services/workspaceService.ts WS_CACHE_VERSION.
export const WORKSPACE_CACHE_VERSION = 1;
const WORKSPACE_CACHE_KEYS = ['default-workspace-object', 'default-workspace-cached-at', 'default-workspace-id', 'default-conversation-id'];

/**
 * Select an owned workspace through the account-stamped cache contract the
 * app reads (workspaceService.readCachedWorkspace). A record without the
 * current version and the signed-in account's id is discarded unread, so the
 * app would fall back to the account's default workspace and every
 * fixture-scoped wait would run to the scenario timeout.
 */
export async function setDefaultWorkspaceCache(session, page, workspaceId) {
  session.ledger?.requireOwned?.('workspace', workspaceId);
  const actor = await session.request('/api/v1/auth/me', { target: 'backend' });
  const ownerUserId = actor.data?.user?.id;
  assertThat(UUID.test(String(ownerUserId)), 'Workspace selection requires the authenticated account identity');
  const workspace = await session.request(`/api/v2/workspaces/${encodeURIComponent(workspaceId)}`, { target: 'backend' });
  assertThat(workspace.data?.id === workspaceId, 'Workspace selection fetched a different workspace than the owned fixture');
  const record = { version: WORKSPACE_CACHE_VERSION, ownerUserId, cachedAt: Date.now(), workspace: workspace.data };
  return page.evaluate(({ keys, value }) => {
    const previous = Object.fromEntries(keys.map((key) => [key, localStorage.getItem(key)]));
    keys.forEach((key) => localStorage.removeItem(key));
    localStorage.setItem('default-workspace-object', JSON.stringify(value));
    return previous;
  }, { keys: WORKSPACE_CACHE_KEYS, value: record });
}

export const STEP_TIMEOUT_MIN_MS = 1_000;
export const STEP_TIMEOUT_MAX_MS = 60_000;
export const STEP_TIMEOUT_RESERVE_MS = 5_000;

/**
 * Bound for one inner wait, derived from the time left before the runner's
 * scenario deadline (session.scenarioDeadline, set by runCampaign). A wait
 * bounded by the full scenario timeout loses the race to the runner's timer,
 * which halts the whole campaign instead of failing this scenario with its
 * own message, so a reserve is kept back for the scenario's own assertion and
 * cleanup. Each wait calls this again, so later waits get what is actually
 * left rather than a fixed slice. Capped at STEP_TIMEOUT_MAX_MS and floored
 * (never 0: Playwright reads timeout 0 as "wait forever"). Without a deadline
 * (a scenario run outside the runner) the full budget counts as remaining.
 */
export function stepTimeout(session, now = Date.now()) {
  const budget = session.config.timeoutMs;
  const deadline = Number.isFinite(session.scenarioDeadline) ? session.scenarioDeadline : now + budget;
  const reserve = Math.min(STEP_TIMEOUT_RESERVE_MS, Math.floor(budget / 4));
  const floor = Math.min(STEP_TIMEOUT_MIN_MS, Math.max(1, Math.floor(budget / 4)));
  return Math.max(floor, Math.min(STEP_TIMEOUT_MAX_MS, deadline - now - reserve));
}

// The composer's attach control uploads through enhancedDocumentService
// (frontend/src/services/enhancedDocumentService.ts: POST /files/upload on the
// v1 API base). The backend (backend/src/api/documents/files.py) rejects a
// disallowed extension with FileValidationError -> 400 and the allowlisted
// detail below; every other failure maps to a different status or detail.
export const ATTACHMENT_UPLOAD_PATH = '/api/v1/files/upload';
export const UNSUPPORTED_TYPE_STATUS = 400;
export const UNSUPPORTED_TYPE_DETAIL = 'File type is not allowed';

export function isAttachmentUploadResponse(response) {
  try {
    return response.request().method() === 'POST' && new URL(response.url()).pathname === ATTACHMENT_UPLOAD_PATH;
  } catch {
    return false;
  }
}

/**
 * Proves the backend saw the upload and refused it for its type. `outcome`
 * is `{ response }` from page.waitForResponse or `{ error }` when no matching
 * response arrived before the step deadline.
 */
export async function assertUnsupportedTypeRejection(outcome) {
  if (!outcome?.response) {
    throw new Error(`Unsupported attachment produced no POST ${ATTACHMENT_UPLOAD_PATH} response (no upload was attempted, or it failed at the network layer)`);
  }
  const status = outcome.response.status();
  if (status === 401 || status === 403) {
    throw new Error(`Unsupported attachment upload was refused for authorization (${status}), not for its file type`);
  }
  if (status >= 500) {
    throw new Error(`Unsupported attachment upload failed server-side (${status}) instead of rejecting the file type`);
  }
  assertThat(status === UNSUPPORTED_TYPE_STATUS, `Unsupported attachment upload returned ${status}, expected ${UNSUPPORTED_TYPE_STATUS} for a disallowed file type`);
  const body = await outcome.response.json().catch(() => null);
  const detail = body?.error?.message ?? body?.detail ?? null;
  assertThat(
    detail === UNSUPPORTED_TYPE_DETAIL,
    `Unsupported attachment upload was rejected for another reason (${typeof detail === 'string' ? detail.slice(0, 120) : 'no detail'}), not as a disallowed file type`
  );
  return { status, detail };
}

async function restoreDefaultWorkspaceCache(page, previous) {
  await page.evaluate((values) => {
    for (const [key, value] of Object.entries(values ?? {})) {
      if (value === null || value === undefined) localStorage.removeItem(key);
      else localStorage.setItem(key, value);
    }
  }, previous);
}

async function assertTranscriptContains(page, text, label, timeoutMs = 10_000) {
  const marker = page.locator('[data-role="user"], [data-role="assistant"]').filter({ hasText: text });
  await marker.first().waitFor({ state: 'visible', timeout: timeoutMs });
  assertThat(await marker.count() > 0, `${label} did not render the expected transcript message`);
}

// The stored text can contain inline code delimiters which disappear
// when rendered. Keep the complete text, including case and punctuation.
export function stoppedTextMatches(stored, rendered) {
  const body = normalizedAnswer(rendered);
  const source = normalizedAnswer(stored);
  return body.length > 0 && (source === body || source.replace(/`([^`]+)`/g, '$1') === body);
}

async function waitForVisibleUnique(locator, label, timeoutMs) {
  try {
    await locator.first().waitFor({ state: 'visible', timeout: timeoutMs });
  } catch {
    throw new Error(`${label} is missing or not visible`);
  }
  assertThat(await locator.count() === 1, `${label} is missing or not unique`);
}

async function waitForArtifactFixture(check, timeoutMs, message) {
  const deadline = Date.now() + Math.min(timeoutMs, 60_000);
  // Await asynchronous fixture processing, without retrying assertion or HTTP
  // failures. At most 120 reads are made; neither polling nor model work is
  // open ended.
  for (let attempt = 0; attempt < 120 && Date.now() < deadline; attempt += 1) {
    const result = await check();
    if (result) return result;
    await new Promise((resolve) => setTimeout(resolve, Math.min(500, Math.max(1, deadline - Date.now()))));
  }
  throw new Error(message);
}

async function assertShareDenied(session, path, options, allowed, message) {
  let status;
  try {
    status = (await session.request(path, { target: 'backend', ...options })).status;
  } catch (error) {
    status = error.status;
  }
  assertThat(allowed.includes(status), message);
  return status;
}

const DRAFT_TERMINAL = new Set(['completed', 'failed', 'cancelled', 'interrupted']);

async function artifactVersionSharing(session, evidence) {
  const page = await session.login();
  const capability = await session.request('/api/v1/artifacts/capabilities', { target: 'backend' });
  if (capability.data?.enabled !== true || capability.data?.sharing_enabled !== true) {
    return { status: 'BLOCKED', reason: 'Artifact publication and sharing capability flags must be enabled', assertion: 'Enabled artifact capabilities are required before fixtures or generation' };
  }
  const identity = await session.request('/api/v1/auth/me', { target: 'backend' });
  const userId = responseId({ data: identity.data?.user });
  const organizationId = identity.data?.user?.organization_id ?? identity.data?.organization?.id;
  assertThat(typeof organizationId === 'string' && UUID.test(organizationId), 'The authenticated fixture actor has no organization identity');
  const protectedSubmission = async (risk, path, options) => {
    // Acceptance can outlive the HTTP request. Reserve protection before
    // submission, including when a successful response has no usable ID.
    session.pendingMutations.set(risk, { method: 'POST', path: path.split('?')[0], startedAt: new Date().toISOString() });
    try {
      return await session.request(path, options);
    } catch (error) {
      // A timeout status may be synthesized by the client; it is not proof
      // that the server rejected the mutation. Keep ambiguous results.
      if (Number.isInteger(error.status) && error.status >= 400 && error.status < 500 && error.status !== 408) session.pendingMutations.delete(risk);
      throw error;
    }
  };
  const createOwnedFixture = async (kind, path, options, metadata, key = 'id') => {
    const risk = randomUUID();
    const response = await protectedSubmission(risk, path, options);
    const id = responseId(response, key);
    session.registerFixture(kind, id, metadata);
    session.pendingMutations.delete(risk);
    return id;
  };

  const workspaceId = await createOwnedFixture('workspace', '/api/v2/workspaces', {
    target: 'backend', method: 'POST', json: { name: `${evidence.fixturePrefix} share workspace`, description: 'Synthetic sharing QA fixture' },
  }, {});
  const projectName = `${evidence.fixturePrefix} share project`;
  const projectId = await createOwnedFixture('project', '/api/v1/projects', {
    target: 'backend', method: 'POST', json: { workspace_id: workspaceId, name: projectName, description: 'Synthetic sharing QA fixture', is_private: true },
  }, { workspaceId });
  const form = new FormData();
  form.append('file', new Blob([fixtureText(evidence.fixturePrefix)], { type: 'text/plain' }), `${evidence.fixturePrefix.replace(/[^A-Za-z0-9_-]/g, '_')}.txt`);
  form.append('title', `${evidence.fixturePrefix} share document`);
  const documentId = await createOwnedFixture('document', '/api/v1/files/upload', { target: 'backend', method: 'POST', body: form }, { projectId }, 'document_id');
  // This association endpoint performs no automatic extraction or KG work.
  // The project attachment endpoint can enqueue unrelated background jobs.
  await session.request(`/api/v2/workspaces/${workspaceId}/collections/${projectId}/documents`, { target: 'backend', method: 'POST', json: { document_ids: [documentId] } });
  await waitForArtifactFixture(async () => {
    const document = await session.request(`/api/v1/documents/${documentId}?include_content=true`, { target: 'backend' });
    assertThat(!['failed', 'cancelled'].includes(document.data?.processing_status), 'Synthetic sharing document processing failed');
    return typeof document.data?.content_text === 'string' && document.data.content_text.includes(evidence.fixturePrefix);
  }, session.config.timeoutMs, 'Synthetic sharing document did not finish processing within the bound');

  let taskId = null;
  let taskTerminal = false;
  let shareId = null;
  let revoked = false;
  const taskRisk = randomUUID();
  const shareRisk = randomUUID();
  const draftBase = `/api/v1/projects/${projectId}/drafts`;
  const observeTerminalTask = async (internal = false) => {
    const response = await session.request(`${draftBase}/status/${encodeURIComponent(taskId)}`, { target: 'backend', internal });
    if (DRAFT_TERMINAL.has(response.data?.status)) {
      taskTerminal = true;
      session.pendingMutations.delete(taskRisk);
    }
    return response.data;
  };
  const revokeOwnedShare = async (internal = false) => {
    await session.ledger.deleteOwned('artifact-share', shareId, async () => {
      const response = await session.request(`/api/v1/artifacts/shares/${shareId}`, { target: 'backend', method: 'DELETE', internal });
      assertThat(response.status === 204, 'Owned share revocation did not complete');
    });
    revoked = true;
    session.pendingMutations.delete(shareRisk);
  };
  try {
    // The campaign budget reserves one generation submission. The generator
    // may make several provider calls internally: those calls are unmeasured,
    // while its source selection and maximum section count are bounded here.
    evidence.reserveModelTurn();
    const query = new URLSearchParams({ themes: 'Synthetic Kestrel fixture control number 7314', document_ids: documentId, max_sections: '2', include_abstract: 'false', style: 'summary' });
    const generated = await protectedSubmission(taskRisk, `${draftBase}?${query}`, { target: 'backend', method: 'POST' });
    assertThat(generated.status === 202, 'Synthetic draft generation was not accepted');
    const acceptedTaskId = generated.data?.task_id;
    assertThat(typeof acceptedTaskId === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(acceptedTaskId), 'Draft generation returned an invalid exact task identity');
    taskId = acceptedTaskId;
    session.pendingMutations.set(taskRisk, { method: 'POST', path: `${draftBase}/status/${taskId}`, startedAt: new Date().toISOString() });
    const completed = await waitForArtifactFixture(async () => {
      const task = await observeTerminalTask();
      assertThat(!taskTerminal || task.status === 'completed', 'Synthetic draft generation ended without a completed version');
      return task.status === 'completed' ? task : null;
    }, session.config.timeoutMs, 'Synthetic draft generation did not complete within the bound');
    const draftId = responseId({ data: { id: completed.draft_id } });
    const version = await waitForArtifactFixture(async () => {
      const listed = await session.request(`/api/v1/artifacts/projects/${projectId}`, { target: 'backend' });
      assertThat(Array.isArray(listed.data), 'Native project artifacts did not return the documented list');
      const matches = listed.data.filter((item) => item?.current_version?.provenance?.native_item_id === draftId);
      assertThat(matches.length <= 1, 'Synthetic draft publication returned multiple artifacts');
      return matches[0]?.current_version ?? null;
    }, session.config.timeoutMs, 'Native draft worker did not publish the committed fixture within the bound');
    const versionId = responseId({ data: { id: version.version_id } });
    const artifactId = responseId({ data: { id: version.artifact_id } });
    const original = await session.request(`/api/v1/artifacts/versions/${versionId}/content`, { target: 'backend', maxResponseBytes: 128 * 1024 });
    assertThat(original.bytes?.byteLength > 0 && original.bytes.byteLength === version.byte_size, 'Synthetic saved artifact bytes were missing or outside the bound');
    assertThat(createHash('sha256').update(original.bytes).digest('hex') === version.sha256, 'Synthetic saved artifact digest did not match its metadata');
    const previewHeading = new TextDecoder().decode(original.bytes).split('\n').find((line) => /^#{1,6}\s+\S/.test(line))?.replace(/^#{1,6}\s+/, '').trim();
    assertThat(version.mime_type === 'text/markdown' && previewHeading?.length > 0, 'Synthetic native fixture did not contain a bounded markdown heading');
    await session.goto(`/projects/${projectId}`);
    await page.getByRole('heading', { name: projectName, exact: true }).first().waitFor({ state: 'visible', timeout: session.config.timeoutMs });
    await evidence.checkpoint('artifact.fixture');

    const expiresAt = new Date(Date.now() + 60 * 60_000).toISOString();
    const shared = await protectedSubmission(shareRisk, '/api/v1/artifacts/shares', {
      target: 'backend', method: 'POST', json: { version_id: versionId, audience_user_ids: [userId], expires_at: expiresAt },
    });
    shareId = responseId(shared);
    session.registerFixture('artifact-share', shareId, { projectId, artifactId });
    session.pendingMutations.set(shareRisk, { method: 'DELETE', path: `/api/v1/artifacts/shares/${shareId}`, startedAt: new Date().toISOString() });
    assertThat(shared.data.version_id === versionId && shared.data.revoked_at === null && Date.parse(shared.data.expires_at) === Date.parse(expiresAt), 'Created share did not pin the requested version and expiry');
    await evidence.checkpoint('artifact.share-created');
    const sharePath = `/api/v1/artifacts/shares/${shareId}`;
    const metadata = await session.request(sharePath, { target: 'backend' });
    assertThat(Object.keys(metadata.data ?? {}).sort().join('|') === 'artifact_id|byte_size|mime_type|sha256|title|version_id', 'Shared metadata exposed private provenance or an unexpected contract');
    assertThat(metadata.data.version_id === versionId && metadata.data.artifact_id === artifactId && metadata.data.sha256 === version.sha256 && metadata.data.title === version.title && metadata.data.mime_type === version.mime_type && metadata.data.byte_size === version.byte_size, 'Shared metadata did not identify the pinned version');
    const content = await session.request(`${sharePath}/content`, { target: 'backend', maxResponseBytes: 128 * 1024 });
    assertThat(Buffer.from(content.bytes).equals(Buffer.from(original.bytes)), 'Shared content did not equal the exact saved bytes');
    assertThat(metadata.headers.get('cache-control') === 'private, no-store' && content.headers.get('cache-control') === 'private, no-store', 'Shared content did not disable public caching');
    const anonymousStatuses = [];
    for (const suffix of ['', '/content']) anonymousStatuses.push(await assertShareDenied(session, `${sharePath}${suffix}`, { forwardAuth: false }, [401, 403], 'Anonymous share access disclosed private content'));
    await session.goto(`/artifacts/shared/${shareId}`);
    await page.getByRole('heading', { name: version.title, exact: true }).first().waitFor({ state: 'visible', timeout: session.config.timeoutMs });
    const preview = page.locator('main .nous-prose');
    await preview.getByText(previewHeading, { exact: true }).first().waitFor({ state: 'visible', timeout: session.config.timeoutMs });
    await evidence.checkpoint('artifact.shared-ready');

    await revokeOwnedShare();
    await evidence.checkpoint('artifact.revoked');
    await page.getByRole('button', { name: 'Refresh shared version', exact: true }).click();
    await page.getByRole('alert').first().waitFor({ state: 'visible', timeout: session.config.timeoutMs });
    for (const suffix of ['', '/content']) await assertShareDenied(session, `${sharePath}${suffix}`, {}, [404], 'Revoked share access disclosed private content');
    assertThat(await preview.count() === 0 && await page.getByRole('heading', { name: version.title, exact: true }).count() === 0 && await page.getByRole('button', { name: /^Download\b/ }).count() === 0, 'Revoked viewer retained private content or download controls');
    assertThat(!(await page.innerText('body')).includes(previewHeading), 'Revoked viewer retained private content in the document');
    await evidence.checkpoint('artifact.no-private-content');
    return {
      assertion: 'An explicit authenticated audience reads the exact saved version; revocation denies metadata and bytes and removes private content on refetch',
      evidence: [{ projectId, artifactId, versionId, shareId, anonymousStatuses, revokedStatus: 404, generationRequests: 1, maxSections: 2, providerCalls: 'unmeasured', budgetSemantics: 'one pre-submission generation reservation; internal provider calls unmeasured' }],
    };
  } finally {
    // Internal requests remain available during runner quarantine. Keep the
    // existing pending-mutation risk until exact child cleanup is proven;
    // failed cleanup retains every parent fixture in the private report.
    if (shareId && !revoked) await revokeOwnedShare(true);
    if (taskId && !taskTerminal) {
      try {
        await session.request(`${draftBase}/cancel/${encodeURIComponent(taskId)}`, { target: 'backend', method: 'POST', internal: true });
      } catch (error) {
        if (error.status !== 409) throw error;
      }
      const task = await observeTerminalTask(true);
      assertThat(DRAFT_TERMINAL.has(task?.status), 'Exact draft task cancellation was not proven terminal; fixtures retained');
    }
  }
}

function fixtureText(prefix) {
  return `${prefix} Kestrel fixture. The control number is 7314. The absent fact is the color amber.`;
}

export async function smokeLogin(session, evidence) {
  await session.goto('/login', { timeoutMs: session.config.timeoutMs });
  const page = session.page;
  // React can render the login shell after DOMContentLoaded. Wait for the
  // actual visible controls within the scenario bound before checking
  // uniqueness; network-idle is neither required nor a reliable UI signal.
  const timeoutMs = session.config.timeoutMs;
  await waitForVisibleUnique(page.locator('#email'), 'Login email field', timeoutMs);
  await waitForVisibleUnique(page.locator('#password'), 'Login password field', timeoutMs);
  await waitForVisibleUnique(page.locator('form button[type="submit"]'), 'Login submit control', timeoutMs);
  // Optional so direct callers without a runner evidence object still work;
  // written as a plain call so check_feature_map.py sees the checkpoint.
  if (typeof evidence?.checkpoint === 'function') await evidence.checkpoint('login.form');
  return { assertion: 'Accessible login fields are rendered', evidence: ['#email', '#password', 'form button[type="submit"]'] };
}

async function assertAssistantContains(page, text, label, timeoutMs = 10_000) {
  // The prompt itself contains the expected token, so only assistant rows
  // count as an answer.
  const marker = page.locator('[data-role="assistant"]').filter({ hasText: text });
  await marker.first().waitFor({ state: 'visible', timeout: timeoutMs });
  assertThat(await marker.count() > 0, `${label} did not render the expected assistant message`);
}

async function sendFromComposer(page, content) {
  await messageComposer(page).fill(content);
  // The /chat composer's Send button has no aria-label; its accessible name
  // is its visible text.
  await page.getByRole('button', { name: 'Send', exact: true }).click();
}

// These fixtures start with an empty thread. An assistant error alongside
// a successful project action is still a user-visible failure.
export async function assertProjectTranscript(page) {
  const count = await page.locator('[data-role="assistant"] [role="alert"]:visible').count();
  assertThat(count === 0, 'Project action showed an assistant error alongside its result');
}

const DENY_SETTLE_MS = 10_000;
// Emitted by the main graph when the user denies a destructive tool call
// (backend/src/services/agent/_nodes_tools.py).
const HITL_DENIED_TEXT = 'Action cancelled by user';

/**
 * Drive `create_project` (a destructive tool) through the web approval
 * dialog. Approve must create the named project; Deny must not, checked over
 * a bounded settle window because a denied run has no positive signal.
 */
async function driveProjectCreation(session, evidence, decision) {
  const fixture = await makeThread(session, evidence, `project ${decision}`);
  const page = await session.login();
  const previousCache = await setDefaultWorkspaceCache(session, page, fixture.workspaceId);
  const projectName = `${evidence.fixturePrefix} project ${decision}`;
  const findProject = async () => {
    const response = await session.request(`/api/v1/projects?search=${encodeURIComponent(projectName)}&limit=10`, { target: 'backend' });
    const items = Array.isArray(response.data?.projects) ? response.data.projects : [];
    return items.find((item) => item?.name === projectName) ?? null;
  };
  let registeredProjectId = null;
  const registerProject = (project) => {
    if (registeredProjectId || !UUID.test(String(project.id))) return;
    session.registerFixture('project', String(project.id), { name: projectName });
    registeredProjectId = String(project.id);
  };
  try {
    await session.goto(threadUrl(fixture.threadId));
    evidence.consumeModelTurn();
    await sendFromComposer(page, `Create a new research project named "${projectName}". Do nothing else.`);
    const dialog = page.getByRole('alertdialog', { name: 'Approval needed' });
    await dialog.waitFor({ state: 'visible', timeout: session.config.timeoutMs });
    if (decision === 'approve') await evidence.checkpoint('project.pending');
    else await evidence.checkpoint('hitl.pending');
    await dialog.getByRole('button', { name: decision === 'approve' ? 'Approve' : 'Deny', exact: true }).click();
    await dialog.waitFor({ state: 'hidden', timeout: session.config.timeoutMs });
    let match = null;
    if (decision === 'approve') {
      match = await waitForCondition(findProject, session.config.timeoutMs, 'Approved project did not appear in GET /api/v1/projects');
    } else {
      const deadline = Date.now() + Math.min(DENY_SETTLE_MS, session.config.timeoutMs);
      while (!match && Date.now() < deadline) {
        match = await findProject();
        if (!match) await new Promise((resolve) => setTimeout(resolve, 500));
      }
    }
    if (match) registerProject(match);
    return { fixture, page, projectName, match };
  } finally {
    // A failed or timed-out wait can still leave an agent-created project
    // behind; look once more so cleanup owns it.
    if (!registeredProjectId) {
      try {
        const late = await findProject();
        if (late) registerProject(late);
      } catch {
        // The original failure is the result; a lookup error must not mask it.
      }
    }
    await restoreDefaultWorkspaceCache(page, previousCache).catch(() => {});
  }
}

async function authenticatedPage(session, path = '/chat') {
  await session.login();
  await session.goto(path);
  session.assertTrustedBrowserUrl(session.page.url());
  return session.page;
}

const scenarios = [
  {
    id: 'smoke.login-availability',
    title: 'Login page renders accessible authentication fields',
    suite: 'smoke',
    prerequisites: ['browser'],
    mode: 'live',
    run: smokeLogin,
  },
  {
    id: 'smoke.dashboard-protection',
    title: 'Unauthenticated dashboard navigation is protected',
    suite: 'smoke',
    prerequisites: ['browser', 'anonymous'],
    mode: 'live',
    async run(session) {
      await session.goto('/dashboard');
      const path = new URL(session.page.url()).pathname;
      assertThat(path === '/login' || path.startsWith('/login/'), `Dashboard did not redirect to login (landed at ${path})`);
      return { assertion: 'Unauthenticated dashboard redirects to /login', evidence: [path] };
    },
  },
  {
    id: 'smoke.backend-health-identity',
    title: 'Backend health and readiness respond without inventing commit identity',
    suite: 'smoke',
    prerequisites: ['identity'],
    mode: 'live',
    async run(session, evidence) {
      const health = await session.request('/health', { target: 'backend' });
      assertThat(health.status === 200 && health.data?.status === 'healthy', 'Backend /health did not report healthy');
      const readiness = await session.request('/health/readiness', { target: 'backend' });
      assertThat(readiness.status === 200 && readiness.data?.status === 'ready', 'Backend readiness did not report ready');
      const identity = evidence.identity(health.data);
      if (identity.status === 'blocked') return { status: 'BLOCKED', reason: identity.reason, assertion: 'Expected backend identity is required' };
      return {
        assertion: 'Backend health and readiness are healthy; commit identity is only recorded when explicitly exposed',
        evidence: [{ health: health.data?.status, readiness: readiness.data?.status, identity }],
      };
    },
  },
  {
    id: 'smoke.malformed-unauthenticated-request',
    title: 'Malformed unauthenticated thread request is denied',
    suite: 'smoke',
    prerequisites: [],
    mode: 'live',
    async run(session) {
      try {
        const response = await session.request('/api/v2/threads/not-a-uuid', { target: 'backend', forwardAuth: false });
        assertThat([401, 403, 404, 422].includes(response.status), `Malformed unauthenticated request unexpectedly returned ${response.status}`);
        return { assertion: 'Malformed request is denied', evidence: [{ status: response.status }] };
      } catch (error) {
        if ([401, 403, 404, 422].includes(error.status)) return { assertion: 'Malformed request is denied', evidence: [{ status: error.status }] };
        throw error;
      }
    },
  },
  {
    id: 'workflow.login-authenticated',
    title: 'Valid credentials leave /login and land on a protected route',
    suite: 'workflow',
    prerequisites: ['auth', 'browser'],
    mode: 'live',
    async run(session, evidence) {
      const page = await session.login();
      const path = new URL(page.url()).pathname;
      assertThat(!/^\/login(?:\/|$)/.test(path), 'Login is still on /login');
      await evidence.checkpoint('login.landed');
      return { assertion: 'Login left /login for a protected route', evidence: [{ path }] };
    },
  },
  {
    id: 'workflow.capability-discovery',
    title: 'The draft and artifact capability endpoints report explicit flags',
    suite: 'workflow',
    prerequisites: ['auth', 'browser'],
    run: capabilityProbe,
  },
  {
    id: 'workflow.responsive-navigation',
    title: 'Protected routes render on desktop and narrow screens',
    suite: 'workflow',
    prerequisites: ['auth', 'browser'],
    run: responsiveNavigation,
  },
  {
    id: 'workflow.workspace-conversation-thread-lifecycle',
    title: 'Owned workspace, conversation, thread, message, and state lifecycle persists',
    suite: 'workflow',
    prerequisites: ['auth', 'writes'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'lifecycle');
      const clientMessageId = randomUUID();
      const body = {
        thread_id: fixture.threadId,
        role: 'user',
        content: fixtureText(evidence.fixturePrefix),
        client_message_id: clientMessageId,
      };
      const first = await session.request('/api/v2/messages', {
        target: 'backend',
        method: 'POST',
        json: body,
      });
      const firstId = responseId(first);
      const second = await session.request('/api/v2/messages', {
        target: 'backend',
        method: 'POST',
        json: body,
      });
      const secondId = responseId(second);
      const listed = await session.request(`/api/v2/threads/${fixture.threadId}/messages?limit=20`, { target: 'backend' });
      assertThat(Array.isArray(listed.data?.items) || Array.isArray(listed.data?.messages), 'Message list shape is not the OpenAPI contract');
      const values = listed.data?.messages ?? listed.data?.items ?? [];
      assertIdempotentMessage({ firstId, secondId, messages: values, clientMessageId, content: body.content });
      await session.request(`/api/v2/threads/${fixture.threadId}/archive`, { target: 'backend', method: 'POST' });
      await session.request(`/api/v2/threads/${fixture.threadId}/reopen`, { target: 'backend', method: 'POST' });
      const resolved = await session.request(`/api/v2/threads/${fixture.threadId}/resolve`, { target: 'backend', method: 'POST' });
      assertThat(['resolved', 'closed'].includes(String(resolved.data?.status).toLowerCase()), `Thread did not resolve (status ${resolved.data?.status ?? 'unknown'})`);
      return { assertion: 'Lifecycle and state transitions persist for exact owned IDs', evidence: [{ threadId: fixture.threadId, messageId: firstId }] };
    },
  },
  {
    id: 'workflow.q-and-a-memory',
    title: 'A follow-up recalls a fresh label without repeating it in the question',
    suite: 'workflow',
    prerequisites: ['auth', 'writes', 'model'],
    createsFixtures: true,
    callsModel: true,
    mode: 'live-model',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'qa');
      const label = 'Linden' + randomUUID().slice(0, 8);
      evidence.consumeModelTurn();
      const first = await session.streamAgent({
        messages: [{ role: 'user', content: `For this chat only, the fictional notebook label is ${label}. Acknowledge by replying with only Ready.` }],
        thread_id: fixture.threadId,
        use_rag: false,
      });
      assertStreamDone(first, 'q-and-a-first');
      const firstAnswer = assertExactAnswer(first.events, 'Ready', 'q-and-a-first-answer');
      const firstMessages = await session.request(`/api/v2/threads/${fixture.threadId}/messages?limit=20`, { target: 'backend' });
      const firstValues = firstMessages.data?.messages ?? firstMessages.data?.items ?? [];
      assertThat(firstValues.some((item) => item?.role === 'assistant' && item?.content === firstAnswer), 'The first Q&A answer was not persisted on its owned thread');
      evidence.consumeModelTurn();
      const followup = 'What was the fictional notebook label in my previous message? Reply only with the exact label.';
      const second = await session.streamAgent({
        messages: [{ role: 'user', content: followup }],
        thread_id: fixture.threadId,
        use_rag: false,
      });
      assertStreamDone(second, 'q-and-a-followup');
      const secondAnswer = assertExactAnswer(second.events, label, 'q-and-a-followup-answer');
      const saved = await session.request(`/api/v2/threads/${fixture.threadId}/messages?limit=20`, { target: 'backend' });
      const history = saved.data?.messages ?? saved.data?.items ?? [];
      assertThat(history.some((m) => m.role === 'user' && m.content === followup), 'Follow-up question was not persisted');
      for (const reply of [firstAnswer, secondAnswer]) {
        assertThat(history.some((m) => m.role === 'assistant' && m.content === reply), 'Saved answers did not match the two streams');
      }
      return {
        assertion: 'The second turn recalled the label from the first turn and both replies persisted',
        evidence: [{ firstTerminal: first.terminal, secondTerminal: second.terminal, firstAnswerLength: firstAnswer.length, secondAnswerLength: secondAnswer.length, persistedFirstAnswer: true }],
      };
    },
  },
  {
    id: 'workflow.message-pagination-order',
    title: 'Owned message pagination preserves bounded chronological order',
    suite: 'workflow',
    prerequisites: ['auth', 'writes'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'pagination');
      const contents = ['page-one', 'page-two', 'page-three'].map((label) => `${evidence.fixturePrefix} ${label}`);
      for (const content of contents) {
        await session.request('/api/v2/messages', {
          target: 'backend',
          method: 'POST',
          json: { thread_id: fixture.threadId, role: 'user', content, client_message_id: randomUUID() },
        });
      }
      const page = await session.request(`/api/v2/threads/${fixture.threadId}/messages?limit=2&order=desc`, { target: 'backend' });
      const values = page.data?.messages ?? page.data?.items ?? [];
      assertThat(values.length === 2, `Expected exactly two messages in the bounded page (found ${values.length})`);
      assertThat(values.map((item) => item.content).join('|') === contents.slice(1).reverse().join('|'), 'Newest-first bounded page was not returned in the documented order');
      assertThat(page.data?.has_more === true || page.data?.total >= 3, 'Pagination response omitted continuation metadata');
      return { assertion: 'The most recent bounded page contains the expected messages in order', evidence: [{ returned: values.length, hasMore: page.data?.has_more ?? null }] };
    },
  },
  {
    id: 'workflow.q-and-a-thread-isolation',
    title: 'Inline-only Q&A context stays isolated between two owned threads',
    suite: 'workflow',
    prerequisites: ['auth', 'writes', 'model'],
    createsFixtures: true,
    callsModel: true,
    mode: 'live-model',
    async run(session, evidence) {
      const firstFixture = await makeThread(session, evidence, 'qa-isolation-a');
      const secondFixture = await makeThread(session, evidence, 'qa-isolation-b');
      const suffix = evidence.runId.replace(/[^A-Za-z0-9]/g, '').slice(-10);
      const firstMarker = `KestrelA${suffix}`;
      const secondMarker = `MartenB${suffix}`;
      evidence.consumeModelTurn();
      const first = await session.streamAgent({
        messages: [{ role: 'user', content: `Reply exactly with ${firstMarker} and no other text.` }],
        thread_id: firstFixture.threadId,
        use_rag: false,
      });
      assertStreamDone(first, 'isolation-first');
      const firstAnswer = assertExactAnswer(first.events, firstMarker, 'isolation-first-answer');
      const firstMessages = await session.request(`/api/v2/threads/${firstFixture.threadId}/messages?limit=20`, { target: 'backend' });
      const firstValues = firstMessages.data?.messages ?? firstMessages.data?.items ?? [];
      assertThat(firstValues.some((item) => item?.role === 'assistant' && item?.content === firstAnswer), 'First thread did not persist its own model answer');
      evidence.consumeModelTurn();
      const second = await session.streamAgent({
        messages: [{ role: 'user', content: `Reply exactly with ${secondMarker} and no other text.` }],
        thread_id: secondFixture.threadId,
        use_rag: false,
      });
      assertStreamDone(second, 'isolation-second');
      const secondAnswer = assertExactAnswer(second.events, secondMarker, 'isolation-second-answer');
      const secondMessages = await session.request(`/api/v2/threads/${secondFixture.threadId}/messages?limit=20`, { target: 'backend' });
      const secondValues = secondMessages.data?.messages ?? secondMessages.data?.items ?? [];
      assertThat(secondValues.some((item) => item?.role === 'assistant' && item?.content === secondAnswer), 'Second thread did not persist its own model answer');
      assertThat(firstValues.every((item) => !String(item?.content ?? '').includes(secondMarker)), 'First thread contained the second thread marker');
      assertThat(secondValues.every((item) => !String(item?.content ?? '').includes(firstMarker)), 'Second thread contained the first thread marker');
      return {
        assertion: 'Two owned threads persist only their own inline-only marker with RAG disabled and no attachments',
        evidence: [{ firstMarkerLength: firstMarker.length, secondMarkerLength: secondMarker.length, rag: false, attachments: 0, isolatedPersistedAnswers: true }],
      };
    },
  },
  {
    id: 'workflow.reload-persistence',
    title: 'Persisted thread messages survive a browser reload',
    suite: 'workflow',
    prerequisites: ['auth', 'writes'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'reload');
      const content = `${evidence.fixturePrefix} reload marker`;
      await session.request('/api/v2/messages', {
        target: 'backend', method: 'POST', json: { thread_id: fixture.threadId, content, role: 'user', client_message_id: randomUUID() },
      });
      await authenticatedPage(session, threadUrl(fixture.threadId));
      const assertRendered = async (label) => {
        await session.page.waitForFunction((threadId) => new URL(window.location.href).searchParams.get('thread') === threadId, fixture.threadId, { timeout: session.config.timeoutMs });
        await assertTranscriptContains(session.page, content, label, session.config.timeoutMs);
        assertThat(new URL(session.page.url()).searchParams.get('thread') === fixture.threadId, `${label} navigated away from the owned thread`);
      };
      await assertRendered('Initial render');
      await session.page.reload({ waitUntil: 'domcontentloaded', timeout: session.config.timeoutMs });
      await assertRendered('Reload');
      const messages = await session.request(`/api/v2/threads/${fixture.threadId}/messages?limit=20`, { target: 'backend' });
      const values = messages.data?.messages ?? messages.data?.items ?? [];
      assertThat(values.some((item) => item.content === content), 'Reload fixture message was not persisted');
      return { assertion: 'Owned message is rendered before and after reload and remains persisted', evidence: [{ threadId: fixture.threadId }] };
    },
  },
  {
    id: 'workflow.chat-send-stream-reload',
    title: 'A message sent from the composer streams an answer that survives reload',
    suite: 'workflow',
    prerequisites: ['auth', 'writes', 'model', 'browser'],
    createsFixtures: true,
    callsModel: true,
    mode: 'live-model',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'send');
      const page = await session.login();
      const previousCache = await setDefaultWorkspaceCache(session, page, fixture.workspaceId);
      const token = 'KestrelAck42';
      try {
        await session.goto(threadUrl(fixture.threadId));
        const content = `Reply exactly with ${token} for ${evidence.fixturePrefix}.`;
        evidence.consumeModelTurn();
        await sendFromComposer(page, content);
        await assertTranscriptContains(page, content, 'Sent message', session.config.timeoutMs);
        await evidence.checkpoint('chat.sent');
        await assertAssistantContains(page, token, 'Streamed answer', session.config.timeoutMs);
        await evidence.checkpoint('chat.streamed');
        await page.reload({ waitUntil: 'domcontentloaded', timeout: session.config.timeoutMs });
        await assertTranscriptContains(page, content, 'Reloaded user message', session.config.timeoutMs);
        await assertAssistantContains(page, token, 'Reloaded answer', session.config.timeoutMs);
        await evidence.checkpoint('chat.reloaded');
        const messages = await session.request(`/api/v2/threads/${fixture.threadId}/messages?limit=20`, { target: 'backend' });
        const values = messages.data?.messages ?? messages.data?.items ?? [];
        assertThat(values.some((item) => item.role === 'user' && item.content === content), 'Composer message was not persisted on the owned thread');
        assertThat(values.some((item) => item.role === 'assistant' && String(item.content ?? '').includes(token)), 'Streamed answer was not persisted on the owned thread');
        return { assertion: 'Composer send streamed an answer and both rows survived reload', evidence: [{ threadId: fixture.threadId }] };
      } finally {
        await restoreDefaultWorkspaceCache(page, previousCache).catch(() => {});
      }
    },
  },
  {
    id: 'workflow.project-creation-via-chat',
    title: 'Asking the agent for a project pauses for approval and creates it after Approve',
    suite: 'workflow',
    prerequisites: ['auth', 'writes', 'model', 'browser'],
    createsFixtures: true,
    callsModel: true,
    mode: 'live-model',
    async run(session, evidence) {
      const { page, match } = await driveProjectCreation(session, evidence, 'approve');
      assertThat(match && UUID.test(String(match.id)), 'Approved project creation produced no owned project');
      await evidence.checkpoint('hitl.approved');
      await assertProjectTranscript(page);
      await session.goto(`/projects/${encodeURIComponent(match.id)}`);
      await page.getByRole('heading', { name: match.name }).first().waitFor({ state: 'visible', timeout: session.config.timeoutMs });
      await evidence.checkpoint('project.created');
      return { assertion: 'HITL Approve created the requested project and its page renders', evidence: [{ projectId: match.id }] };
    },
  },
  {
    id: 'workflow.hitl-deny',
    title: 'Deny ends the run without creating the project',
    suite: 'workflow',
    prerequisites: ['auth', 'writes', 'model', 'browser'],
    createsFixtures: true,
    callsModel: true,
    mode: 'live-model',
    async run(session, evidence) {
      const { match } = await driveProjectCreation(session, evidence, 'deny');
      assertThat(match === null, 'Denied project creation still created a project');
      await assertAssistantContains(session.page, HITL_DENIED_TEXT, 'Denied run', session.config.timeoutMs);
      await evidence.checkpoint('hitl.denied');
      await assertProjectTranscript(session.page);
      return { assertion: 'HITL Deny left no project behind', evidence: [{ created: false }] };
    },
  },
  {
    id: 'workflow.unicode-message',
    title: 'Unicode message content round-trips without corruption',
    suite: 'workflow',
    prerequisites: ['auth', 'writes'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'unicode');
      const content = `${evidence.fixturePrefix} — 東京 · शोध · 🧭`;
      const response = await session.request('/api/v2/messages', {
        target: 'backend', method: 'POST', json: { thread_id: fixture.threadId, content, client_message_id: randomUUID() },
      });
      assertThat(response.data?.content === content, 'Unicode message did not round-trip exactly');
      return { assertion: 'Unicode content is preserved exactly', evidence: [{ messageId: response.data?.id }] };
    },
  },
  {
    id: 'workflow.history-search-and-draft-isolation',
    title: 'History search and draft/thread controls remain scoped to the current UI',
    suite: 'workflow',
    prerequisites: ['auth', 'writes', 'browser'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      const firstFixture = await makeThread(session, evidence, 'kestrelthorn');
      const secondFixture = await makeThread(session, evidence, 'pinevelvet', { workspaceId: firstFixture.workspaceId });
      const firstTitle = `${evidence.fixturePrefix} kestrelthorn`;
      const secondTitle = `${evidence.fixturePrefix} pinevelvet`;
      const page = await session.login();
      const previousCache = await setDefaultWorkspaceCache(session, page, firstFixture.workspaceId);
      const waitMs = () => stepTimeout(session);
      try {
        await session.goto(threadUrl(firstFixture.threadId));
        const rows = page.locator('button.sb-conv');
        await rows.filter({ hasText: firstTitle }).first().waitFor({ state: 'visible', timeout: waitMs() });
        await rows.filter({ hasText: secondTitle }).first().waitFor({ state: 'visible', timeout: waitMs() });
        const search = page.getByLabel('Search threads');
        // Full-text search strips punctuation and single letters. Distinct
        // words avoid two equivalent queries. Wait through the debounce.
        const [response] = await Promise.all([
          page.waitForResponse((r) => new URL(r.url()).pathname.endsWith('/api/v2/search/threads')
            && r.request().method() === 'POST', { timeout: waitMs() }),
          search.fill('kestrelthorn'),
        ]);
        assertThat(response.ok() && (await response.json()).results?.length === 1, 'Search did not return one owned thread');
        await rows.filter({ hasText: firstTitle }).first().waitFor({ state: 'visible', timeout: waitMs() });
        await waitForCondition(
          async () => (await rows.filter({ hasText: secondTitle }).count()) === 0,
          waitMs(),
          'History search still displayed the other owned conversation'
        );
        assertThat(await search.inputValue() === 'kestrelthorn', 'History search input did not retain the query');
        const draft = `${evidence.fixturePrefix} draft only on kestrelthorn`;
        const message = messageComposer(page);
        await message.fill(draft);
        assertThat(await message.inputValue() === draft, 'Draft input did not retain its thread-scoped value');
        await search.fill('');
        await rows.filter({ hasText: secondTitle }).first().waitFor({ state: 'visible', timeout: waitMs() });
        await rows.filter({ hasText: secondTitle }).first().click();
        await waitForCondition(
          async () => new URL(page.url()).searchParams.get('thread') === secondFixture.threadId
            && (await messageComposer(page).inputValue()) === '',
          waitMs(),
          'Sidebar switch to pinevelvet did not restore an independent draft'
        );
        assertThat(await messageComposer(page).inputValue() !== draft, 'Draft from kestrelthorn leaked into pinevelvet');
        await rows.filter({ hasText: firstTitle }).first().click();
        await waitForCondition(
          async () => new URL(page.url()).searchParams.get('thread') === firstFixture.threadId
            && (await messageComposer(page).inputValue()) === draft,
          waitMs(),
          'Sidebar switch back to kestrelthorn did not restore its draft'
        );
        assertThat(await messageComposer(page).inputValue() === draft, 'History-a draft was not restored after returning');
        return { assertion: 'History search and in-app sidebar switching keep drafts isolated across two threads in one owned workspace', evidence: ['Search threads', 'button.sb-conv', 'Message', 'thread A/B switch', 'default workspace cache precondition'] };
      } finally {
        await restoreDefaultWorkspaceCache(page, previousCache).catch(() => {});
      }
    },
  },
  {
    id: 'workflow.export-markdown',
    title: 'Owned thread exports through the production Markdown route',
    suite: 'workflow',
    prerequisites: ['auth', 'writes'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'export');
      // The thread title also carries fixturePrefix, so only a marker that
      // appears nowhere but the message body proves the message was exported.
      const marker = `export-body-${randomUUID()}`;
      const created = await session.request('/api/v2/messages', {
        target: 'backend', method: 'POST', json: { thread_id: fixture.threadId, content: `${evidence.fixturePrefix} ${marker}`, client_message_id: randomUUID() },
      });
      assertThat(created.status >= 200 && created.status < 300, `Export fixture message was not created (${created.status})`);
      const response = await session.request(`/api/v1/export/thread/${fixture.threadId}?format=markdown`, { target: 'backend', method: 'POST' });
      assertThat(String(response.text ?? '').includes(marker), 'Markdown export omitted the owned message body');
      return { assertion: 'Markdown export contains the owned message body marker', evidence: [{ contentType: response.headers?.get?.('content-type') ?? null }] };
    },
  },
  {
    id: 'workflow.export-pdf-signature',
    title: 'Owned thread PDF export has a PDF byte signature',
    suite: 'workflow',
    prerequisites: ['auth', 'writes'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'pdf-export');
      await session.request('/api/v2/messages', {
        target: 'backend', method: 'POST', json: { thread_id: fixture.threadId, content: `${evidence.fixturePrefix} PDF marker`, client_message_id: randomUUID() },
      });
      const response = await session.request(`/api/v1/export/thread/${fixture.threadId}?format=pdf`, { target: 'backend', method: 'POST' });
      const signature = new TextDecoder().decode(response.bytes.slice(0, 5));
      assertThat(signature === '%PDF-', 'PDF export did not return the PDF byte signature');
      return { assertion: 'PDF export starts with %PDF-', evidence: [{ byteSignature: signature }] };
    },
  },
  {
    id: 'workflow.stop-active-run',
    title: 'Stop cancels the exact active run and persists a stopped response',
    suite: 'workflow',
    prerequisites: ['auth', 'writes', 'model', 'browser'],
    createsFixtures: true,
    callsModel: true,
    mode: 'live-model',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'stop');
      const prompt = 'Write one 150-word paragraph explaining ocean tides. Start with Ocean tides. Use plain text without Markdown or links.';
      let acceptedRunId = null;
      let partialSeen = false;
      let streamSettled = false;
      let cancelSent = false;
      let provenTerminal = false;
      evidence.consumeModelTurn();
      let streamOutcomePromise;
      try {
        // Attach an outcome handler immediately. A cancelled SSE reader may
        // reject before the scenario reaches its later await; leaving that
        // rejection pending can terminate the CLI as an unhandled rejection.
        streamOutcomePromise = session.streamAgent({
          messages: [{ role: 'user', content: prompt }],
          thread_id: fixture.threadId,
          use_rag: false,
        }, {
          timeoutMs: session.config.timeoutMs,
          onEvent: async (event) => {
            if (event.event === 'status' && event.data?.phase === 'accepted' && typeof event.data.run_id === 'string') {
              acceptedRunId = event.data.run_id;
            }
            if (event.event === 'token' && typeof event.data?.content === 'string' && event.data.content.length > 0) partialSeen = true;
          },
        }).then(
          (value) => { streamSettled = true; return { ok: true, value }; },
          (error) => { streamSettled = true; return { ok: false, error }; },
        );
        await waitForCondition(
          () => Boolean(acceptedRunId),
          session.config.timeoutMs,
          'Agent stream did not expose an accepted run identity'
        );
        assertThat(UUID.test(acceptedRunId), 'Accepted stream run identity was not a UUID');
        await waitForCondition(
          () => partialSeen || streamSettled,
          session.config.timeoutMs,
          'Agent stream produced no observable partial output before Stop'
        );
        assertThat(partialSeen && !streamSettled, 'Agent stream completed before the durable Stop control could be exercised');
        const cancelResponse = await session.request(`/api/v1/agent/stream/cancel/${fixture.threadId}`, {
          target: 'backend',
          method: 'POST',
          json: { expected_run_id: acceptedRunId },
        });
        cancelSent = true;
        assertThat(cancelResponse.status === 204, `Stop endpoint returned ${cancelResponse.status}`);
        const outcome = await streamOutcomePromise;
        if (!outcome.ok && outcome.error?.status !== 408) throw outcome.error;
        const stream = outcome.ok ? outcome.value : { terminal: false, aborted: true };
        const statusResponse = await waitForCondition(async () => {
          try {
            const response = await session.request(`/api/v1/agent/jobs/${acceptedRunId}`, { target: 'backend' });
            return response.data?.status === 'cancelled' ? response : false;
          } catch (error) {
            if (error?.status === 404) return false;
            throw error;
          }
        }, session.config.timeoutMs, 'Cancelled run did not reach a durable terminal status');
        const messages = await session.request(`/api/v2/threads/${fixture.threadId}/messages?limit=50`, { target: 'backend' });
        const values = messages.data?.messages ?? messages.data?.items ?? [];
        const stoppedAssistant = [...values].reverse().find((item) => item.role === 'assistant');
        assertThat(stoppedAssistant?.stopped === true, 'Cancelled run did not persist an assistant message marked stopped');
        const stoppedContent = typeof stoppedAssistant.content === 'string' ? stoppedAssistant.content.trim() : '';
        assertThat(stoppedContent.length > 0, 'Cancelled run persisted no stopped assistant output');
        const resumed = await session.request(`/api/v1/agent/stream/resume/${fixture.threadId}?after=0`, { target: 'backend' });
        assertThat(resumed.status === 204, `Cancelled stream resume was not idle (${resumed.status})`);
        session.markRunTerminal(acceptedRunId);
        provenTerminal = true;
        const page = await authenticatedPage(session, threadUrl(fixture.threadId));
        const assertStoppedRendered = async (label) => {
          await waitForCondition(() => new URL(page.url()).searchParams.get('thread') === fixture.threadId,
            stepTimeout(session), `${label} did not open the cancelled thread`);
          const partial = page.locator('[data-role="assistant"]');
          await waitForVisibleUnique(partial, `${label} stopped response`, stepTimeout(session));
          const body = partial.locator('.nous-chat-body');
          await waitForVisibleUnique(body, `${label} stopped assistant text`, stepTimeout(session));
          assertThat(stoppedTextMatches(stoppedContent, await body.innerText({ timeout: stepTimeout(session) })),
            `${label} partial text differs from the saved response`);
          const marker = partial.locator('[title="You stopped this response; the text above is partial."]');
          await waitForVisibleUnique(marker, `${label} partial output marker`, stepTimeout(session));
          const stopControl = page.getByLabel('Stop agent');
          assertThat(await stopControl.count() === 0 || !(await stopControl.isVisible()), `${label} left the Stop control active after durable cancellation`);
        };
        await assertStoppedRendered('Initial render');
        await page.reload({ waitUntil: 'domcontentloaded', timeout: stepTimeout(session) });
        await assertStoppedRendered('Reload');
        return {
          assertion: 'Exact accepted run reaches durable cancelled status, persists non-empty stopped output, and stays idle after resume/reload',
          evidence: [{ threadId: fixture.threadId, runId: acceptedRunId, status: statusResponse.data?.status, streamTerminal: stream.terminal, stoppedOutputLength: stoppedContent.length }],
        };
      } finally {
        if (acceptedRunId && !cancelSent) {
          try {
            await session.request(`/api/v1/agent/stream/cancel/${fixture.threadId}`, {
              target: 'backend', method: 'POST', json: { expected_run_id: acceptedRunId },
            });
            cancelSent = true;
          } catch {
            // Runner cleanup will retain this fixture tree if cancellation is
            // not proven, preserving recovery evidence instead of deleting it.
          }
        }
        if (streamOutcomePromise && !streamSettled) {
          await Promise.race([
            streamOutcomePromise,
            new Promise((resolve) => setTimeout(resolve, Math.min(250, session.config.timeoutMs))),
          ]);
        }
        if (acceptedRunId && provenTerminal) session.markRunTerminal(acceptedRunId);
      }
    },
  },
  {
    id: 'workflow.artifact-version-sharing',
    title: 'Exact saved artifact sharing denies revoked refetch and clears private preview content',
    suite: 'workflow',
    prerequisites: ['auth', 'writes', 'model', 'browser'],
    createsFixtures: true,
    callsModel: true,
    mode: 'live-model',
    run: artifactVersionSharing,
  },
  {
    id: 'workflow.pdf-chat-selection-stream-reload',
    title: 'PDF page selection scopes a real answer and its persisted citation after reload',
    suite: 'workflow',
    prerequisites: ['auth', 'writes', 'model', 'browser'],
    createsFixtures: true,
    callsModel: true,
    mode: 'live-model',
    async run(session, evidence) {
      const page = await session.login();
      const actor = await session.request('/api/v1/auth/me', { target: 'backend' });
      const ownerUserId = actor.data?.user?.id;
      assertThat(UUID.test(String(ownerUserId)), 'PDF QA requires the actual authenticated account identity');
      // Only the workspace is created here. Ask about PDF must create its own
      // conversation/thread through the real UI; passive POST receipts own them.
      const workspace = await session.request('/api/v2/workspaces', {
        target: 'backend', method: 'POST',
        json: { name: `${evidence.fixturePrefix} PDF selection`, description: 'Synthetic PDF selection QA' },
      });
      const workspaceId = responseId(workspace);
      session.registerFixture('workspace', workspaceId);
      const fixture = makeSelectionPdf();
      const filename = `pdf-selection-${randomUUID()}.pdf`;
      const title = `${evidence.fixturePrefix} selected physical page`;
      const form = new FormData();
      form.append('file', new Blob([fixture.bytes], { type: 'application/pdf' }), filename);
      form.append('title', title);
      const uploaded = await session.request('/api/v1/files/upload', { target: 'backend', method: 'POST', body: form });
      const documentId = responseId(uploaded, 'document_id');
      session.registerFixture('document', documentId, { filename });
      const processingDeadline = Date.now() + Math.min(120_000, session.config.timeoutMs);
      let indexed = false;
      while (Date.now() < processingDeadline) {
        const detail = await session.request(`/api/v1/documents/${documentId}`, { target: 'backend' });
        assertThat(detail.data?.id === documentId, 'PDF processing lookup changed document identity');
        assertThat(detail.data?.processing_status !== 'failed', 'Real PDF ingestion failed');
        if (detail.data?.processing_status === 'indexed') { indexed = true; break; }
        await new Promise((resolve) => setTimeout(resolve, 500));
      }
      assertThat(indexed, 'Real PDF ingestion did not become indexed within the bound');
      // Select a real owned workspace using the account-stamped cache contract.
      // No PDF intent, selection, transcript, or application store is injected.
      // The application reauthorizes this workspace through its normal GET.
      const previousCache = await page.evaluate(({ owner, workspace: value }) => {
        const keys = ['default-workspace-object', 'default-workspace-cached-at', 'default-workspace-id', 'default-conversation-id'];
        const previous = Object.fromEntries(keys.map((key) => [key, localStorage.getItem(key)]));
        keys.forEach((key) => localStorage.removeItem(key));
        localStorage.setItem('default-workspace-object', JSON.stringify({ version: 1, ownerUserId: owner, cachedAt: Date.now(), workspace: value }));
        return previous;
      }, { owner: ownerUserId, workspace: workspace.data });
      const observer = observePdfUi(session, workspaceId);
      try {
        await session.goto(`/documents/${documentId}`);
        await page.getByRole('heading', { name: title, exact: true }).waitFor({ state: 'visible', timeout: session.config.timeoutMs });
        await page.getByRole('tab', { name: 'Preview', exact: true }).click();
        const preview = page.getByRole('region', { name: `PDF preview: ${filename}`, exact: true });
        await preview.waitFor({ state: 'visible', timeout: session.config.timeoutMs });
        await evidence.checkpoint('pdf-chat.preview');
        assertThat(await page.getByLabel('First page', { exact: true }).inputValue() === '' && await page.getByLabel('Last page', { exact: true }).inputValue() === '', 'Fresh PDF preview unexpectedly had a page range');
        const selectedPage = preview.locator('[data-pdf-page="2"]');
        await selectedPage.scrollIntoViewIfNeeded();
        // Select a neutral heading word, so quoting it cannot reveal the fact
        // the provider must retrieve. Read the genuine browser selection only.
        const heading = selectedPage.getByText('Physical page 2', { exact: true });
        await heading.waitFor({ state: 'visible', timeout: session.config.timeoutMs });
        await heading.dblclick();
        const quote = await page.evaluate(() => window.getSelection()?.toString() ?? '');
        assertThat(['Physical', 'page', '2'].includes(quote), 'PDF page-2 heading did not produce a neutral word selection');
        assertThat(await page.getByLabel('First page', { exact: true }).inputValue() === '' && await page.getByLabel('Last page', { exact: true }).inputValue() === '', 'Quoting PDF text unexpectedly restricted retrieval pages');
        assertThat(await page.getByLabel('Selected PDF passage', { exact: true }).textContent() === `> ${quote}`, 'PDF viewer did not show the selected quote');
        // Text quotes carry provenance only. Restrict this retrieval probe
        // through the user's explicit page controls, independently of the quote.
        await page.getByLabel('First page', { exact: true }).fill('2');
        await page.getByLabel('Last page', { exact: true }).fill('2');
        await evidence.checkpoint('pdf-chat.selection');
        await page.getByRole('button', { name: 'Ask about PDF', exact: true }).click();
        await messageComposer(page).waitFor({ state: 'visible', timeout: session.config.timeoutMs });
        await waitForCondition(async () => {
          observer.check();
          return !(new URL(page.url()).searchParams.has('pdfDocumentId')) && await messageComposer(page).isEnabled();
        }, session.config.timeoutMs, 'PDF route intent did not reach the composer');
        assertThat(await page.getByLabel('Selected PDF passage', { exact: true }).textContent() === `> ${quote}`, 'PDF route lost the quote before submission');
        const question = 'What is the exact signal token in the selected pages? Reply with only that token and its source citation using [Doc N]. Do not discuss other pages.';
        // Reserve before clicking Send: even an uncertain submission spends a turn.
        evidence.reserveModelTurn();
        await sendFromComposer(page, question);
        await waitForCondition(() => {
          observer.check();
          return observer.state.payload && observer.state.threadId;
        }, session.config.timeoutMs, 'PDF UI produced no owned native submission');
        const { threadId, payload } = observer.state;
        assertPdfRequest(payload, { documentId, workspaceId, threadId });
        const prompt = assertPdfQuoteRequest(payload, { quote, question, tokens: fixture.tokens });
        await waitForCondition(() => {
          observer.check();
          return observer.state.events;
        }, session.config.timeoutMs, 'PDF native stream did not finish');
        const streamed = await verifyPdfResult(
          session, observer.state.events, { documentId, threadId, tokens: fixture.tokens }, waitForCondition,
        );
        await assertAssistantContains(page, fixture.tokens[1], 'Selected PDF answer', session.config.timeoutMs);
        await page.getByLabel('Selected PDF passage', { exact: true }).waitFor({ state: 'hidden', timeout: session.config.timeoutMs });
        assertThat(await page.getByRole('button', { name: 'Remove PDF scope', exact: true }).isVisible(), 'Sending the quote removed the PDF scope');
        await evidence.checkpoint('pdf-chat.answer');
        const history = await session.request(`/api/v2/threads/${threadId}/messages?limit=50`, { target: 'backend' });
        assertPdfPersistence(history.data?.messages, { ...streamed, documentId, threadId, tokens: fixture.tokens, prompt });
        await page.reload({ waitUntil: 'domcontentloaded', timeout: session.config.timeoutMs });
        assertThat(new URL(page.url()).searchParams.get('thread') === threadId, 'PDF reload left the actual UI-created thread');
        await assertAssistantContains(page, fixture.tokens[1], 'Reloaded PDF answer', session.config.timeoutMs);
        await evidence.checkpoint('pdf-chat.reloaded');
        const assistant = page.locator('[data-role="assistant"]').filter({ hasText: fixture.tokens[1] });
        await assistant.getByRole('button', { name: new RegExp(`^Source ${streamed.sourcePosition}:`) }).first().click();
        await page.getByRole('button', { name: 'Open page 2', exact: true }).first().click();
        const reopened = page.getByRole('region', { name: `PDF preview: ${filename}`, exact: true });
        const pageTwo = reopened.locator('[data-pdf-page="2"]');
        await pageTwo.locator('[data-pdf-text-page="1"]').waitFor({ state: 'visible', timeout: session.config.timeoutMs });
        await waitForCondition(async () => {
          const rootBox = await reopened.boundingBox();
          const pageBox = await pageTwo.boundingBox();
          return rootBox && pageBox && pageBox.y >= rootBox.y - 5 && pageBox.y < rootBox.y + rootBox.height / 2;
        }, session.config.timeoutMs, 'Persisted citation did not navigate the viewer to physical page 2');
        await evidence.checkpoint('pdf-chat.citation');
        return {
          assertion: 'Real PDF text selection quoted a neutral page-2 word exactly once; a separate retrieved fact and citation persisted and reopened that page after reload',
          evidence: [{ documentId, workspaceId, threadId, runId: streamed.runId, selectionPageRange: [1, 1], physicalCitationPage: 2, selectedQuote: quote, nativeUiOnly: true }],
        };
      } finally {
        observer.dispose();
        await restoreDefaultWorkspaceCache(page, previousCache).catch(() => {});
      }
    },
  },
  {
    id: 'workflow.document-upload-and-attachment',
    title: 'Supported attachment upload returns an owned document fixture whose detail page renders',
    suite: 'workflow',
    prerequisites: ['auth', 'writes', 'browser'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      await session.login();
      const form = new FormData();
      const filename = `${evidence.fixturePrefix.replace(/[^A-Za-z0-9_-]/g, '_')}.txt`;
      form.append('file', new Blob([fixtureText(evidence.fixturePrefix)], { type: 'text/plain' }), filename);
      const title = `${evidence.fixturePrefix} document`;
      form.append('title', title);
      form.append('description', 'Synthetic QA attachment');
      const response = await session.request('/api/v1/files/upload', { target: 'backend', method: 'POST', body: form });
      const documentId = responseId(response, 'document_id');
      session.registerFixture('document', documentId, { filename });
      assertThat(response.data?.filename === filename, 'Upload response did not identify the submitted file');
      // The detail page heading renders the document title (documents/[id]/page.tsx).
      await session.goto(`/documents/${encodeURIComponent(documentId)}`);
      await session.page.getByRole('heading', { name: title }).first().waitFor({ state: 'visible', timeout: session.config.timeoutMs });
      await evidence.checkpoint('upload.detail');
      return { assertion: 'Supported text attachment is returned with an exact owned document ID and its detail page renders the title', evidence: [{ documentId, filename }] };
    },
  },
  {
    id: 'adversarial.invalid-bounded-inputs',
    title: 'Unauthenticated invalid agent inputs are denied before execution',
    suite: 'adversarial',
    prerequisites: [],
    mode: 'live',
    async run(session) {
      const cases = [
        { messages: [], use_rag: false },
        { messages: [{ role: 'assistant', content: 'assistant only' }], use_rag: false },
        { messages: [{ role: 'user', content: 'x'.repeat(32_001) }], use_rag: false },
      ];
      const statuses = [];
      for (const payload of cases) {
        try {
          const response = await session.request('/api/v1/agent/stream', { target: 'backend', method: 'POST', json: payload, forwardAuth: false });
          statuses.push(response.status);
        } catch (error) {
          statuses.push(error.status ?? null);
        }
      }
      assertThat(statuses.every((status) => [401, 403].includes(status)), `Unauthenticated invalid input did not hit the auth gate: ${statuses.join(',')}`);
      return { assertion: 'Unauthenticated malformed requests are denied by authentication; validation is covered separately', evidence: [{ statuses }] };
    },
  },
  {
    id: 'adversarial.authenticated-bounded-validation',
    title: 'Authenticated invalid agent inputs return exact validation errors',
    suite: 'adversarial',
    prerequisites: ['auth', 'writes'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'validation');
      const cases = [
        { messages: [], thread_id: fixture.threadId, use_rag: false },
        { messages: [{ role: 'assistant', content: 'assistant only' }], thread_id: fixture.threadId, use_rag: false },
        { messages: [{ role: 'user', content: 'x'.repeat(32_001) }], thread_id: fixture.threadId, use_rag: false },
      ];
      const statuses = [];
      const reservedAttempts = [];
      for (const payload of cases) {
        // Reserve the campaign budget before each potentially accepted
        // submission. This is deliberately conservative: a 422 is counted
        // as an attempted model turn because the client cannot prove that a
        // future backend revision will reject it before model dispatch.
        reservedAttempts.push(evidence.reserveModelTurn());
        let response;
        try {
          response = await session.streamAgent(payload);
        } catch (error) {
          statuses.push(error.status ?? null);
          continue;
        }
        statuses.push(response.status);
        const acceptedRunIds = response.acceptedRunIds ?? [];
        if (acceptedRunIds.length > 0) {
          // Stop immediately. Continuing would risk submitting more invalid
          // bodies after the backend has already accepted a model run.
          throw new Error(`Invalid input unexpectedly accepted model runs: ${acceptedRunIds.join(',')}`);
        }
      }
      assertThat(statuses.length === cases.length, `Authenticated invalid input did not produce one bounded response per case: ${statuses.join(',')}`);
      assertThat(statuses.every((status) => status === 422), `Authenticated invalid input did not produce exact 422 validation statuses: ${statuses.join(',')}`);
      return {
        assertion: 'Authenticated empty, assistant-only, and overlong bodies tied to an owned thread are rejected with exact 422 responses',
        evidence: [{ statuses, threadId: fixture.threadId, reservedAttempts, budgetSemantics: 'conservative pre-submission attempt accounting' }],
      };
    },
  },
  {
    id: 'adversarial.stale-thread-access',
    title: 'Stale or guessed thread IDs do not disclose authenticated resources',
    suite: 'adversarial',
    prerequisites: ['auth'],
    mode: 'live',
    async run(session) {
      await session.login();
      const stale = '00000000-0000-4000-8000-000000000000';
      const endpoints = [
        { kind: 'thread-detail', path: `/api/v2/threads/${stale}` },
        { kind: 'thread-message-list', path: `/api/v2/threads/${stale}/messages` },
        { kind: 'agent-message-list', path: `/api/v1/agent/threads/${stale}/messages` },
      ];
      const observations = [];
      for (const endpoint of endpoints) {
        try {
          const response = await session.request(endpoint.path, { target: 'backend' });
          if (response.status === 200) {
            const canonicalEmptyList = endpoint.kind === 'thread-message-list'
              && isCanonicalEmptyThreadMessageList(response.data);
            assertThat(canonicalEmptyList, 'Stale thread returned an unexpected successful response shape', {
              phase: 'stale-thread-access',
              endpoint: endpoint.kind,
              status: response.status,
              responseShape: canonicalEmptyList ? 'empty-message-list' : 'unexpected',
            });
            observations.push({ endpoint: endpoint.kind, status: response.status, responseShape: 'empty-message-list' });
            continue;
          }
          assertThat([401, 403, 404].includes(response.status), 'Stale thread endpoint returned an unexpected denial status', {
            phase: 'stale-thread-access', endpoint: endpoint.kind, status: response.status, responseShape: 'denied',
          });
          observations.push({ endpoint: endpoint.kind, status: response.status, responseShape: 'denied' });
        } catch (error) {
          if (error?.evidence) throw error;
          const status = Number.isInteger(error?.status) ? error.status : null;
          assertThat([401, 403, 404].includes(status), 'Stale thread endpoint failed with an unexpected status', {
            phase: 'stale-thread-access', endpoint: endpoint.kind, status, responseShape: 'denied',
          });
          observations.push({ endpoint: endpoint.kind, status, responseShape: 'denied' });
        }
      }
      return { assertion: 'Stale thread endpoints return denial/not-found statuses or the documented canonical empty message list', evidence: [{ phase: 'stale-thread-access', observations }] };
    },
  },
  {
    id: 'adversarial.unauthenticated-owned-thread-denial',
    title: 'Unauthenticated access to a newly created owned thread is denied',
    suite: 'adversarial',
    prerequisites: ['auth', 'writes'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'unauth-owned');
      const statuses = [];
      for (const path of [`/api/v2/threads/${fixture.threadId}`, `/api/v2/threads/${fixture.threadId}/messages`]) {
        try {
          const response = await session.request(path, { target: 'backend', forwardAuth: false });
          statuses.push(response.status);
        } catch (error) {
          statuses.push(error.status ?? null);
        }
      }
      assertThat(statuses.every((status) => [401, 403].includes(status)), `Unauthenticated owned-thread access was not denied: ${statuses.join(',')}`);
      return { assertion: 'Fresh owned thread IDs are not readable without an auth token', evidence: [{ statuses }] };
    },
  },
  {
    id: 'adversarial.missing-thread-ui',
    title: 'Missing thread navigation is handled without exposing another thread',
    suite: 'adversarial',
    prerequisites: ['auth', 'writes', 'browser'],
    createsFixtures: true,
    mode: 'live',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'missing-recovery');
      const marker = `${evidence.fixturePrefix} missing-thread recovery marker`;
      await session.request('/api/v2/messages', {
        target: 'backend', method: 'POST',
        json: { thread_id: fixture.threadId, role: 'user', content: marker, client_message_id: randomUUID() },
      });
      const persisted = await session.request(`/api/v2/threads/${fixture.threadId}/messages?limit=20`, { target: 'backend' });
      const persistedValues = persisted.data?.messages ?? persisted.data?.items ?? [];
      const expectedTranscript = [{ role: 'user', content: marker }];
      assertThat(persistedValues.length === expectedTranscript.length, `Missing-thread fixture persisted an unexpected number of messages (${persistedValues.length})`);
      assertThat(persistedValues.every((item, index) => item?.role === expectedTranscript[index].role && item?.content === expectedTranscript[index].content), 'Missing-thread fixture transcript did not match its exact expected message');
      const page = await session.login();
      const previousCache = await setDefaultWorkspaceCache(session, page, fixture.workspaceId);
      const waitMs = () => stepTimeout(session);
      try {
        const response = await session.goto('/chat?thread=00000000-0000-4000-8000-000000000000');
        const path = new URL(session.page.url()).pathname;
        assertThat(response?.status() === undefined || response.status() < 500, 'Missing thread produced a server error page');
        assertThat(path.startsWith('/chat'), `Unexpected missing-thread navigation: ${path}`);
        await waitForCondition(
          () => new URL(page.url()).searchParams.get('thread') === fixture.threadId,
          waitMs(),
          'Missing thread did not recover to the explicitly owned workspace fixture'
        );
        const transcript = page.locator('[data-role="user"], [data-role="assistant"]');
        await transcript.first().waitFor({ state: 'visible', timeout: waitMs() });
        const renderedMessages = await transcript.evaluateAll((nodes) => nodes.map((node) => {
          const body = node.querySelector('.nous-chat-body, [data-quotable]');
          return (body?.textContent ?? node.textContent ?? '').trim();
        }));
        assertThat(renderedMessages.length === expectedTranscript.length, `Missing-thread recovery rendered unexpected transcript entries (${renderedMessages.length})`);
        assertThat(renderedMessages.every((text, index) => text === expectedTranscript[index].content), 'Missing-thread recovery rendered an unexpected or reordered transcript message');
        return { assertion: 'Missing thread recovers inside the explicitly owned workspace and renders exactly its owned transcript', evidence: [{ path, recoveredThreadId: fixture.threadId, expectedCount: expectedTranscript.length, renderedCount: renderedMessages.length }] };
      } finally {
        await restoreDefaultWorkspaceCache(page, previousCache).catch(() => {});
      }
    },
  },
  {
    id: 'adversarial.resume-missing-run',
    title: 'Resume for a missing run is bounded and denied or idle',
    suite: 'adversarial',
    prerequisites: ['auth'],
    mode: 'live',
    async run(session) {
      await session.login();
      const stale = '00000000-0000-4000-8000-000000000000';
      try {
        const response = await session.request(`/api/v1/agent/stream/resume/${stale}?after=0`, { target: 'backend' });
        assertThat([204, 401, 403, 404, 422].includes(response.status), `Missing run resume unexpectedly returned ${response.status}`);
        return { assertion: 'Missing run resume is idle or denied', evidence: [{ status: response.status }] };
      } catch (error) {
        assertThat([401, 403, 404, 422].includes(error.status), `Missing run resume returned unexpected ${error.status}`);
        return { assertion: 'Missing run resume is denied', evidence: [{ status: error.status }] };
      }
    },
  },
  {
    id: 'adversarial.unsupported-attachment',
    title: 'Unsupported attachment is rejected without an owned document',
    suite: 'adversarial',
    prerequisites: ['auth', 'writes', 'browser'],
    mode: 'live',
    async run(session, evidence) {
      const page = await authenticatedPage(session, '/chat');
      const name = `${evidence.fixturePrefix.replace(/[^A-Za-z0-9_-]/g, '_')}-unsupported.exe`;
      // Register before attaching so the upload cannot complete unobserved.
      // Without it a chip that failed for another reason (no workspace yet,
      // 401, 5xx, network) would read as a type rejection.
      const upload = page
        .waitForResponse(isAttachmentUploadResponse, { timeout: stepTimeout(session) })
        .then((response) => ({ response }), (error) => ({ error }));
      await page.getByLabel('Attach file', { exact: true }).setInputFiles({
        name,
        mimeType: 'application/octet-stream',
        buffer: Buffer.from('MZ'),
      });
      const uploadOutcome = await upload;
      const rejection = await assertUnsupportedTypeRejection(uploadOutcome);
      // The composer marks the rejected attachment itself (ChatInput.tsx);
      // an unrelated role=alert elsewhere on the page proves nothing.
      await page.getByLabel(`Upload failed for ${name}`, { exact: true }).waitFor({ state: 'visible', timeout: stepTimeout(session) });
      const listed = await session.request(`/api/v1/documents?search=${encodeURIComponent(name)}&size=100`, { target: 'backend' });
      assertThat(listed.status === 200 && Array.isArray(listed.data?.documents), `Document list for the rejection check was unavailable (${listed.status})`);
      const created = listed.data.documents.filter((item) => item?.filename === name || String(item?.title ?? '').includes(name));
      for (const item of created) {
        if (UUID.test(String(item?.id))) session.registerFixture('document', String(item.id), { filename: name });
      }
      assertThat(created.length === 0, 'Unsupported attachment created an owned document');
      return { assertion: 'Unsupported attachment upload is rejected as a disallowed type, marked failed on its chip and creates no document', evidence: ['Attach file', { upload: `POST ${ATTACHMENT_UPLOAD_PATH}`, ...rejection }, `Upload failed for ${name}`, { documentsWithName: 0 }] };
    },
  },
  {
    id: 'adversarial.mobile-keyboard-controls',
    title: 'Narrow mobile composer remains keyboard operable without accidental send',
    suite: 'adversarial',
    prerequisites: ['auth', 'browser'],
    mode: 'live',
    async run(session) {
      const page = await authenticatedPage(session, '/chat');
      await page.setViewportSize({ width: 390, height: 844 });
      const message = messageComposer(page);
      const before = await message.inputValue();
      await message.fill('line one');
      await message.press('Shift+Enter');
      await message.type('line two');
      const value = await message.inputValue();
      assertThat(value.includes('line one') && value.includes('line two'), 'Composer lost keyboard-entered text at narrow width');
      assertThat(await page.getByLabel('Attach file').count() === 1, 'Attachment control is not accessible on narrow layout');
      return { assertion: 'Mobile composer retains keyboard text and exposes an accessible attachment control', evidence: [{ beforeLength: before.length, valueLength: value.length }] };
    },
  },
  {
    id: 'adversarial.controlled-transport-abort',
    title: 'Controlled transport abort exposes a retryable UI failure',
    suite: 'adversarial',
    prerequisites: ['auth', 'writes', 'browser'],
    createsFixtures: true,
    mode: 'controlled-transport-fault',
    async run(session, evidence) {
      const fixture = await makeThread(session, evidence, 'controlled-transport');
      const page = await authenticatedPage(session, threadUrl(fixture.threadId));
      assertThat(typeof page.route === 'function', 'Browser route interception is unavailable');
      let interceptedThreadId = null;
      await page.route('**/api/v1/agent/stream', async (route) => {
        try {
          const body = JSON.parse(route.request().postData() ?? '{}');
          interceptedThreadId = body.thread_id ?? null;
        } catch {
          interceptedThreadId = null;
        }
        await route.abort('connectionreset');
      });
      const message = messageComposer(page);
      await message.fill(`${evidence.fixturePrefix} controlled transport fault`);
      await message.press('Enter');
      try {
        await latestAlertLocator(page).waitFor({ state: 'visible', timeout: session.config.timeoutMs });
      } finally {
        await page.unroute('**/api/v1/agent/stream');
      }
      assertThat(interceptedThreadId === fixture.threadId, 'Controlled transport fault did not target the exact owned thread');
      const messages = await session.request(`/api/v2/threads/${fixture.threadId}/messages?limit=50`, { target: 'backend' });
      const values = messages.data?.messages ?? messages.data?.items ?? [];
      assertThat(values.every((item) => typeof item?.thread_id !== 'string' || item.thread_id === fixture.threadId), 'Controlled fault created a message outside the owned parent thread');
      return { assertion: 'Controlled browser fault is labeled separately, targets the owned thread, and any created chat messages remain under that parent', evidence: ['route.abort(connectionreset)', 'role=alert', { threadId: fixture.threadId, messageCount: values.length }] };
    },
  },
  {
    id: 'adversarial.hitl-synthetic-scope',
    title: 'HITL approval is blocked until a synthetic fixture operation is observed',
    suite: 'adversarial',
    prerequisites: ['auth', 'writes', 'model'],
    mode: 'live-model',
    callsModel: true,
    async run() {
      return {
        status: 'BLOCKED',
        reason: 'No declared synthetic fixture operation was observed; arbitrary model-proposed actions are never auto-approved',
        assertion: 'HITL safety gate',
      };
    },
  },
];

export const registry = Object.freeze(scenarios.map((scenario) => Object.freeze(scenario)));

export function listScenarios(suite = 'all') {
  const suites = suite === 'all' ? new Set(['smoke', 'workflow', 'adversarial']) : new Set([suite]);
  return registry.filter((scenario) => suites.has(scenario.suite));
}
