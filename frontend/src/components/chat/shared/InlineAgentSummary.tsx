'use client';

import { useAgentActivityStore } from '@/store/agentActivityStore';
import { cn } from '@/lib/utils';
import { toolStatusLabel } from '@/components/context-rail/toolLabels';
import { ChevronRight, Wrench } from 'lucide-react';
import { useState } from 'react';

interface InlineAgentSummaryProps {
  threadId: string | null;
  /** Only show when the bubble is the latest assistant message (optional gating). */
  show?: boolean;
}

/**
 * A collapsed, Cowork-style inline summary of agent steps, shown directly
 * above an assistant message bubble. Expands to reveal the tool list.
 *
 * Reads from the same `agentActivityStore` that powers the side-rail
 * `AgentActivityPanel`, so the two stay in sync.
 */
export function InlineAgentSummary({
  threadId,
  show = true,
}: InlineAgentSummaryProps) {
  const run = useAgentActivityStore((s) =>
    threadId ? s.runs[threadId] : undefined
  );
  const [open, setOpen] = useState(false);

  if (!show || !run || run.steps.length === 0) return null;

  const activeSteps = run.steps.filter((s) => s.status === 'active');
  const done = run.steps.filter((s) => s.status === 'done').length;
  const errored = run.steps.filter((s) => s.status === 'error').length;
  const incomplete = run.steps.filter((s) => s.status === 'incomplete').length;
  const total = run.steps.length;
  const latestActive = activeSteps[activeSteps.length - 1];

  // Quiet plain-present-tense narration while running; honest counts on
  // completion. Single active step gets its own microcopy line so the
  // reader sees what the agent is doing right now, not just how many.
  const summary =
    run.state === 'done'
      ? `Used ${total} ${total === 1 ? 'tool' : 'tools'}${
          incomplete > 0 ? ` · ${incomplete} status unavailable` : ''
        }`
      : run.state === 'error'
        ? `Used ${total} ${total === 1 ? 'tool' : 'tools'} · ${errored} failed`
        : run.state === 'stopped'
          ? `Stopped · ${done}/${total} complete`
          : latestActive
            ? toolStatusLabel(latestActive.tool, 'active')
            : `${done}/${total} complete`;

  return (
    <div className="ml-4 mb-2">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className={cn(
          'group inline-flex min-h-11 items-center gap-2 rounded-lg border px-2.5 py-1 text-[11px] transition-colors',
          'border-(--nous-border-1) bg-(--nous-bg-2)/60',
          'text-(--nous-fg-3) hover:text-(--nous-fg-1)',
          'hover:border-(--nous-sol)/30'
        )}
        style={{ fontFamily: 'var(--nous-font-ui)' }}
        aria-expanded={open}
        aria-label={open ? 'Hide agent steps' : `Show agent steps: ${summary}`}
      >
        <Wrench
          className={cn(
            'h-3 w-3 shrink-0',
            run.state === 'running' && activeSteps.length > 0
              ? 'animate-pulse text-(--nous-sol)'
              : run.state === 'error'
                ? 'text-(--nous-mars)'
                : 'text-(--nous-fg-3)'
          )}
        />
        <span>{summary}</span>
        <ChevronRight
          className={cn(
            'h-3 w-3 shrink-0 transition-transform',
            open && 'rotate-90'
          )}
        />
      </button>

      {open && (
        <ul
          className="mt-2 ml-1 space-y-1"
          style={{ fontFamily: 'var(--nous-font-ui)' }}
        >
          {run.steps.map((step) => (
            <li key={step.id} className="flex items-center gap-2 text-[11px]">
              <span
                aria-hidden
                className={cn(
                  'h-1.5 w-1.5 shrink-0 rounded-full',
                  step.status === 'active' && 'animate-pulse bg-(--nous-sol)',
                  step.status === 'done' && 'bg-(--nous-sol)/60',
                  step.status === 'error' && 'bg-(--nous-mars)',
                  (step.status === 'cancelled' ||
                    step.status === 'incomplete') &&
                    'bg-(--nous-border-2)'
                )}
              />
              <span className="text-(--nous-fg-3)">
                {toolStatusLabel(step.tool, step.status)}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
