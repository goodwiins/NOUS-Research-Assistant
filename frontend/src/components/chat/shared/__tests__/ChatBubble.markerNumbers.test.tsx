/**
 * In the legacy bubble, an inline marker carries the number of its row in the
 * "Sources" list under the reply, not the number the model wrote.
 */

import { describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';

import { ChatBubble } from '../ChatBubble';

// The syntax highlighter is loaded via next/dynamic (ssr: false).
vi.mock('next/dynamic', () => ({
  default: () => {
    const MockHighlighter = ({
      children,
    }: {
      children?: React.ReactNode;
    }): React.ReactElement => <pre>{children}</pre>;
    return MockHighlighter;
  },
}));

const citations = [
  { documentId: 'd1', title: 'Attention Is All You Need', score: 0.9 },
  { documentId: 'd2', title: 'Retrieval-Augmented Generation', score: 0.6 },
];

describe('ChatBubble inline marker numbers', () => {
  it('numbers the marker like its row in the sources list', () => {
    render(
      <ChatBubble
        message={{
          id: 'msg-1',
          role: 'assistant',
          content: 'RAG adds retrieval [Doc 2].',
          timestamp: Date.now(),
          citations,
        }}
        index={0}
      />
    );

    // The only cited source is row 1 of the list.
    const rows = within(screen.getByRole('list')).getAllByRole('listitem');
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent('Retrieval-Augmented Generation');
    expect(
      screen.getByRole('button', {
        name: /^Source 1: Retrieval-Augmented Generation/,
      })
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Source 2/ })).toBeNull();
  });
});
