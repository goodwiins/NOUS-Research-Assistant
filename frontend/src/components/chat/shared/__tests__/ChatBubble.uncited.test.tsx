/**
 * The legacy bubble follows the same source policy as the assistant-ui
 * renderer: "Sources" lists what the answer cited, and everything else the
 * backend attached sits in the collapsed "Retrieved, not cited" group.
 */

import { describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';

import { ChatBubble } from '../ChatBubble';

vi.mock('../../CitationRenderer', () => ({
  CitationRenderer: ({ content }: { content: string }) => <p>{content}</p>,
}));

const citations = [
  { documentId: 'd1', title: 'Attention Is All You Need', score: 0.9 },
  { documentId: 'd2', title: 'EJ1172284', score: 172 },
];

describe('ChatBubble sources the answer did not cite', () => {
  it('lists cited sources and collapses the rest', () => {
    render(
      <ChatBubble
        message={{
          id: 'msg-1',
          role: 'assistant',
          content: 'Transformers use attention [Doc 1].',
          timestamp: Date.now(),
          citations,
        }}
        index={0}
      />
    );

    expect(
      within(screen.getByRole('list')).getAllByRole('listitem')
    ).toHaveLength(1);
    expect(
      screen.getByRole('button', { name: /Retrieved, not cited \(1\)/ })
    ).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByText('EJ1172284')).not.toBeVisible();
  });

  it('shows no "Sources" heading when the answer cites none', () => {
    render(
      <ChatBubble
        message={{
          id: 'msg-1',
          role: 'assistant',
          content: 'I have no papers to cite.',
          timestamp: Date.now(),
          citations,
        }}
        index={0}
      />
    );

    expect(screen.queryByText('Sources')).toBeNull();
    expect(
      screen.getByRole('button', { name: /Retrieved, not cited \(2\)/ })
    ).toHaveAttribute('aria-expanded', 'false');
  });
});
