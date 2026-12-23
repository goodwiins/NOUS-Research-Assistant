import { describe, expect, it } from 'vitest';
import { matchPercent } from '@/utils/matchScore';

describe('matchPercent', () => {
  it.each([
    [0.83, 83],
    [1, 100],
    [0.005, 1],
  ])('turns the similarity %s into %s percent', (score, expected) => {
    expect(matchPercent(score)).toBe(expected);
  });

  it.each([
    ['zero (not a retrieval similarity)', 0],
    ['a negative score', -0.2],
    ['a score just above 1', 1.01],
    ['a keyword rank', 172],
    ['NaN', NaN],
    ['Infinity', Infinity],
    ['null', null],
    ['undefined', undefined],
    ['a score that would round to 0%', 0.004],
  ])('returns null for %s', (_label, score) => {
    expect(matchPercent(score)).toBeNull();
  });
});
