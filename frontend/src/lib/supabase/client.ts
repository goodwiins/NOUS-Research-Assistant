import { createBrowserClient } from '@supabase/ssr';
import type { SupabaseClient } from '@supabase/supabase-js';
import { authCookieOptions } from './cookieOptions';

let _client: SupabaseClient | null = null;

function getMissingBrowserConfigKeys(): string[] {
  return [
    process.env.NEXT_PUBLIC_SUPABASE_URL ? null : 'NEXT_PUBLIC_SUPABASE_URL',
    process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY
      ? null
      : 'NEXT_PUBLIC_SUPABASE_ANON_KEY',
  ].filter((value): value is string => value !== null);
}

function getBrowserConfig(): {
  supabaseUrl: string;
  supabaseAnonKey: string;
} {
  const missingKeys = getMissingBrowserConfigKeys();

  if (missingKeys.length > 0) {
    throw new Error(
      `Supabase browser auth is not configured. ${missingKeys.join(
        ' and '
      )} must be defined at build time for the frontend bundle.`
    );
  }

  return {
    supabaseUrl: process.env.NEXT_PUBLIC_SUPABASE_URL as string,
    supabaseAnonKey: process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY as string,
  };
}

/** Check the same Auth gateway as sign-in without sending any user data. */
export async function checkAuthHealth(signal: AbortSignal): Promise<boolean> {
  const { supabaseUrl, supabaseAnonKey } = getBrowserConfig();
  const response = await fetch(
    `${supabaseUrl.replace(/\/$/, '')}/auth/v1/health`,
    {
      headers: { apikey: supabaseAnonKey },
      credentials: 'omit',
      cache: 'no-store',
      redirect: 'error',
      signal,
    }
  );
  if (!response.ok || (await response.json())?.name !== 'GoTrue') {
    throw new Error('Auth health check failed');
  }
  return true;
}

/**
 * Create or return a cached Supabase browser client (SSR-compatible).
 * Uses @supabase/ssr for automatic cookie-based session management.
 */
export function createClient(): SupabaseClient {
  if (_client) return _client;

  const { supabaseUrl, supabaseAnonKey } = getBrowserConfig();

  _client = createBrowserClient(supabaseUrl, supabaseAnonKey, {
    cookieOptions: authCookieOptions(),
  });
  return _client;
}
