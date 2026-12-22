// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/supabase/server', () => ({
  createClient: async () => ({
    auth: { exchangeCodeForSession: async () => ({ error: null }) },
  }),
}));

async function callbackLocation(
  headers: Record<string, string>,
  path = '/auth/callback'
): Promise<URL> {
  const { GET } = await import('../../app/auth/callback/route');
  const response = await GET(
    new Request(`http://internal-pod:3000${path}`, { headers })
  );
  expect(response.status).toBe(307);
  return new URL(response.headers.get('location')!);
}

describe('auth callback public origin', () => {
  const originalTrustedHosts = process.env.TRUSTED_PROXY_HOSTS;

  beforeEach(() => {
    process.env.TRUSTED_PROXY_HOSTS = 'app.example';
  });

  afterEach(() => {
    if (originalTrustedHosts === undefined) {
      delete process.env.TRUSTED_PROXY_HOSTS;
    } else {
      process.env.TRUSTED_PROXY_HOSTS = originalTrustedHosts;
    }
  });

  it('ignores a forged forwarded protocol while keeping the trusted public host', async () => {
    const location = await callbackLocation({
      'x-forwarded-host': 'app.example',
      'x-forwarded-proto': 'https://evil.example/',
    });

    expect(location.origin).toBe('https://app.example');
    expect(location.pathname).toBe('/login');
    expect(location.searchParams.get('error')).toBe('missing_code');
  });

  it('keeps a successful callback on the trusted host', async () => {
    const location = await callbackLocation(
      {
        'x-forwarded-host': 'app.example',
        'x-forwarded-proto': 'https://evil.example/',
      },
      '/auth/callback?code=valid-code&next=/dashboard'
    );

    expect(location.origin).toBe('https://app.example');
    expect(location.pathname).toBe('/dashboard');
  });

  it.each(['https', 'http'])(
    'uses a trusted host with an ordinary %s forwarded protocol',
    async (protocol) => {
      const location = await callbackLocation({
        'x-forwarded-host': 'app.example',
        'x-forwarded-proto': protocol,
      });

      expect(location.origin).toBe(`${protocol}://app.example`);
      expect(location.pathname).toBe('/login');
    }
  );

  it('falls back to the request origin for an untrusted forwarded host', async () => {
    const location = await callbackLocation({
      'x-forwarded-host': 'evil.example',
      'x-forwarded-proto': 'https',
    });

    expect(location.origin).toBe('http://internal-pod:3000');
  });

  it('rejects a configured forwarded host that parses with a path', async () => {
    process.env.TRUSTED_PROXY_HOSTS = 'app.example/path';
    const location = await callbackLocation({
      'x-forwarded-host': 'app.example/path',
      'x-forwarded-proto': 'https',
    });

    expect(location.origin).toBe('http://internal-pod:3000');
  });
});
