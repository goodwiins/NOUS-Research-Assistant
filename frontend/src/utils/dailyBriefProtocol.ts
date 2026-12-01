import type { ProtocolSnapshot } from '@/services/researchProtocolService';

export const DAILY_BRIEF_TEMPLATE_SOURCE = 'daily_research_brief';

/** Fixed record name: protocol names are unique per project. */
export const DAILY_BRIEF_PROTOCOL_NAME = 'Daily Research Brief protocol';

export const DAILY_BRIEF_AMENDMENT_REASON =
  'Daily Research Brief setup changed and was saved again.';

/** The protocol fields the brief lookup reads, from a list or query result. */
export interface DailyBriefProtocolCandidate {
  name: string;
  current_approved_version_id?: string | null;
  current_draft_version_id?: string | null;
  versions?: ReadonlyArray<{ id: string; blueprint_id: string }> | null;
}

/**
 * Find the Daily Research Brief's protocol: the record with the fixed name,
 * else (for a brief saved before the fixed name existed) the first protocol
 * whose approved version or draft is bound to the brief's saved blueprint.
 * Without a blueprint only the name matches.
 */
export function findDailyBriefProtocol<T extends DailyBriefProtocolCandidate>(
  protocols: readonly T[],
  blueprintId?: string | null
): T | undefined {
  const named = protocols.find(
    (candidate) => candidate.name === DAILY_BRIEF_PROTOCOL_NAME
  );
  if (named || !blueprintId) return named;
  return protocols.find((candidate) =>
    (candidate.versions ?? []).some(
      (version) =>
        version.blueprint_id === blueprintId &&
        (version.id === candidate.current_approved_version_id ||
          version.id === candidate.current_draft_version_id)
    )
  );
}

function stringList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string')
    : [];
}

/**
 * Map confirmed Daily Research Brief parameters to the protocol snapshot the
 * supervisor approves. Every section is a non-empty object, as the backend
 * `ProtocolSnapshot` contract requires.
 */
export function dailyBriefProtocolSnapshot(
  parameters: Record<string, unknown>
): ProtocolSnapshot {
  const notes =
    typeof parameters.notes === 'string' ? parameters.notes.trim() : '';
  return {
    eligibility: {
      inclusion_criteria: stringList(parameters.inclusion_criteria),
      exclusion_criteria: stringList(parameters.exclusion_criteria),
    },
    sources_search: {
      providers: stringList(parameters.providers),
      limit_per_provider: parameters.limit_per_provider,
    },
    selection: { method: DAILY_BRIEF_TEMPLATE_SOURCE, exhaustive: false },
    extraction: { method: DAILY_BRIEF_TEMPLATE_SOURCE },
    appraisal_synthesis: { method: DAILY_BRIEF_TEMPLATE_SOURCE },
    outcomes: notes ? { notes } : { method: DAILY_BRIEF_TEMPLATE_SOURCE },
    reviewer_mode: { mode: 'single' },
  };
}
