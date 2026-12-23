import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { RetrievalChunks, type RetrievalChunk } from '../retrieval-chunks';

function chunk(id: string, score: number): RetrievalChunk {
  return {
    id,
    source: `Source ${id}`,
    locator: 'p. 1',
    score,
    text: `Passage ${id}`,
  };
}

function renderChunks(chunks: RetrievalChunk[]): HTMLElement {
  const { container } = render(
    <RetrievalChunks
      query="rag hallucination"
      chunks={chunks}
      visibleCount={chunks.length}
      searching={false}
    />
  );
  return container;
}

describe('RetrievalChunks score display', () => {
  it('shows the score and its bar for a similarity', () => {
    const container = renderChunks([chunk('a', 0.91)]);

    expect(screen.getByText('0.91')).toBeInTheDocument();
    expect(
      container.querySelectorAll('[data-slot="retrieval-score-bar"]')
    ).toHaveLength(1);
  });

  it('keeps a keyword hit, without a score or a bar', () => {
    // The backend stores 0 for a keyword rank; older messages carry the raw
    // rank. Neither is a similarity.
    const container = renderChunks([chunk('zero', 0), chunk('rank', 172)]);

    expect(screen.getByText('Source zero')).toBeInTheDocument();
    expect(screen.getByText('Source rank')).toBeInTheDocument();
    expect(container).not.toHaveTextContent('0.00');
    expect(container).not.toHaveTextContent('172');
    expect(
      container.querySelectorAll('[data-slot="retrieval-score-bar"]')
    ).toHaveLength(0);
  });
});
