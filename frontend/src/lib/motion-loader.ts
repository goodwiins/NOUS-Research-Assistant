import type { FeatureBundle } from 'framer-motion';

import { staticFeatures } from '@/lib/motion-fallback';

type LoadFeatures = () => Promise<FeatureBundle>;

/** Waits before the 2nd and 3rd attempt at a feature chunk. */
const RETRY_DELAYS_MS = [250, 1000];

/**
 * How long `m.*` content may wait at its `initial` style for the chunk. A
 * request that stalls without failing would otherwise keep it there.
 */
const DEADLINE_MS = 5000;

interface FeatureLoaderOptions {
  /** What to use when every attempt fails or the deadline passes. */
  fallback?: LoadFeatures;
  retryDelaysMs?: readonly number[];
  deadlineMs?: number;
}

/**
 * Wraps a feature-chunk import for `<LazyMotion features={...}>`.
 *
 * The load starts once and every call shares it, so `preloadFeatures` can
 * start it before React mounts. A failed import is retried after each delay
 * in `retryDelaysMs`. If every attempt fails, or no attempt has succeeded
 * `deadlineMs` after the load started, the loader logs it and resolves with
 * `fallback`, by default `staticFeatures`, which shows every `m.*` element at
 * its `animate` state in place. A chunk that arrives after the deadline is
 * not used. It never rejects: LazyMotion has no rejection handler.
 */
export function createFeatureLoader(
  load: LoadFeatures,
  {
    fallback = () => Promise.resolve(staticFeatures),
    retryDelaysMs = RETRY_DELAYS_MS,
    deadlineMs = DEADLINE_MS,
  }: FeatureLoaderOptions = {}
): LoadFeatures {
  let pending: Promise<FeatureBundle> | undefined;
  const attempt = async (): Promise<FeatureBundle> => {
    let lastError: unknown;
    for (let index = 0; ; index++) {
      try {
        return await load();
      } catch (error) {
        lastError = error;
      }
      if (index >= retryDelaysMs.length) break;
      await new Promise((resolve) => setTimeout(resolve, retryDelaysMs[index]));
    }
    console.error(
      'Animation features failed to load; using the fallback.',
      lastError
    );
    return fallback();
  };
  const attemptWithDeadline = (): Promise<FeatureBundle> =>
    new Promise((resolve) => {
      const timer = setTimeout(() => {
        console.error(
          `Animation features did not load within ${deadlineMs} ms; using the fallback.`
        );
        resolve(fallback());
      }, deadlineMs);
      void attempt().then((features) => {
        clearTimeout(timer);
        resolve(features);
      });
    });
  return () => {
    pending ??= attemptWithDeadline();
    return pending;
  };
}

/**
 * Starts a loader in the browser as soon as its module evaluates, so the
 * chunk downloads alongside the route's own JavaScript instead of after
 * hydration, and `m.*` content does not wait at its `initial` style.
 */
export function preloadFeatures(loader: LoadFeatures): void {
  if (typeof window !== 'undefined') void loader();
}

/** The app-wide feature set (`domAnimation`), loaded by app/providers.tsx. */
export const loadMotionFeatures = createFeatureLoader(() =>
  import('@/lib/motion-features').then((mod) => mod.default)
);

/**
 * `domMax`, for the components that animate `layout`. It waits for the
 * app-wide load: if that fell back to `staticFeatures`, this subtree renders
 * statically too instead of mixing renderers in one tree. If only the domMax
 * chunk fails, the subtree keeps `domAnimation` and loses only its layout
 * animations.
 */
export const loadMaxMotionFeatures = createFeatureLoader(
  async () => {
    const features = await loadMotionFeatures();
    if (features === staticFeatures) return features;
    return import('@/lib/motion-features-max').then((mod) => mod.default);
  },
  { fallback: loadMotionFeatures }
);
