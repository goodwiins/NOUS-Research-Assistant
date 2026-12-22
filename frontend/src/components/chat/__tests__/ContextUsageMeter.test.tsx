import { act, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it } from 'vitest';

import { ContextUsageMeter } from '@/components/chat/ContextUsageMeter';
import { useChatStore } from '@/store/chat-store';

const THREAD_ID = 'thread-T';
const COMPACTION = { round: 1, tokensBefore: 9000, tokensAfter: 800 };

function seed(
  entry: {
    used: number;
    budget: number;
    reserved: number;
    compaction: typeof COMPACTION | null;
  } | null
): void {
  useChatStore.setState({
    currentThreadId: THREAD_ID,
    contextUsage: entry ? { [THREAD_ID]: entry } : {},
  });
}

describe('ContextUsageMeter', () => {
  beforeEach(() => {
    useChatStore.getState().reset();
  });

  it('shows used / budget as a meter at half the budget', () => {
    seed({ used: 12000, budget: 24000, reserved: 1500, compaction: null });
    render(<ContextUsageMeter />);

    const meter = screen.getByRole('meter', { name: 'Context usage' });
    expect(meter).toHaveAttribute('aria-valuenow', '50');
    expect(meter).toHaveAttribute('aria-valuemin', '0');
    expect(meter).toHaveAttribute('aria-valuemax', '100');
    expect(meter).toHaveTextContent('Context 12k / 24k');
    expect(
      screen.queryByText('Older tool results summarized')
    ).not.toBeInTheDocument();
  });

  it('renders nothing below half the budget without a compaction', () => {
    seed({ used: 6000, budget: 24000, reserved: 1500, compaction: null });
    const { container } = render(<ContextUsageMeter />);

    expect(container).toBeEmptyDOMElement();
  });

  it('caps the meter at 100 when the history exceeds the budget', () => {
    seed({ used: 30000, budget: 24000, reserved: 1500, compaction: null });
    render(<ContextUsageMeter />);

    expect(
      screen.getByRole('meter', { name: 'Context usage' })
    ).toHaveAttribute('aria-valuenow', '100');
  });

  it('shows the compaction notice without the meter below half', () => {
    seed({ used: 6000, budget: 24000, reserved: 1500, compaction: COMPACTION });
    render(<ContextUsageMeter />);

    expect(screen.getByRole('status')).toHaveTextContent(
      'Older tool results summarized'
    );
    expect(screen.queryByRole('meter')).not.toBeInTheDocument();
  });

  it('shows the notice alone when a compaction came before any reading', () => {
    seed({ used: 0, budget: 0, reserved: 0, compaction: COMPACTION });
    render(<ContextUsageMeter />);

    expect(screen.getByRole('status')).toHaveTextContent(
      'Older tool results summarized'
    );
    expect(screen.queryByRole('meter')).not.toBeInTheDocument();
  });

  it('renders nothing when the thread has no entry', () => {
    seed(null);
    const { container } = render(<ContextUsageMeter />);

    expect(container).toBeEmptyDOMElement();
  });

  it('shows only the current thread reading', () => {
    useChatStore.setState({
      currentThreadId: 'thread-other',
      contextUsage: {
        [THREAD_ID]: {
          used: 20000,
          budget: 24000,
          reserved: 0,
          compaction: COMPACTION,
        },
      },
    });
    const { container } = render(<ContextUsageMeter />);
    expect(container).toBeEmptyDOMElement();

    act(() => {
      useChatStore.setState({ currentThreadId: THREAD_ID });
    });
    expect(screen.getByRole('meter')).toHaveAttribute('aria-valuenow', '83');
  });
});
