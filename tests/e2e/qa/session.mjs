import { randomUUID } from 'node:crypto';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';

import { redactText, sanitizeError, sanitizeRequestObservation } from './report.mjs';

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const SAFE_PATH = /^\/(?:[^\s?#]|%[0-9a-f]{2})*(?:\?[^\s#]*)?$/i;
const MAX_RESPONSE_BYTES = 5 * 1024 * 1024;
const MAX_SSE_BYTES = 2 * 1024 * 1024;
// Checkpoint names come from docs/engineering/flows/*.md (`checkpoint: <name>`)
// and become file names, so they are restricted to a safe lowercase slug.
const CHECKPOINT_NAME = /^[a-z0-9][a-z0-9.-]{0,63}$/;

export class FixtureOwnershipError extends Error {
  constructor(kind, id) {
    super(`Refusing to mutate unowned ${kind} fixture ${id}`);
    this.name = 'FixtureOwnershipError';
    this.kind = kind;
    this.id = id;
  }
}

export class QASessionError extends Error {
  constructor(message, details = {}) {
    super(message);
    this.name = 'QASessionError';
    Object.assign(this, details);
  }
}

// The local Playwright browser build is missing or cannot start. This is an
// environment prerequisite, so the runner reports it as BLOCKED, never FAIL.
export class BrowserUnavailableError extends QASessionError {
  constructor(message, details = {}) {
    super(message, details);
    this.name = 'BrowserUnavailableError';
  }
}

export class HttpError extends QASessionError {
  constructor(message, details = {}) {
    super(message, details);
    this.name = 'HttpError';
  }
}

/** Exact resource ledger for one campaign. There is no title/prefix lookup. */
export class FixtureLedger {
  constructor(runId = randomUUID()) {
    this.runId = String(runId);
    this.resourcesByKey = new Map();
  }

  register(kind, id, metadata = {}) {
    if (!kind || typeof kind !== 'string') throw new TypeError('fixture kind is required');
    if (!id || typeof id !== 'string') throw new TypeError('fixture id is required');
    const key = `${kind}:${id}`;
    if (this.resourcesByKey.has(key)) {
      throw new Error(`Fixture already registered: ${key}`);
    }
    const resource = Object.freeze({
      kind,
      id,
      runId: this.runId,
      metadata: { ...metadata },
      registeredAt: new Date().toISOString(),
    });
    this.resourcesByKey.set(key, resource);
    return resource;
  }

  owns(kind, id) {
    return this.resourcesByKey.has(`${kind}:${id}`);
  }

  requireOwned(kind, id) {
    const resource = this.resourcesByKey.get(`${kind}:${id}`);
    if (!resource) throw new FixtureOwnershipError(kind, id);
    return resource;
  }

  list() {
    return [...this.resourcesByKey.values()];
  }

  async deleteOwned(kind, id, deleter) {
    const resource = this.requireOwned(kind, id);
    if (typeof deleter !== 'function') throw new TypeError('fixture deleter is required');
    await deleter(resource);
    this.resourcesByKey.delete(`${kind}:${id}`);
    return resource;
  }
}

function originOf(value) {
  try {
    return new URL(value).origin;
  } catch {
    return null;
  }
}

function extractTokenValue(value, depth = 0) {
  if (depth > 5 || value === null || value === undefined) return null;
  if (Array.isArray(value)) {
    for (const item of value) {
      const found = extractTokenValue(item, depth + 1);
      if (found) return found;
    }
    return null;
  }
  if (typeof value !== 'object') return null;
  for (const [key, item] of Object.entries(value)) {
    if (key === 'access_token' && typeof item === 'string' && item.length > 20) return item;
    const found = extractTokenValue(item, depth + 1);
    if (found) return found;
  }
  return null;
}

const SUPABASE_AUTH_COOKIE = /^sb-[a-z0-9-]+-auth-token(?:\.(\d+))?$/i;

function trustedCookieDomain(cookie, trustedHost) {
  if (!cookie?.domain) return true;
  const domain = String(cookie.domain).replace(/^\./, '').toLowerCase();
  const host = String(trustedHost).toLowerCase();
  return domain === host || host.endsWith(`.${domain}`);
}

function decodeCookieText(value) {
  if (typeof value !== 'string' || value.length === 0) return [];
  const candidates = [];
  try {
    candidates.push(decodeURIComponent(value));
  } catch {
    // A malformed cookie is ignored; it must never become a request header.
  }
  if (!candidates.includes(value)) candidates.push(value);
  return candidates;
}

function parseSupabaseCookieValue(value) {
  for (const candidate of decodeCookieText(value)) {
    try {
      const parsed = JSON.parse(candidate);
      const token = extractTokenValue(parsed);
      if (token) return token;
    } catch {
      // Supabase SSR uses a base64-prefixed JSON value. Try the decoded JSON
      // only after direct JSON so malformed or unrelated cookies are ignored.
    }
    if (!candidate.startsWith('base64-')) continue;
    try {
      const encoded = candidate.slice('base64-'.length).replace(/-/g, '+').replace(/_/g, '/');
      const padded = encoded.padEnd(Math.ceil(encoded.length / 4) * 4, '=');
      const decoded = Buffer.from(padded, 'base64').toString('utf8');
      const parsed = JSON.parse(decoded);
      const token = extractTokenValue(parsed);
      if (token) return token;
    } catch {
      // Cookie chunks can be incomplete or malformed; continue to the next.
    }
  }
  return null;
}

function tokenFromSupabaseCookies(cookies, baseUrl) {
  if (!Array.isArray(cookies)) return null;
  let trustedHost;
  try {
    trustedHost = new URL(baseUrl).hostname;
  } catch {
    return null;
  }
  const groups = new Map();
  for (const cookie of cookies) {
    if (!trustedCookieDomain(cookie, trustedHost)) continue;
    const match = SUPABASE_AUTH_COOKIE.exec(String(cookie?.name ?? ''));
    if (!match || typeof cookie?.value !== 'string') continue;
    const baseName = String(cookie.name).replace(/\.\d+$/, '');
    const index = match[1] === undefined ? null : Number(match[1]);
    if (index !== null && (!Number.isSafeInteger(index) || index < 0)) continue;
    if (!groups.has(baseName)) groups.set(baseName, []);
    groups.get(baseName).push({ index, value: cookie.value });
  }

  for (const chunks of groups.values()) {
    const unchunked = chunks.find((chunk) => chunk.index === null);
    let value;
    if (unchunked) {
      value = unchunked.value;
    } else {
      chunks.sort((left, right) => left.index - right.index);
      if (chunks.some((chunk, index) => chunk.index !== index)) continue;
      value = chunks.map((chunk) => chunk.value).join('');
    }
    const token = parseSupabaseCookieValue(value);
    if (token) return token;
  }
  return null;
}

async function readBoundedBody(response, maxBytes) {
  const requested = Number.isFinite(maxBytes) ? maxBytes : MAX_RESPONSE_BYTES;
  const limit = Math.min(MAX_RESPONSE_BYTES, Math.max(1, requested));
  if (!response.body) {
    const raw = new Uint8Array(await response.arrayBuffer());
    if (raw.byteLength > limit) throw new QASessionError('Response body exceeded the bounded limit');
    return raw;
  }
  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    while (true) {
      const next = await reader.read();
      if (next.done) break;
      const chunk = next.value instanceof Uint8Array ? next.value : new Uint8Array(next.value);
      total += chunk.byteLength;
      if (total > limit) {
        await reader.cancel().catch(() => {});
        throw new QASessionError('Response body exceeded the bounded limit');
      }
      chunks.push(chunk);
    }
  } finally {
    reader.releaseLock();
  }
  const output = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    output.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return output;
}

export class QASession {
  constructor(config, dependencies = {}) {
    this.config = config;
    // Epoch ms when the runner's timeout for the current scenario fires.
    this.scenarioDeadline = null;
    this.secrets = Array.isArray(config.secrets) ? config.secrets : [];
    this.ledger = new FixtureLedger(config.runId);
    this.observations = [];
    this.browser = null;
    this.context = null;
    this.page = null;
    this.signedInPage = null;
    this.closed = false;
    this.quarantined = false;
    this.quarantinePromise = null;
    this.quarantineErrors = [];
    this.dependencies = dependencies;
    this.trustedBaseOrigin = originOf(config.baseUrl);
    this.trustedApiOrigin = originOf(config.apiUrl);
    this._authToken = null;
    this.activeControllers = new Set();
    this.activeRuns = new Map();
    this.pendingMutations = new Map();
    this.uncertainMutations = [];
    this.pendingStreams = new Map();
    this.uncertainStreams = [];
    this.evidenceDir = config.evidenceDir ?? null;
    this.artifacts = { videos: [], traces: [], checkpoints: [] };
    this.tracingActive = false;
  }

  assertOperational({ internal = false } = {}) {
    if (internal) return;
    if (this.closed) throw new QASessionError('QA session is closed');
    if (this.quarantined) throw new QASessionError('Scenario timed out; QA session is quarantined');
  }

  get fixturePrefix() {
    return `NOUS QA ${this.config.runId}`;
  }

  get hasCredentials() {
    return Boolean(this.config.credentials?.email && this.config.credentials?.password);
  }

  get hasStorageState() {
    return Boolean(this.config.storageState);
  }

  async openBrowser() {
    this.assertOperational();
    if (this.page) return this.page;
    const playwright = this.dependencies.playwright ?? (await import('playwright'));
    const chromium = playwright.chromium ?? playwright.default?.chromium;
    if (!chromium) throw new QASessionError('Playwright Chromium is unavailable');
    let browser = null;
    let context = null;
    let page = null;
    try {
      try {
        browser = await chromium.launch({ headless: true });
      } catch (error) {
        throw new BrowserUnavailableError(
          `Playwright Chromium could not launch; run \`pnpm --dir tests/e2e exec playwright install chromium-headless-shell\` (${String(error?.message ?? error).split('\n')[0]})`
        );
      }
      this.assertOperational();
      const contextOptions = { baseURL: this.config.baseUrl };
      if (this.config.storageState) contextOptions.storageState = this.config.storageState;
      if (this.evidenceDir) {
        // Video must be configured when the context is created; every
        // verification run records it so a reviewer can replay the journey.
        await mkdir(join(this.evidenceDir, 'video'), { recursive: true, mode: 0o700 });
        contextOptions.recordVideo = { dir: join(this.evidenceDir, 'video') };
      }
      context = await browser.newContext(contextOptions);
      this.assertOperational();
      // A credential login types the QA password and receives tokens; the
      // trace must not record it, so credential runs start tracing in login()
      // after the protected route is reached. Anonymous and storage-state
      // sessions trace from the start (see startTracing for what remains).
      if (!this.hasCredentials) await this.startTracing(context);
      page = await context.newPage();
      this.assertOperational();
      this.browser = browser;
      this.context = context;
      this.page = page;
      return page;
    } catch (error) {
      // A quarantine/close can win while Chromium is launching. Close every
      // local resource before rethrowing instead of assigning a late context
      // to a session that the runner already retired.
      for (const resource of [page, context, browser]) {
        try { await resource?.close(); } catch { /* preserve the original failure */ }
      }
      throw error;
    }
  }

  /**
   * Full-page screenshot for a flow-chart checkpoint, written to
   * <evidenceDir>/checkpoints/<scenario>--<name>.png. Returns the record the
   * runner lists on the case.
   */
  async checkpoint(scenarioId, name) {
    if (!CHECKPOINT_NAME.test(String(name))) {
      throw new QASessionError(`Checkpoint name is invalid: ${redactText(String(name), this.secrets)}`);
    }
    if (!this.page) throw new QASessionError(`Checkpoint ${name} has no open page`);
    const file = `${String(scenarioId).replace(/[^A-Za-z0-9.-]/g, '_')}--${name}.png`;
    const item = { kind: 'checkpoint', name, file };
    if (this.evidenceDir) {
      const dir = join(this.evidenceDir, 'checkpoints');
      await mkdir(dir, { recursive: true, mode: 0o700 });
      await this.page.screenshot({ path: join(dir, file), fullPage: true });
    }
    this.artifacts.checkpoints.push(item);
    return item;
  }

  /**
   * Playwright traces still carry session cookies and bearer tokens from
   * network snapshots; trace files are secret-bearing and never published.
   */
  async startTracing(context = this.context) {
    if (!this.evidenceDir || !context?.tracing || this.tracingActive) return;
    await context.tracing.start({ screenshots: true, snapshots: true });
    this.tracingActive = true;
  }

  /** Save the current trace segment: trace.zip, then trace-2.zip, ... */
  async stopTracing(context = this.context) {
    if (!this.tracingActive || !context?.tracing) return;
    this.tracingActive = false;
    const name = this.artifacts.traces.length === 0 ? 'trace.zip' : `trace-${this.artifacts.traces.length + 1}.zip`;
    await context.tracing.stop({ path: join(this.evidenceDir, name) });
    this.artifacts.traces.push(name);
  }

  /**
   * Stop tracing and note the video file before a context closes. Shared by
   * close() and quarantine() so a timed-out scenario still leaves a trace.
   * Failures are returned as messages; evidence never masks the real result.
   */
  async collectBrowserEvidence(page, context) {
    const errors = [];
    if (this.tracingActive) {
      try {
        await this.stopTracing(context);
      } catch (error) {
        errors.push(`trace: ${sanitizeError(error, this.secrets).message}`);
      }
    }
    try {
      const video = page?.video?.();
      if (video) {
        const path = await video.path();
        if (path && !this.artifacts.videos.includes(path)) this.artifacts.videos.push(path);
      }
    } catch (error) {
      errors.push(`video: ${sanitizeError(error, this.secrets).message}`);
    }
    return errors;
  }

  assertTrustedBrowserUrl(value) {
    const origin = originOf(value);
    if (!origin || origin !== this.trustedBaseOrigin) {
      throw new QASessionError('Browser navigation left the configured target origin');
    }
  }

  async goto(path, options = {}) {
    this.assertOperational();
    const page = await this.openBrowser();
    const target = new URL(path, `${this.config.baseUrl}/`);
    this.assertTrustedBrowserUrl(target.toString());
    let response;
    try {
      response = await page.goto(target.toString(), {
        waitUntil: options.waitUntil ?? 'domcontentloaded',
        timeout: options.timeoutMs ?? this.config.timeoutMs,
      });
    } catch (error) {
      throw new QASessionError(sanitizeError(error, this.secrets).message);
    }
    this.assertTrustedBrowserUrl(page.url());
    return response;
  }

  async login() {
    this.assertOperational();
    if (!this.hasCredentials && !this.hasStorageState) {
      throw new QASessionError('Authenticated scenario requires credentials or --storage-state');
    }
    const page = await this.openBrowser();
    // The server layout guards /dashboard. Recheck it in the same browser
    // context without loading dashboard widgets or following a login redirect.
    if (this.signedInPage === page) {
      this.assertTrustedBrowserUrl(page.url());
      const target = new URL('/dashboard', this.config.baseUrl).href;
      this.assertTrustedBrowserUrl(target);
      const response = await page.request.get(target, { maxRedirects: 0, timeout: this.config.timeoutMs });
      try {
        if (response.status() !== 200) {
          throw new QASessionError('Browser session did not reach a protected route');
        }
      } finally {
        await response.dispose();
      }
      return page;
    }
    if (this.hasStorageState) {
      const response = await this.goto('/dashboard');
      if (response?.status() !== 200 || !/^\/dashboard\/?$/.test(new URL(page.url()).pathname)) {
        throw new QASessionError('Browser session did not reach a protected route');
      }
      this.signedInPage = page;
      await this.startTracing();
      return page;
    }
    // Never record credential entry: pause any running trace segment.
    await this.stopTracing();
    await this.goto('/login');
    // Verify the origin again immediately before entering credentials. A
    // compromised redirect must never receive owner credentials.
    this.assertTrustedBrowserUrl(page.url());
    await page.locator('#email').fill(this.config.credentials.email);
    await page.locator('#password').fill(this.config.credentials.password);
    this.assertTrustedBrowserUrl(page.url());
    await page.locator('form').getByRole('button', { name: /sign in/i }).click();
    try {
      // Login is an async SPA mutation; waiting for DOMContentLoaded alone can
      // resolve immediately while the form is still on /login.
      await page.waitForURL((url) => !/\/login(?:$|[?#])/.test(url.pathname), { timeout: this.config.timeoutMs });
    } catch {
      throw new QASessionError('Login did not reach a protected route');
    }
    await page.waitForLoadState('domcontentloaded', { timeout: this.config.timeoutMs }).catch(() => {});
    this.assertTrustedBrowserUrl(page.url());
    if (/\/login(?:$|[?#])/.test(new URL(page.url()).pathname)) {
      throw new QASessionError('Login did not complete on the configured target');
    }
    this.signedInPage = page;
    await this.startTracing();
    return page;
  }

  async readBrowserAuthToken(page, context) {
    if (page) {
      const values = await page.evaluate(() => {
        const entries = [];
        for (let index = 0; index < localStorage.length; index += 1) {
          const key = localStorage.key(index);
          if (!key) continue;
          entries.push(localStorage.getItem(key));
        }
        return entries;
      });
      for (const raw of values) {
        try {
          const token = extractTokenValue(JSON.parse(raw));
          if (token) {
            this._authToken = token;
            return token;
          }
        } catch {
          // Supabase stores JSON; unrelated localStorage entries are ignored.
        }
      }
    }
    if (!context) return null;
    // Supabase SSR stores sessions in chunked sb-*-auth-token cookies. Ask
    // Playwright for cookies applicable to the configured frontend URL and
    // apply a domain check again before decoding; API-origin cookies and
    // untrusted redirects must never become bearer credentials.
    this.assertTrustedBrowserUrl(this.config.baseUrl);
    const cookies = await context.cookies(this.config.baseUrl);
    return tokenFromSupabaseCookies(cookies, this.config.baseUrl);
  }

  async browserAuthToken(options = {}) {
    this.assertOperational(options);
    if (this._authToken) return this._authToken;
    const token = await this.readBrowserAuthToken(this.page, this.context);
    if (token) this._authToken = token;
    return token;
  }

  urlFor(path, target = 'api', options = {}) {
    this.assertOperational(options);
    if (typeof path !== 'string' || !SAFE_PATH.test(path)) {
      throw new QASessionError('Request path must be a relative path without credentials');
    }
    const base = target === 'frontend'
      ? this.config.baseUrl
      : target === 'backend'
        ? `${new URL(this.config.apiUrl).origin}`
        : this.config.apiUrl;
    const parsed = new URL(path, `${base}/`);
    const allowedOrigin = target === 'frontend' ? this.trustedBaseOrigin : this.trustedApiOrigin;
    if (parsed.origin !== allowedOrigin) throw new QASessionError('Request target origin is not trusted');
    return parsed.toString();
  }

  async request(path, options = {}) {
    const internal = options.internal === true;
    this.assertOperational({ internal });
    const target = options.target ?? 'api';
    const url = this.urlFor(path, target, { internal });
    const method = String(options.method ?? 'GET').toUpperCase();
    const controller = new AbortController();
    this.activeControllers.add(controller);
    const timeoutId = setTimeout(() => controller.abort(), options.timeoutMs ?? this.config.timeoutMs);
    const signal = options.signal
      ? AbortSignal.any([options.signal, controller.signal])
      : controller.signal;
    const headers = new Headers(options.headers ?? {});
    if (options.json !== undefined) {
      headers.set('content-type', 'application/json');
    }
    const started = Date.now();
    const mutating = ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method);
    let mutationKey = null;
    let mutationSettled = false;
    const beginMutation = () => {
      if (!mutating) return;
      mutationKey = randomUUID();
      this.pendingMutations.set(mutationKey, {
        method,
        path: sanitizeRequestObservation({ method, path }, this.secrets).path,
        startedAt: new Date().toISOString(),
      });
    };
    const settleMutation = () => {
      if (!mutationKey || mutationSettled) return;
      mutationSettled = true;
      this.pendingMutations.delete(mutationKey);
    };
    const markMutationUncertain = (status = null) => {
      if (!mutationKey || mutationSettled) return;
      mutationSettled = true;
      const pending = this.pendingMutations.get(mutationKey);
      this.pendingMutations.delete(mutationKey);
      this.uncertainMutations.push({
        method,
        path: pending?.path ?? sanitizeRequestObservation({ method, path }, this.secrets).path,
        status: Number.isFinite(status) ? status : null,
        reason: 'Mutation outcome was not observed; exact server ownership is unknown',
      });
    };
    const release = () => {
      clearTimeout(timeoutId);
      this.activeControllers.delete(controller);
    };
    let response;
    try {
      const token = options.forwardAuth === false
        ? null
        : (options.internal ? this._authToken : (await this.browserAuthToken({ internal }))) ?? this.config.authToken;
      if (options.internal && options.forwardAuth !== false && !token) {
        throw new HttpError('Authenticated cleanup requires an API token', { status: 401 });
      }
      if (token) headers.set('authorization', `Bearer ${token}`);
      this.assertOperational({ internal });
      // Manual redirects ensure an API response cannot move a bearer token to
      // an untrusted origin. A redirect is reported as a bounded failure.
      beginMutation();
      response = await fetch(url, {
        method,
        headers,
        body: options.json === undefined ? options.body : JSON.stringify(options.json),
        signal,
        redirect: 'manual',
      });
    } catch (error) {
      markMutationUncertain();
      const observation = sanitizeRequestObservation({ method, path, status: null, durationMs: Date.now() - started }, this.secrets);
      this.observations.push(observation);
      release();
      if (error?.name === 'AbortError') throw new HttpError(`Request timed out: ${method} ${path}`, { status: 408 });
      throw new HttpError(redactText(error?.message ?? error, this.secrets), { status: null });
    }
    try {
      this.observations.push(sanitizeRequestObservation({ method, path, status: response.status, durationMs: Date.now() - started }, this.secrets));
      const contentType = response.headers.get('content-type') ?? '';
      const bytes = await readBoundedBody(response, options.maxResponseBytes);
      const text = new TextDecoder().decode(bytes.slice(0, 32_000));
      let data = null;
      if (contentType.includes('json')) {
        try { data = JSON.parse(text); } catch { data = null; }
      }
      if (response.status >= 300 && response.status < 400) {
        markMutationUncertain(response.status);
        throw new HttpError(`Request redirected (${response.status})`, { status: response.status });
      }
      if (!response.ok) {
        // Keep response bodies out of errors and reports. Scenarios assert
        // status contracts; backend detail may contain account or document
        // content unrelated to the QA fixture.
        if (response.status >= 500) markMutationUncertain(response.status);
        else settleMutation();
        throw new HttpError(`Request failed (${response.status})`, { status: response.status });
      }
      settleMutation();
      return { status: response.status, headers: response.headers, data, text, bytes };
    } catch (error) {
      markMutationUncertain(error?.status ?? null);
      if (error?.name === 'AbortError') {
        throw new HttpError(`Request body timed out: ${method} ${path}`, { status: 408 });
      }
      throw error;
    } finally {
      release();
    }
  }

  async streamAgent(payload, options = {}) {
    this.assertOperational();
    const threadId = typeof payload?.thread_id === 'string' ? payload.thread_id : null;
    if (!threadId) throw new QASessionError('Agent stream requires an exact owned thread ID');
    this.ledger.requireOwned('thread', threadId);
    const path = '/api/v1/agent/stream';
    const url = this.urlFor(path, 'backend');
    const streamKey = randomUUID();
    this.pendingStreams.set(streamKey, {
      key: streamKey,
      method: 'POST',
      path,
      threadId,
      startedAt: new Date().toISOString(),
    });
    let submissionSettled = false;
    let fetchStarted = false;
    const settleSubmission = () => {
      if (submissionSettled) return;
      submissionSettled = true;
      this.pendingStreams.delete(streamKey);
    };
    const markUncertainSubmission = (status = null, reason = 'Agent stream outcome was not observed; exact server run ownership is unknown') => {
      if (submissionSettled) return;
      submissionSettled = true;
      const pending = this.pendingStreams.get(streamKey);
      this.pendingStreams.delete(streamKey);
      this.uncertainStreams.push({
        method: 'POST',
        path,
        threadId,
        acceptedRunIds: [...(pending?.acceptedRunIds ?? [])],
        status: Number.isFinite(status) ? status : null,
        startedAt: pending?.startedAt ?? null,
        reason,
      });
    };
    const controller = new AbortController();
    this.activeControllers.add(controller);
    const timeoutId = setTimeout(() => controller.abort(), options.timeoutMs ?? this.config.timeoutMs);
    const signal = options.signal
      ? AbortSignal.any([options.signal, controller.signal])
      : controller.signal;
    const headers = new Headers({ 'content-type': 'application/json' });
    const started = Date.now();
    const release = () => {
      clearTimeout(timeoutId);
      this.activeControllers.delete(controller);
    };
    let response;
    try {
      const token = (await this.browserAuthToken()) ?? this.config.authToken;
      if (token) headers.set('authorization', `Bearer ${token}`);
      this.assertOperational();
      fetchStarted = true;
      response = await fetch(url, {
        method: 'POST',
        headers,
        body: JSON.stringify(payload),
        signal,
        redirect: 'manual',
      });
    } catch (error) {
      if (fetchStarted) markUncertainSubmission();
      else settleSubmission();
      this.observations.push(sanitizeRequestObservation({ method: 'POST', path, status: null, durationMs: Date.now() - started }, this.secrets));
      release();
      if (error?.name === 'AbortError') throw new HttpError('Agent stream timed out or was aborted', { status: 408 });
      throw new HttpError(redactText(error?.message ?? error, this.secrets));
    }
    this.observations.push(sanitizeRequestObservation({ method: 'POST', path, status: response.status, durationMs: Date.now() - started }, this.secrets));
    let reader = null;
    try {
      if (!response.ok || !response.body) {
        if (response.status >= 500 || (response.status >= 300 && response.status < 400) || (response.ok && !response.body)) {
          markUncertainSubmission(response.status);
        } else {
          // A bounded 4xx response is an observed rejection before a run was
          // accepted; it is safe to settle without retaining the fixture.
          settleSubmission();
        }
        throw new HttpError(`Agent stream failed (${response.status})`, { status: response.status });
      }
      const events = [];
      reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let currentEvent = '';
      let terminal = false;
      let streamBytes = 0;
      const acceptedRunIds = [];
      const clearTerminalRuns = () => {
        for (const runId of acceptedRunIds) {
          this.clearActiveRun(runId, { internal: true });
          this.settleStreamSubmission(runId, { internal: true });
        }
      };
      while (!terminal) {
        const chunk = await reader.read();
        if (chunk.done) break;
        streamBytes += chunk.value.byteLength;
        if (streamBytes > MAX_SSE_BYTES) {
          await reader.cancel().catch(() => {});
          throw new QASessionError('Agent stream exceeded the bounded limit');
        }
        buffer += decoder.decode(chunk.value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() ?? '';
        for (const raw of lines) {
          const line = raw.trim();
          if (!line) {
            currentEvent = '';
            continue;
          }
          if (line.startsWith('event: ')) currentEvent = line.slice(7).trim();
          if (line.startsWith('data: ') && currentEvent) {
            let data;
            try {
              data = JSON.parse(line.slice(6));
            } catch {
              // Malformed events are evidence of a failed stream, not raw data
              // to preserve in the report.
              throw new QASessionError(`Malformed SSE event: ${currentEvent}`);
            }
            const parsedEvent = { event: currentEvent, data };
            events.push(parsedEvent);
            if (currentEvent === 'status' && data?.phase === 'accepted') {
              const runId = typeof data.run_id === 'string' ? data.run_id : null;
              if (!runId || !UUID.test(runId)) {
                throw new QASessionError('Agent stream accepted an invalid run identity');
              }
              // This is internal bookkeeping for an already submitted stream;
              // it may arrive after quarantine. External mutations remain
              // gated while the exact run is retained for cleanup/recovery.
              this.registerActiveRun(runId, threadId, { internal: true });
              const pending = this.pendingStreams.get(streamKey);
              if (pending) {
                pending.acceptedRunIds = [...(pending.acceptedRunIds ?? []), runId];
              }
              if (!acceptedRunIds.includes(runId)) acceptedRunIds.push(runId);
            }
            if (typeof options.onEvent === 'function') await options.onEvent(parsedEvent);
            if (['done', 'error', 'confirmation'].includes(currentEvent)) {
              terminal = true;
              // `confirmation` is an intentionally non-terminal backend state
              // (the run is awaiting HITL), so cleanup must retain it. A done
              // or error event proves the accepted run reached a terminal
              // stream outcome and no longer needs cancellation cleanup.
              if (currentEvent === 'done' || currentEvent === 'error') {
                clearTerminalRuns();
                if (acceptedRunIds.length === 0) settleSubmission();
              }
            }
          }
        }
      }
      if (!submissionSettled && currentEvent !== 'confirmation' && !terminal) {
        markUncertainSubmission(response.status, 'Agent stream ended without a terminal event or accepted run identity');
      }
      if (!submissionSettled && terminal && currentEvent === 'confirmation' && acceptedRunIds.length === 0) {
        markUncertainSubmission(response.status, 'Agent stream requested confirmation without an accepted run identity');
      }
      return { status: response.status, events, terminal, acceptedRunIds };
    } catch (error) {
      if (!submissionSettled) markUncertainSubmission(response?.status ?? null);
      if (error?.name === 'AbortError') throw new HttpError('Agent stream timed out or was aborted', { status: 408 });
      throw error;
    } finally {
      reader?.releaseLock();
      release();
    }
  }

  registerFixture(kind, id, metadata = {}) {
    this.assertOperational();
    return this.ledger.register(kind, id, metadata);
  }

  registerActiveRun(runId, threadId, options = {}) {
    this.assertOperational(options);
    if (!runId || !threadId || !UUID.test(String(runId))) {
      throw new QASessionError('An active run requires an exact UUID run and thread ID');
    }
    this.ledger.requireOwned('thread', String(threadId));
    this.activeRuns.set(String(runId), { runId: String(runId), threadId: String(threadId) });
  }

  clearActiveRun(runId, options = {}) {
    this.assertOperational(options);
    this.activeRuns.delete(String(runId));
  }

  settleStreamSubmission(runId, options = {}) {
    this.assertOperational(options);
    for (const [key, stream] of this.pendingStreams.entries()) {
      if (stream.acceptedRunIds?.includes(String(runId))) {
        this.pendingStreams.delete(key);
      }
    }
  }

  markRunTerminal(runId, options = {}) {
    this.assertOperational(options);
    const exactRunId = String(runId);
    this.clearActiveRun(exactRunId, options);
    this.settleStreamSubmission(exactRunId, options);
    // A stream can end after acceptance without emitting done (for example,
    // when Stop closes its SSE reader). Keep that uncertainty until the exact
    // accepted run is proven terminal. Pre-acceptance/unknown submissions and
    // unrelated run IDs remain retained.
    this.uncertainStreams = this.uncertainStreams.flatMap((stream) => {
      if (!stream.acceptedRunIds?.includes(exactRunId)) return [stream];
      const remaining = stream.acceptedRunIds.filter((id) => id !== exactRunId);
      return remaining.length > 0 ? [{ ...stream, acceptedRunIds: remaining }] : [];
    });
  }

  abort() {
    for (const controller of this.activeControllers) controller.abort();
    this.activeControllers.clear();
  }

  async quarantine() {
    if (this.quarantinePromise) return this.quarantinePromise;
    this.quarantined = true;
    this.abort();
    this.quarantinePromise = (async () => {
      // Capture a token before closing the browser so cleanup can still use
      // the explicitly authenticated API origin. A missing token remains a
      // visible cleanup failure rather than permitting an anonymous mutation.
      const page = this.page;
      const context = this.context;
      const tokenPromise = !this._authToken
        ? this.readBrowserAuthToken(page, context).then((token) => {
          if (token) this._authToken = token;
          return token;
        }).catch(() => null)
        : Promise.resolve(this._authToken);
      const browser = this.browser;
      this.page = null;
      this.context = null;
      this.browser = null;
      await Promise.race([
        tokenPromise,
        new Promise((resolve) => setTimeout(resolve, Math.min(250, this.config.timeoutMs ?? 250))),
      ]);
      for (const error of await this.collectBrowserEvidence(page, context)) {
        this.quarantineErrors.push({ kind: 'browser evidence', error });
      }
      for (const [label, resource] of [['browser context', context], ['browser', browser]]) {
        try {
          await resource?.close();
        } catch (error) {
          this.quarantineErrors.push({ kind: label, error: sanitizeError(error, this.secrets).message });
        }
      }
    })();
    return this.quarantinePromise;
  }

  async cleanup() {
    const retained = [];
    const retainedKeys = new Set();
    const errors = [...this.quarantineErrors];
    const activeRuns = [];
    const retainResource = (resource) => {
      if (!resource) return;
      const key = `${resource.kind}:${resource.id}`;
      if (retainedKeys.has(key)) return;
      retainedKeys.add(key);
      retained.push({ kind: resource.kind, id: resource.id });
    };
    const retainFixtureTree = (threadId) => {
      const thread = this.ledger.list().find((resource) => resource.kind === 'thread' && resource.id === String(threadId));
      if (!thread) return;
      retainResource(thread);
      const conversationId = thread.metadata?.conversationId;
      const conversation = this.ledger.list().find((resource) => resource.kind === 'conversation' && resource.id === conversationId);
      if (!conversation) return;
      retainResource(conversation);
      const workspaceId = conversation.metadata?.workspaceId;
      const workspace = this.ledger.list().find((resource) => resource.kind === 'workspace' && resource.id === workspaceId);
      retainResource(workspace);
    };
    const retainResourceTree = (resource) => {
      if (!resource) return;
      if (resource.kind === 'thread') {
        retainFixtureTree(resource.id);
        return;
      }
      retainResource(resource);
      if (resource.kind === 'document') {
        const project = this.ledger.list().find((item) => item.kind === 'project' && item.id === resource.metadata?.projectId);
        retainResourceTree(project);
      } else if (resource.kind === 'conversation' || resource.kind === 'project') {
        const workspace = this.ledger.list().find((item) => item.kind === 'workspace' && item.id === resource.metadata?.workspaceId);
        retainResource(workspace);
      } else if (resource.kind === 'workspace') {
        retainResource(resource);
      }
    };
    const runsToCancel = new Map(this.activeRuns);
    for (const stream of this.pendingStreams.values()) {
      for (const runId of stream.acceptedRunIds ?? []) {
        if (!runsToCancel.has(runId)) runsToCancel.set(runId, { runId, threadId: stream.threadId });
      }
    }
    for (const run of runsToCancel.values()) {
      try {
        await this.request(`/api/v1/agent/stream/cancel/${encodeURIComponent(run.threadId)}`, {
          target: 'backend',
          method: 'POST',
          json: { expected_run_id: run.runId },
          internal: true,
        });
        const deadline = Date.now() + (this.config.timeoutMs ?? 30_000);
        let terminal = false;
        while (Date.now() < deadline) {
          try {
            const status = await this.request(`/api/v1/agent/jobs/${encodeURIComponent(run.runId)}`, { target: 'backend', internal: true });
            if (['cancelled', 'completed', 'failed'].includes(status.data?.status)) {
              terminal = true;
              break;
            }
          } catch (error) {
            if (error?.status === 404) {
              terminal = true;
              break;
            }
            throw error;
          }
          await new Promise((resolve) => setTimeout(resolve, Math.min(100, Math.max(1, deadline - Date.now()))));
        }
        if (!terminal) throw new QASessionError('Owned agent run did not reach a terminal status during cleanup');
        activeRuns.push({ runId: run.runId, threadId: run.threadId, status: 'terminal' });
        this.markRunTerminal(run.runId, { internal: true });
      } catch (error) {
        // A 404 means the exact run is already gone. A 409 is not assumed to
        // be terminal: the backend also uses it for awaiting-confirmation,
        // identity races, and other still-owned states.
        if (error?.status === 404) {
          activeRuns.push({ runId: run.runId, threadId: run.threadId, status: 'terminal-race' });
          this.markRunTerminal(run.runId, { internal: true });
        } else {
          errors.push({ kind: 'agent-run', id: run.runId, error: redactText(error?.message ?? error, this.secrets) });
          activeRuns.push({ runId: run.runId, threadId: run.threadId, status: 'error' });
          retainFixtureTree(run.threadId);
        }
      }
    }
    this.activeRuns.clear();
    let streamRisks = [];
    let mutationRisks = [];
    const reportedStreamRisks = new Set();
    const reportedMutationRisks = new Set();
    const refreshRisks = () => {
      streamRisks = [
        ...this.uncertainStreams,
        ...[...this.pendingStreams.values()].map((stream) => ({
          ...stream,
          status: null,
          reason: 'Agent stream is still pending; exact server run ownership is unknown',
        })),
      ];
      mutationRisks = [
        ...this.uncertainMutations,
        ...[...this.pendingMutations.values()].map((mutation) => ({
          ...mutation,
          status: null,
          reason: 'Mutation is still pending; exact server ownership is unknown',
        })),
      ];
    };
    const appendRiskErrors = () => {
      for (const stream of streamRisks) {
        const key = `${stream.threadId}:${stream.startedAt ?? ''}:${stream.reason}`;
        if (!reportedStreamRisks.has(key)) {
          reportedStreamRisks.add(key);
          errors.push({ kind: 'uncertain-stream', ...stream });
        }
      }
      for (const mutation of mutationRisks) {
        const key = `${mutation.method}:${mutation.path}:${mutation.startedAt ?? ''}:${mutation.reason}`;
        if (!reportedMutationRisks.has(key)) {
          reportedMutationRisks.add(key);
          errors.push({ kind: 'uncertain-mutation', ...mutation });
        }
      }
    };
    refreshRisks();
    appendRiskErrors();
    if (streamRisks.length > 0 || mutationRisks.length > 0) {
      for (const resource of this.ledger.list()) retainResource(resource);
    }
    const resources = this.ledger.list().reverse();
    for (const resource of resources) {
      refreshRisks();
      appendRiskErrors();
      if (retainedKeys.has(`${resource.kind}:${resource.id}`) || streamRisks.length > 0 || mutationRisks.length > 0) {
        retainResource(resource);
        continue;
      }
      try {
        await this.ledger.deleteOwned(resource.kind, resource.id, async () => {
          const path = {
            workspace: `/api/v2/workspaces/${encodeURIComponent(resource.id)}`,
            conversation: `/api/v2/conversations/${encodeURIComponent(resource.id)}`,
            thread: `/api/v2/threads/${encodeURIComponent(resource.id)}`,
            document: `/api/v1/documents/${encodeURIComponent(resource.id)}`,
            collection: `/api/v2/collections/${encodeURIComponent(resource.id)}`,
            project: `/api/v1/projects/${encodeURIComponent(resource.id)}`,
          }[resource.kind];
          if (!path) throw new QASessionError(`No cleanup route for fixture kind ${resource.kind}`);
          await this.request(path, { method: 'DELETE', internal: true });
        });
      } catch (error) {
        // A failed child delete must preserve every known parent. In
        // particular, a thread DELETE 500 must never fall through to deleting
        // its conversation and workspace.
        retainResourceTree(resource);
        errors.push({ kind: resource.kind, id: resource.id, error: redactText(error?.message ?? error, this.secrets) });
        refreshRisks();
        appendRiskErrors();
        if (streamRisks.length > 0 || mutationRisks.length > 0) {
          for (const remaining of this.ledger.list()) retainResource(remaining);
        }
      }
    }
    refreshRisks();
    appendRiskErrors();
    return {
      status: errors.length ? 'incomplete' : 'complete',
      retained,
      errors,
      activeRuns,
      uncertainStreams: streamRisks,
      uncertainMutations: mutationRisks,
    };
  }

  async close() {
    if (this.closed) return;
    this.closed = true;
    this.abort();
    const errors = await this.collectBrowserEvidence(this.page, this.context);
    for (const [label, resource] of [['browser context', this.context], ['browser', this.browser]]) {
      try {
        await resource?.close();
      } catch (error) {
        errors.push(`${label}: ${sanitizeError(error, this.secrets).message}`);
      }
    }
    this.context = null;
    this.browser = null;
    this.page = null;
    if (errors.length) throw new QASessionError(`Browser close failed: ${errors.join('; ')}`);
  }
}

export async function createSession(config, dependencies = {}) {
  return new QASession(config, dependencies);
}
