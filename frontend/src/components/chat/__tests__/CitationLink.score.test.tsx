import { describe, expect, it } from 'vitest';
import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { CitationLink } from '../CitationLink';

async function openPreview(score: number): Promise<void> {
  render(
    <CitationLink
      citationNumber={1}
      citation={{
        documentId: 'doc-1',
        title: 'Paper A',
        source: 'arxiv',
        score,
      }}
    />
  );
  fireEvent.focus(screen.getByRole('button', { name: 'Source 1: Paper A' }));
  await screen.findByRole('heading', { name: 'Paper A' });
}

describe('CitationLink score badge', () => {
  it('shows a similarity score as a percentage', async () => {
    await openPreview(0.83);
    expect(screen.getByText('83%')).toBeInTheDocument();
  });

  it.each([172, 0])('shows no percentage for score %s', async (score) => {
    await openPreview(score);
    expect(screen.queryByText(/%/)).toBeNull();
    // The rest of the preview is unaffected.
    expect(screen.getByText('arxiv')).toBeInTheDocument();
  });
});
