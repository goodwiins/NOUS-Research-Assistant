import { describe, expect, it } from 'vitest';
import React from 'react';
import { render, screen } from '@testing-library/react';
import { NousSourceCard } from '../../../../app/components/nous/nous-source-card';

function renderCard(score: number): void {
  render(
    <NousSourceCard
      title="Paper A"
      excerpt="An excerpt."
      source="paper-a.pdf"
      score={score}
      citationIndex={1}
    />
  );
}

describe('NousSourceCard score pill', () => {
  it('shows a similarity score as a percentage', () => {
    renderCard(0.83);
    expect(screen.getByText('83%')).toBeInTheDocument();
  });

  it.each([172, 0])('shows no percentage for score %s', (score) => {
    renderCard(score);
    expect(screen.getByText('Paper A')).toBeInTheDocument();
    expect(screen.queryByText(/%/)).toBeNull();
  });
});
