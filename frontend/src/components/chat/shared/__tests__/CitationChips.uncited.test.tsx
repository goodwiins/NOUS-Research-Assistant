/**
 * Sources the answer did not cite.
 *
 * "Sources" under a reply means sources an inline marker in the answer points
 * at. Everything else the backend attached was only retrieved: it stays
 * reachable, in a collapsed "Retrieved, not cited" group, and is never
 * numbered or presented as a source of the answer.
 */

import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';

import { CitationChips, partitionCitations } from '../CitationChips';
import type { Citation } from '@/utils/citationParser';

const attention: Citation = {
  documentId: 'doc-1',
  title: 'Attention Is All You Need',
  score: 0.91,
  content: 'The Transformer follows this overall architecture.',
};
const rag: Citation = {
  documentId: 'doc-2',
  title: 'Retrieval-Augmented Generation',
  score: 0.62,
  content: 'We combine a parametric and a non-parametric memory.',
};
const attentionSecondChunk: Citation = {
  documentId: 'doc-1',
  title: 'Attention Is All You Need',
  score: 0.55,
  content: 'Self-attention layers connect all positions.',
};
const unrelated: Citation = {
  documentId: 'doc-3',
  title: 'EJ1172284',
  score: 172,
  content: 'A study of classroom seating.',
};

describe('partitionCitations', () => {
  it('splits attached sources into cited and retrieved-only', () => {
    const { cited, uncited } = partitionCitations('Transformers [Doc 1].', [
      attention,
      rag,
      unrelated,
    ]);

    expect(cited).toEqual([attention]);
    expect(uncited.map((c) => c.documentId)).toEqual(['doc-2', 'doc-3']);
  });

  it('marks retrieved-only sources so later views do not call them sources of the answer', () => {
    const { cited, uncited } = partitionCitations('Transformers [Doc 1].', [
      attention,
      rag,
    ]);

    expect(uncited.every((c) => c.retrievedOnly === true)).toBe(true);
    expect(cited.some((c) => c.retrievedOnly)).toBe(false);
  });

  it('does not list another passage of a cited document as retrieved-only', () => {
    const { uncited } = partitionCitations('Transformers [Doc 1].', [
      attention,
      rag,
      attentionSecondChunk,
    ]);

    expect(uncited.map((c) => c.documentId)).toEqual(['doc-2']);
  });

  it('keeps every passage of a retrieved-only document, so the side panel can show them all', () => {
    const { uncited } = partitionCitations('Memory [Doc 2].', [
      attention,
      rag,
      attentionSecondChunk,
    ]);

    expect(uncited.map((c) => c.content)).toEqual([
      attention.content,
      attentionSecondChunk.content,
    ]);
    expect(uncited.every((c) => c.retrievedOnly === true)).toBe(true);
  });

  it('keeps a cited source under "Sources" when an earlier source is missing from the list', () => {
    // Sources 1-3 were attached and the answer cited source 2. Source 1 was
    // deleted later, so the reloaded list starts at source 2.
    const second = { ...rag, sourcePosition: 2 };
    const third = { ...unrelated, sourcePosition: 3 };

    const { cited, uncited } = partitionCitations('RAG [Doc 2].', [
      second,
      third,
    ]);

    expect(cited).toEqual([second]);
    expect(uncited.map((c) => c.documentId)).toEqual(['doc-3']);
  });

  it('cites nothing for a marker whose source is missing or past the end', () => {
    const second = { ...rag, sourcePosition: 2 };
    const third = { ...unrelated, sourcePosition: 3 };

    for (const content of ['Gone [Doc 1].', 'Never there [Doc 9].']) {
      const { cited, uncited } = partitionCitations(content, [second, third]);

      expect(cited).toEqual([]);
      expect(uncited.map((c) => c.documentId)).toEqual(['doc-2', 'doc-3']);
    }
  });

  it('treats every attached source as retrieved-only when the answer cites none', () => {
    const { cited, uncited } = partitionCitations('No markers here.', [
      attention,
      unrelated,
    ]);

    expect(cited).toEqual([]);
    expect(uncited.map((c) => c.documentId)).toEqual(['doc-1', 'doc-3']);
  });
});

describe('CitationChips retrieved, not cited group', () => {
  const uncited = partitionCitations('Transformers [Doc 1].', [
    attention,
    rag,
    unrelated,
  ]).uncited;

  it('keeps retrieved-only sources collapsed below the cited ones', () => {
    render(<CitationChips citations={[attention]} uncited={uncited} />);

    const toggle = screen.getByRole('button', {
      name: /Retrieved, not cited \(2\)/,
    });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByText('EJ1172284')).not.toBeVisible();
    // The cited list is unchanged: one numbered row.
    expect(
      within(screen.getByRole('list')).getAllByRole('listitem')
    ).toHaveLength(1);
  });

  it('shows the retrieved-only sources, without numerals, when opened', () => {
    render(<CitationChips citations={[attention]} uncited={uncited} />);

    fireEvent.click(
      screen.getByRole('button', { name: /Retrieved, not cited/ })
    );

    const toggle = screen.getByRole('button', { name: /Retrieved, not cited/ });
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    const group = document.getElementById(
      toggle.getAttribute('aria-controls') as string
    ) as HTMLElement;
    expect(group).toBeVisible();
    const rows = within(group).getAllByRole('listitem');
    expect(rows).toHaveLength(2);
    expect(within(rows[1]).getByText('EJ1172284')).toBeVisible();
    // A numeral belongs to an inline marker; these sources have none.
    expect(within(group).queryByText(/^\d+$/)).toBeNull();
  });

  it('gives the disclosure and each row a 44px touch target', () => {
    render(<CitationChips citations={[attention]} uncited={[rag]} />);

    const disclosure = screen.getByRole('button', {
      name: /Retrieved, not cited/,
    });
    expect(disclosure).toHaveClass('min-h-11');
    fireEvent.click(disclosure);
    expect(
      screen.getByRole('button', { name: /Retrieval-Augmented Generation/ })
    ).toHaveClass('min-h-11');
  });

  it('collapses again on a second press', () => {
    render(<CitationChips citations={[attention]} uncited={uncited} />);
    const toggle = screen.getByRole('button', { name: /Retrieved, not cited/ });

    fireEvent.click(toggle);
    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByText('EJ1172284')).not.toBeVisible();
  });

  it('shows no "Sources" heading when the answer cited nothing', () => {
    const none = partitionCitations('No markers here.', [attention, unrelated]);
    render(<CitationChips citations={none.cited} uncited={none.uncited} />);

    expect(screen.queryByText('Sources')).toBeNull();
    expect(screen.queryByRole('region', { name: 'Sources' })).toBeNull();
    expect(
      screen.getByRole('button', { name: /Retrieved, not cited \(2\)/ })
    ).toHaveAttribute('aria-expanded', 'false');
  });

  it('opens a retrieved-only source with the retrieved-only set, not the cited one', () => {
    const onCitationClick = vi.fn();
    render(
      <CitationChips
        citations={[attention]}
        uncited={uncited}
        diagnosticsTraceId="trace-1"
        onCitationClick={onCitationClick}
      />
    );

    fireEvent.click(
      screen.getByRole('button', { name: /Retrieved, not cited/ })
    );
    fireEvent.click(screen.getByRole('button', { name: /EJ1172284/ }));

    expect(onCitationClick).toHaveBeenCalledWith(
      uncited,
      uncited[1],
      'trace-1'
    );
  });

  it('shows one row per retrieved-only document and opens it with all of its passages', () => {
    const onCitationClick = vi.fn();
    const twoPassages = partitionCitations('Memory [Doc 2].', [
      attention,
      rag,
      attentionSecondChunk,
    ]).uncited;
    render(
      <CitationChips
        citations={[rag]}
        uncited={twoPassages}
        onCitationClick={onCitationClick}
      />
    );

    const toggle = screen.getByRole('button', {
      name: /Retrieved, not cited \(1\)/,
    });
    fireEvent.click(toggle);
    const group = document.getElementById(
      toggle.getAttribute('aria-controls') as string
    ) as HTMLElement;
    expect(within(group).getAllByRole('listitem')).toHaveLength(1);

    fireEvent.click(
      within(group).getByRole('button', { name: /Attention Is All You Need/ })
    );

    const [set] = onCitationClick.mock.calls[0];
    expect(set).toHaveLength(2);
  });

  it('renders no group when every attached source was cited', () => {
    render(<CitationChips citations={[attention]} uncited={[]} />);

    expect(
      screen.queryByRole('button', { name: /Retrieved, not cited/ })
    ).toBeNull();
  });

  it('renders nothing when there are no sources of either kind', () => {
    const { container } = render(<CitationChips citations={[]} uncited={[]} />);

    expect(container).toBeEmptyDOMElement();
  });
});
