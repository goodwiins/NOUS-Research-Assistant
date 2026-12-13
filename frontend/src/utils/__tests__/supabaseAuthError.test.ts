import { describe, expect, it } from 'vitest';

import {
  AUTH_SERVICE_UNAVAILABLE,
  AuthServiceUnavailableError,
  isOpaqueAuthMessage,
  supabaseAuthError,
} from '@/utils/supabaseAuthError';

describe('isOpaqueAuthMessage', () => {
  it.each([
    ['{}', 'the stringified Response auth-js produces for gateway errors'],
    ['[]', 'an array body'],
    ['{"code":503}', 'a JSON object body'],
    ['   ', 'whitespace only'],
    ['', 'empty'],
    ['null', 'a null literal'],
    ['undefined', 'an undefined literal'],
  ])('treats %j as opaque (%s)', (message) => {
    expect(isOpaqueAuthMessage(message)).toBe(true);
  });

  it.each([undefined, null, 42, {}])(
    'treats the non-string %j as opaque',
    (message) => {
      expect(isOpaqueAuthMessage(message)).toBe(true);
    }
  );

  it.each(['Invalid login credentials', 'User already registered'])(
    'keeps the real GoTrue message %j',
    (message) => {
      expect(isOpaqueAuthMessage(message)).toBe(false);
    }
  );
});

describe('supabaseAuthError', () => {
  const fallback = 'Could not create your account. Please try again.';

  it.each([
    ['AuthRetryableFetchError', 0, 'Load failed (example.supabase.co)'],
    ['AuthRetryableFetchError', undefined, 'Failed to fetch'],
    ['AuthApiError', 0, 'Network request failed'],
    ['AuthRetryableFetchError', 526, 'HTTP 526'],
    ['AuthApiError', 503, 'upstream service failed'],
  ])('hides %s %i details (%s)', (name, status, message) => {
    const error = supabaseAuthError({ name, status, message }, fallback);
    expect(error).toBeInstanceOf(AuthServiceUnavailableError);
    expect(error.message).toBe(AUTH_SERVICE_UNAVAILABLE);
  });

  it.each([
    [400, 'Invalid login credentials'],
    [429, 'Too many requests. Please try again later.'],
  ])('preserves actionable %i messages', (status, message) => {
    const error = supabaseAuthError(
      { name: 'AuthApiError', status, message },
      fallback
    );
    expect(error).not.toBeInstanceOf(AuthServiceUnavailableError);
    expect(error.message).toBe(message);
  });

  it('passes a real GoTrue message through', () => {
    const error = {
      name: 'AuthApiError',
      status: 400,
      message: 'User already registered',
    };

    expect(supabaseAuthError(error, fallback).message).toBe(
      'User already registered'
    );
  });

  it('trims a real message', () => {
    expect(
      supabaseAuthError({ message: '  Invalid login credentials  ' }, fallback)
        .message
    ).toBe('Invalid login credentials');
  });

  // The bug: a 502/503/504 from GoTrue makes auth-js stringify the raw
  // Response, so `message` is the literal "{}" — which used to be rendered
  // straight into the sign-up error banner.
  it('replaces the "{}" message from a gateway failure', () => {
    const error = {
      name: 'AuthRetryableFetchError',
      status: 503,
      message: JSON.stringify(new Response(null, { status: 503 })),
    };

    expect(error.message).toBe('{}');
    expect(supabaseAuthError(error, fallback).message).toBe(
      AUTH_SERVICE_UNAVAILABLE
    );
  });

  it('reports a 5xx AuthApiError as unavailable', () => {
    expect(
      supabaseAuthError(
        { name: 'AuthApiError', status: 500, message: '{}' },
        fallback
      ).message
    ).toBe(AUTH_SERVICE_UNAVAILABLE);
  });

  it('uses the caller fallback for an opaque non-5xx failure', () => {
    expect(
      supabaseAuthError(
        { name: 'AuthApiError', status: 400, message: '{}' },
        fallback
      ).message
    ).toBe(fallback);
  });

  it('uses the caller fallback when there is no error object at all', () => {
    expect(supabaseAuthError(null, fallback).message).toBe(fallback);
    expect(supabaseAuthError(undefined, fallback).message).toBe(fallback);
  });
});
