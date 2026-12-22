import { logger } from "@trigger.dev/sdk";
import { z } from "zod";
import { createHmac } from "node:crypto";

const BACKEND_API_URL = process.env.BACKEND_API_URL || "https://localhost:8000";

const MAX_RETRIES = 2;
const RETRY_DELAY_MS = 1000;
const REQUEST_TIMEOUT_MS = 30_000;

export class BackendApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly body: unknown,
    url: string,
  ) {
    super(`Backend API ${status} from ${url}`);
    this.name = "BackendApiError";
  }
}

async function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function request<T>(
  method: string,
  path: string,
  options: {
    body?: unknown;
    schema?: z.ZodType<T>;
    headers?: Record<string, string>;
    timeoutMs?: number;
    idempotent?: boolean;
  } = {},
): Promise<T> {
  const url = `${BACKEND_API_URL}${path}`;
  const {
    body,
    schema,
    headers = {},
    timeoutMs = REQUEST_TIMEOUT_MS,
    idempotent = method === "GET",
  } = options;

  // A timeout or 5xx on a write is ambiguous: the backend may already have
  // committed it. Only retry when repeating the request cannot create a second
  // side effect. Non-idempotent writes are retried at one layer only — the
  // Trigger.dev task retry — and only with a backend idempotency contract.
  const maxRetries = idempotent ? MAX_RETRIES : 0;

  let lastError: Error | undefined;

  for (let attempt = 0; attempt <= maxRetries; attempt++) {
    if (attempt > 0) {
      const delay = RETRY_DELAY_MS * Math.pow(2, attempt - 1);
      logger.info(`Retrying ${method} ${path} (attempt ${attempt + 1})`, {
        delay,
      });
      await sleep(delay);
    }

    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);

    try {
      const res = await fetch(url, {
        method,
        headers: {
          "Content-Type": "application/json",
          ...headers,
        },
        body: body ? JSON.stringify(body) : undefined,
        signal: controller.signal,
      });

      clearTimeout(timeout);

      if (res.status >= 500 && attempt < maxRetries) {
        lastError = new BackendApiError(res.status, await res.text(), url);
        continue;
      }

      if (!res.ok) {
        throw new BackendApiError(res.status, await res.text(), url);
      }

      const json = await res.json();
      return schema ? schema.parse(json) : (json as T);
    } catch (err) {
      clearTimeout(timeout);

      // HTTP errors and schema mismatches are deterministic: retrying
      // repeats the same answer (GOO-678).
      if (err instanceof BackendApiError || err instanceof z.ZodError)
        throw err;

      lastError = err instanceof Error ? err : new Error(String(err));
      if (attempt === maxRetries) break;
    }
  }

  throw lastError ?? new Error(`Failed after ${maxRetries + 1} attempts`);
}

// The backend checks the signed `path` claim against the request's ASGI path,
// which never includes the query string or fragment. Sign the same thing.
function signedPath(path: string): string {
  const end = path.search(/[?#]/);
  return end === -1 ? path : path.slice(0, end);
}

function authHeaders(method: string, path: string): Record<string, string> {
  const key = process.env.TRIGGER_SERVICE_SIGNING_KEY;
  const userId = process.env.TRIGGER_SERVICE_USER_ID;
  if (!key || Buffer.byteLength(key) < 32 || !userId) {
    throw new Error("Trigger backend service identity is not configured");
  }
  const now = Math.floor(Date.now() / 1000);
  const header = Buffer.from(
    JSON.stringify({ alg: "HS256", typ: "JWT" }),
  ).toString("base64url");
  const claims = Buffer.from(
    JSON.stringify({
      iss: "nous-trigger",
      aud: "nous-backend",
      sub: userId,
      scope: "trigger:service",
      method,
      path: signedPath(path),
      iat: now,
      exp: now + 120,
    }),
  ).toString("base64url");
  const signingInput = `${header}.${claims}`;
  const signature = createHmac("sha256", key)
    .update(signingInput)
    .digest("base64url");
  return { Authorization: `Bearer ${signingInput}.${signature}` };
}

export function backendTokenHeaders(token: string): Record<string, string> {
  return { Authorization: `Bearer ${token}` };
}

// A caller-supplied credential (the agent ticket) or an explicit opt-out (the
// batch capability routes, public /health) replaces the service JWT. Only then
// is the service identity skipped, so an unconfigured identity still fails
// closed for every other call.
function requestHeaders(
  method: string,
  path: string,
  extraHeaders: Record<string, string> | undefined,
  options: { omitServiceAuth?: boolean },
): Record<string, string> {
  if (options.omitServiceAuth || extraHeaders?.Authorization) {
    return { ...extraHeaders };
  }
  return { ...authHeaders(method, path), ...extraHeaders };
}

// get/post are async so a missing service identity rejects the returned
// promise, like any other backend failure, instead of throwing synchronously.
export const backendClient = {
  async get<T>(
    path: string,
    schema?: z.ZodType<T>,
    extraHeaders?: Record<string, string>,
    options: { omitServiceAuth?: boolean } = {},
  ) {
    return request<T>("GET", path, {
      schema,
      headers: requestHeaders("GET", path, extraHeaders, options),
    });
  },

  /**
   * POST once. A failed or ambiguous write is not retried here; pass
   * `{ idempotent: true }` only when repeating the request is safe (a read
   * over POST, or an endpoint that dedupes on a key the caller sends).
   */
  async post<T>(
    path: string,
    body: unknown,
    schema?: z.ZodType<T>,
    extraHeaders?: Record<string, string>,
    options: {
      idempotent?: boolean;
      timeoutMs?: number;
      omitServiceAuth?: boolean;
    } = {},
  ) {
    return request<T>("POST", path, {
      body,
      schema,
      headers: requestHeaders("POST", path, extraHeaders, options),
      idempotent: options.idempotent ?? false,
      timeoutMs: options.timeoutMs,
    });
  },

  healthCheck() {
    return request("GET", "/health");
  },
};
