import { describe, expect, it } from 'vitest';
import {
  formatCitationPreview,
  getScoreColor,
  type Citation,
} from '@/utils/citationParser';

function citation(score: number): Citation {
  return { documentId: 'doc-1', title: 'Paper A', score };
}

describe('formatCitationPreview', () => {
  it('includes the relevance of a similarity score', () => {
    expect(formatCitationPreview(citation(0.83))).toBe(
      'Paper A (83% relevance)'
    );
  });

  it.each([172, 0])('shows only the title for score %s', (score) => {
    expect(formatCitationPreview(citation(score))).toBe('Paper A');
  });
});

describe('getScoreColor', () => {
  it.each([
    [1, 'text-green-500'],
    [0.8, 'text-green-500'],
    [0.6, 'text-yellow-500'],
    [0.4, 'text-orange-500'],
    [0.1, 'text-red-500'],
    [0.004, 'text-red-500'],
  ])('keeps the tier of the valid score %s', (score, expected) => {
    expect(getScoreColor(score)).toBe(expected);
  });

  it.each([172, 1.01, 0, -0.2, NaN, Infinity])(
    'is neutral for %s, which is not a similarity',
    (score) => {
      expect(getScoreColor(score)).toBe('text-muted-foreground');
    }
  );
});
