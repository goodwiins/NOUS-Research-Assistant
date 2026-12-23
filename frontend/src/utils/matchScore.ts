/**
 * Convert a retrieval similarity to a whole match percentage.
 *
 * Only a finite score in (0, 1] is a similarity. Anything else is not: 0 means
 * "no retrieval similarity", and persisted messages can carry an unbounded
 * keyword rank (e.g. 172). Those return null so callers show no percentage,
 * rather than a clamped or misleading one. A score that would round to 0% also
 * returns null.
 *
 * @param score - The citation or retrieval score
 * @returns Percentage from 1 to 100, or null when none should be shown
 */
export function matchPercent(score: number | null | undefined): number | null {
  if (score == null || !(score > 0 && score <= 1)) return null;
  return Math.round(score * 100) || null;
}
