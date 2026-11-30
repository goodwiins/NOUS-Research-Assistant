'use client';

import {
  AnimatePresence as FramerAnimatePresence,
  PresenceContext,
  type AnimatePresenceProps,
  type PresenceContextProps,
} from 'framer-motion';
import React, { createContext, useContext } from 'react';

/**
 * What the app renders when framer-motion's features never load (see
 * `MotionProvider` in app/providers.tsx).
 *
 * Without features an `m.*` element never animates: it keeps the style it
 * computed when it mounted. framer-motion computes that style from `animate`
 * instead of `initial` when the nearest PresenceContext has `initial: false`.
 * This presence is always present and registers nothing, so exits finish at
 * once.
 */
const STATIC_PRESENCE: PresenceContextProps = {
  id: 'motion-unavailable',
  isPresent: true,
  initial: false,
  register: () => () => {},
};

const MotionUnavailableContext = createContext(false);

/** Renders `children` with every `m.*` element at its `animate` state. */
export function MotionUnavailable({
  children,
}: {
  children: React.ReactNode;
}): React.JSX.Element {
  return (
    <MotionUnavailableContext.Provider value={true}>
      <PresenceContext.Provider value={STATIC_PRESENCE}>
        {children}
      </PresenceContext.Provider>
    </MotionUnavailableContext.Provider>
  );
}

/**
 * framer-motion's `AnimatePresence`, except under `MotionUnavailable`. There
 * it keeps the static presence, which a nested `AnimatePresence` would
 * otherwise replace with one that starts its children at `initial`.
 */
export function AnimatePresence(
  props: AnimatePresenceProps & { children?: React.ReactNode }
): React.JSX.Element {
  const unavailable = useContext(MotionUnavailableContext);
  if (unavailable) {
    return <>{props.children}</>;
  }
  return <FramerAnimatePresence {...props} />;
}
