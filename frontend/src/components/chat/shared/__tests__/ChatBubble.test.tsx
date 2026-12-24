import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { ChatBubble } from '../ChatBubble';

vi.mock('../../CitationRenderer', () => ({
  CitationRenderer: ({ content }: { content: string }) => <p>{content}</p>,
}));

describe('ChatBubble', () => {
  it('renders user message content', () => {
    render(
      <ChatBubble
        message={{
          role: 'user',
          content: 'How does this work?',
          timestamp: Date.now(),
        }}
        index={0}
      />
    );

    expect(screen.getByText('How does this work?')).toBeInTheDocument();
  });

  it('renders streaming cursor for assistant streaming state', () => {
    const { container } = render(
      <ChatBubble
        message={{
          role: 'assistant',
          content: '',
          timestamp: Date.now(),
        }}
        index={0}
        isStreaming
        streamingContent="Partial response"
      />
    );

    expect(
      container.querySelector('[data-testid="streaming-cursor"]')
    ).toBeInTheDocument();
  });

  it('announces the thinking state through the pill, not the matrix', () => {
    const { container } = render(
      <ChatBubble
        message={{ role: 'assistant', content: '', timestamp: Date.now() }}
        index={0}
        isStreaming
        thinkingLabel="Retrieving"
      />
    );

    // The pill is the live region; the nine-cell figure is decorative, so a
    // screen reader hears the phase once rather than reading the grid.
    const pill = screen.getByRole('status');
    expect(pill).toHaveTextContent('Retrieving');
    expect(pill.getAttribute('aria-live')).toBe('polite');
    expect(container.querySelectorAll('.nous-matrix-cell')).toHaveLength(9);
    expect(
      container.querySelector('[aria-hidden="true"] .nous-matrix-cell')
    ).not.toBeNull();
  });

  it('invokes citation click handler from citation chips', () => {
    const onCitationClick = vi.fn();
    const citations = [
      {
        documentId: 'doc-1',
        title: 'A Foundational Paper',
        score: 0.91,
      },
    ];

    render(
      <ChatBubble
        message={{
          role: 'assistant',
          content: 'See source [1] for details.',
          timestamp: Date.now(),
          citations,
        }}
        index={0}
        onCitationClick={onCitationClick}
      />
    );

    fireEvent.click(
      screen.getByRole('button', { name: /a foundational paper/i })
    );

    expect(onCitationClick).toHaveBeenCalledTimes(1);
    expect(onCitationClick).toHaveBeenCalledWith(
      citations,
      citations[0],
      undefined
    );
  });

  it('keeps attached sources reachable, as retrieved-only, when the assistant text has no inline citations', () => {
    render(
      <ChatBubble
        message={{
          role: 'assistant',
          content: 'Hello! How can I assist you today?',
          timestamp: Date.now(),
          citations: [
            {
              documentId: 'doc-1',
              title: 'A Foundational Paper',
              score: 0.91,
            },
          ],
        }}
        index={0}
      />
    );

    // Not under "Sources": the answer cited nothing.
    expect(screen.queryByText('Sources')).toBeNull();
    fireEvent.click(
      screen.getByRole('button', { name: /Retrieved, not cited \(1\)/ })
    );

    expect(
      screen.getByRole('button', { name: /a foundational paper/i })
    ).toBeInTheDocument();
  });

  it('shows a Stopped marker when the response was stopped mid-stream', () => {
    render(
      <ChatBubble
        message={{
          role: 'assistant',
          content: 'Partial answer that was cut off',
          timestamp: Date.now(),
          metadata: { stopped: true },
        }}
        index={0}
      />
    );

    expect(screen.getByText('Stopped')).toBeInTheDocument();
    expect(
      screen.getByText('Partial answer that was cut off')
    ).toBeInTheDocument();
  });

  it('does not show a Stopped marker for a normal response', () => {
    render(
      <ChatBubble
        message={{
          role: 'assistant',
          content: 'A complete answer',
          timestamp: Date.now(),
          metadata: { responseTimeMs: 1200 },
        }}
        index={0}
      />
    );

    expect(screen.queryByText('Stopped')).not.toBeInTheDocument();
  });

  it('renders per-turn token usage when present', () => {
    render(
      <ChatBubble
        message={{
          role: 'assistant',
          content: 'An answer',
          timestamp: Date.now(),
          metadata: { tokenUsage: { input: 1234, output: 340 } },
        }}
        index={0}
      />
    );

    expect(screen.getByText(/1\.2k in/)).toBeInTheDocument();
    expect(screen.getByText(/340 out/)).toBeInTheDocument();
  });

  it('does not render token usage when absent', () => {
    render(
      <ChatBubble
        message={{
          role: 'assistant',
          content: 'An answer',
          timestamp: Date.now(),
          metadata: { responseTimeMs: 1200 },
        }}
        index={0}
      />
    );

    expect(screen.queryByText(/ in ·/)).not.toBeInTheDocument();
  });
});
