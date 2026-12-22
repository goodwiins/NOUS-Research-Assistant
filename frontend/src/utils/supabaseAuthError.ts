/** Empty, JSON and null messages from the gateway aren't useful in a form. */
export function isOpaqueAuthMessage(message: unknown): boolean {
  if (typeof message !== 'string') return true;

  const trimmed = message.trim();
  if (!trimmed) return true;
  if (trimmed === 'null' || trimmed === 'undefined') return true;

  return trimmed.startsWith('{') || trimmed.startsWith('[');
}

export const AUTH_SERVICE_UNAVAILABLE =
  'The authentication service is temporarily unavailable. Please try again in a moment.';

export class AuthServiceUnavailableError extends Error {
  constructor() {
    super(AUTH_SERVICE_UNAVAILABLE);
    this.name = 'AuthServiceUnavailableError';
  }
}

/** Keep the failure type for callers that can offer recovery. */
export function supabaseAuthError(error: unknown, fallback: string): Error {
  if (typeof error !== 'object' || error === null) return new Error(fallback);

  const { name, status, message } = error as {
    name?: unknown;
    status?: unknown;
    message?: unknown;
  };

  // Safari can include the project hostname in "Load failed". A gateway
  // response can also have readable text such as "HTTP 526". Neither is
  // account feedback, even when the SDK supplies a nonempty message.
  if (
    name === 'AuthRetryableFetchError' ||
    status === 0 ||
    (typeof status === 'number' && status >= 500)
  ) {
    return new AuthServiceUnavailableError();
  }

  return new Error(
    typeof message === 'string' && !isOpaqueAuthMessage(message)
      ? message.trim()
      : fallback
  );
}
