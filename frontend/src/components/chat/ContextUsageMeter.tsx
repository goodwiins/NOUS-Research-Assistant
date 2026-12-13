'use client';

import type { ReactElement } from 'react';

import { formatTokenCount } from '@/components/chat/shared/ToolStrip';
import { useChatStore } from '@/store/chat-store';

/** Short chats keep a clean composer: the meter shows from half the budget. */
const METER_MIN_PERCENT = 50;

/**
 * Composer-footer reading of the current thread's context window, from the
 * stream's `context.usage` / `context.compacted` frames. Shows the history
 * against its budget once it is at least half full, and an inline notice once
 * older tool results were summarized. Renders nothing without a reading.
 */
export function ContextUsageMeter(): ReactElement | null {
  const entry = useChatStore((state) =>
    state.currentThreadId
      ? state.contextUsage[state.currentThreadId]
      : undefined
  );
  if (!entry) return null;

  const percent =
    entry.budget > 0
      ? Math.round(Math.min(entry.used / entry.budget, 1) * 100)
      : 0;
  const showMeter = entry.budget > 0 && percent >= METER_MIN_PERCENT;
  const showNotice = entry.compaction !== null;
  if (!showMeter && !showNotice) return null;

  return (
    <div
      data-testid="context-usage"
      className="flex flex-wrap items-center justify-end gap-x-3 gap-y-1 px-3 sm:px-5 pt-1.5 font-nous-mono text-[12px] tabular-nums"
      style={{
        background: 'var(--nous-bg-1)',
        color: 'var(--nous-fg-3)',
        letterSpacing: '0.04em',
      }}
    >
      {showNotice && <span role="status">Older tool results summarized</span>}
      {showMeter && (
        <div
          role="meter"
          aria-label="Context usage"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
          className="inline-flex items-center gap-2 whitespace-nowrap"
        >
          <span>{`Context ${formatTokenCount(entry.used)} / ${formatTokenCount(entry.budget)}`}</span>
          <span
            aria-hidden="true"
            className="block rounded-sm overflow-hidden"
            style={{
              width: '36px',
              height: '3px',
              background: 'var(--nous-border-1)',
            }}
          >
            <span
              className="block h-full w-full origin-left rounded-sm"
              style={{
                transform: `scaleX(${percent / 100})`,
                background: 'var(--nous-sol)',
              }}
            />
          </span>
        </div>
      )}
    </div>
  );
}
