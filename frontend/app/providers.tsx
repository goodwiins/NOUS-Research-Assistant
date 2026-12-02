'use client';

import '@/utils/artifactNavigation';

// Note: AnalyticsProvider is temporarily disabled for TypeScript strict mode
// import { AnalyticsProvider } from '@/components/analytics/AnalyticsProvider';
import { AuthProvider } from '@/hooks/useAuth';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { LazyMotion, type FeatureBundle } from 'framer-motion';
import { MotionUnavailable } from '@/lib/motion-fallback';
import { setAppQueryClient } from '@/lib/query-client';
import { ThemeProvider } from 'next-themes';
import React, { useState } from 'react';
import { Toaster } from 'react-hot-toast';
import { StatsigClientProvider } from './statsig-provider';

const MAX_ATTEMPTS = 3;

// Components render `m.*`; the animation features load asynchronously so
// they stay out of every route's first-load chunk.
const loadMotionFeatures = (): Promise<FeatureBundle> =>
  import('@/lib/motion-features').then((mod) => mod.default);

interface MotionProviderProps {
  children: React.ReactNode;
  /** Replaces the feature import; tests use it to simulate a failed load. */
  loadFeatures?: () => Promise<FeatureBundle>;
}

/**
 * Loads framer-motion's features for every `m.*` component. `strict` throws
 * in dev and tests if a full `motion.*` component renders inside.
 *
 * Without features an `m.*` element stays at its `initial` style, often
 * `opacity: 0`. If the import still fails after retries, the children remount
 * once under `MotionUnavailable`. Every `m.*` element, including those under
 * `AnimatePresence` from `@/lib/motion-fallback` and those that mount later,
 * then renders at its `animate` state instead of staying invisible. The
 * remount resets client state, so it happens only on this failure path.
 */
export function MotionProvider({
  children,
  loadFeatures = loadMotionFeatures,
}: MotionProviderProps): React.JSX.Element {
  const [unavailable, setUnavailable] = useState(false);
  const [features] = useState(() => async (): Promise<FeatureBundle> => {
    let lastError: unknown;
    for (let attempt = 0; attempt < MAX_ATTEMPTS; attempt++) {
      try {
        return await loadFeatures();
      } catch (error) {
        lastError = error;
      }
    }
    console.error(
      'Animation features failed to load; rendering without entry animations.',
      lastError
    );
    setUnavailable(true);
    // LazyMotion has no rejection handler: keep it waiting instead.
    return new Promise<FeatureBundle>(() => {});
  });

  return (
    <LazyMotion features={features} strict>
      {unavailable ? (
        <MotionUnavailable key="motion-unavailable">{children}</MotionUnavailable>
      ) : (
        children
      )}
    </LazyMotion>
  );
}

interface ProvidersProps {
  children: React.ReactNode;
}

export function Providers({ children }: ProvidersProps) {
  const [queryClient] = useState(() => {
    const client = new QueryClient({
      defaultOptions: {
        queries: {
          staleTime: 5 * 60 * 1000,
          gcTime: 10 * 60 * 1000,
          retry: 3,
          retryDelay: (attemptIndex) =>
            Math.min(1000 * 2 ** attemptIndex, 30000),
          refetchOnWindowFocus: false,
        },
        mutations: {
          // Mutations are non-idempotent (creates) — a retried mutation
          // duplicates the create. Fail fast, surface the error (R6-M15).
          retry: 0,
          retryDelay: 1000,
        },
      },
    });
    // Expose to non-React modules (Zustand stores) for cross-cache
    // invalidation — see src/lib/query-client.ts.
    setAppQueryClient(client);
    return client;
  });

  return (
    <ThemeProvider attribute="class" defaultTheme="dark" enableSystem>
      <QueryClientProvider client={queryClient}>
        <AuthProvider>
          <StatsigClientProvider>
            <MotionProvider>{children}</MotionProvider>
            <Toaster
              position="top-right"
              toastOptions={{
                duration: 4000,
                style: {
                  background: 'hsl(var(--card))',
                  color: 'hsl(var(--card-foreground))',
                  border: '1px solid hsl(var(--border))',
                },
              }}
            />
          </StatsigClientProvider>
        </AuthProvider>
      </QueryClientProvider>
    </ThemeProvider>
  );
}

export default Providers;
