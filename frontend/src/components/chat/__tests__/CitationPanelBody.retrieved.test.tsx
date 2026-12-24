/**
 * The side panel for one answer's sources: what it says about a set the
 * answer did not cite, and which source it opens when another one is picked.
 */

import { describe, expect, it } from 'vitest';
import React from 'react';
import { render, screen } from '@testing-library/react';

import { CitationPanelBody } from '../CitationPanelBody';
import type { Citation } from '@/utils/citationParser';

const first: Citation = {
  documentId: 'doc-1',
  title: 'Attention Is All You Need',
  content: 'The Transformer follows this overall architecture.',
  score: 0.9,
};
const second: Citation = {
  documentId: 'doc-2',
  title: 'Retrieval-Augmented Generation',
  content: 'We combine a parametric and a non-parametric memory.',
  score: 0.6,
};

function isExpanded(documentId: string): boolean {
  return (
    document
      .getElementById(`src-${documentId}`)
      ?.getAttribute('aria-expanded') === 'true'
  );
}

describe('CitationPanelBody footer', () => {
  it('keeps the retrieved-only note when the answer has a retrieval trace', () => {
    render(
      <CitationPanelBody
        citations={[{ ...first, retrievedOnly: true }]}
        diagnosticsTraceId="trace-1"
      />
    );

    expect(
      screen.getByText('Retrieved for this answer, not cited in it')
    ).toBeInTheDocument();
    expect(
      screen.getByRole('link', { name: /View retrieval trace/ })
    ).toHaveAttribute('href', '/diagnostics?trace=trace-1');
  });

  it('shows only the trace link for cited sources with a trace', () => {
    render(<CitationPanelBody citations={[first]} diagnosticsTraceId="t" />);

    expect(
      screen.getByRole('link', { name: /View retrieval trace/ })
    ).toBeInTheDocument();
    expect(screen.queryByText('Grounded in your sources')).toBeNull();
    expect(
      screen.queryByText('Retrieved for this answer, not cited in it')
    ).toBeNull();
  });
});

describe('CitationPanelBody active source', () => {
  it('opens the newly picked source when the set of sources is the same', () => {
    // Every row of one reply passes the same array, so only the active id
    // changes between two clicks.
    const citations = [first, second];
    const { rerender } = render(
      <CitationPanelBody citations={citations} activeCitationId="doc-1" />
    );
    expect(isExpanded('doc-1')).toBe(true);
    expect(isExpanded('doc-2')).toBe(false);

    rerender(
      <CitationPanelBody citations={citations} activeCitationId="doc-2" />
    );

    expect(isExpanded('doc-2')).toBe(true);
    expect(isExpanded('doc-1')).toBe(false);
  });
});
