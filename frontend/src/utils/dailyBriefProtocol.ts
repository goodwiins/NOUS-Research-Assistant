import type {
  ProtocolSnapshot,
  ResearchProtocolResponse,
} from '@/services/researchProtocolService';

export const DAILY_BRIEF_TEMPLATE_SOURCE = 'daily_research_brief';

/** Fixed record name: protocol names are unique per project. */
export const DAILY_BRIEF_PROTOCOL_NAME = 'Daily Research Brief protocol';

export const DAILY_BRIEF_AMENDMENT_REASON =
  'Daily Research Brief setup changed and was saved again.';

/**
 * Find the brief's protocol: the one with the fixed name, else the first
 * protocol whose current approved version, else whose current draft, is bound
 * to `blueprintId`. A brief saved before the fixed name existed keeps its
 * protocol that way. With no `blueprintId`, only the name matches.
 */
export function findDailyBriefProtocol(
  protocols: readonly ResearchProtocolResponse[],
  blueprintId?: string
): ResearchProtocolResponse | undefined {
  const named = protocols.find(
    (protocol) => protocol.name === DAILY_BRIEF_PROTOCOL_NAME
  );
  if (named || !blueprintId) return named;
  const isBound = (
    protocol: ResearchProtocolResponse,
    versionId?: string | null
  ): boolean =>
    Boolean(versionId) &&
    (protocol.versions ?? []).some(
      (version) =>
        version.id === versionId && version.blueprint_id === blueprintId
    );
  return (
    protocols.find((protocol) =>
      isBound(protocol, protocol.current_approved_version_id)
    ) ??
    protocols.find((protocol) =>
      isBound(protocol, protocol.current_draft_version_id)
    )
  );
}

function stringList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string')
    : [];
}

/**
 * Map saved Daily Research Brief parameters to the protocol snapshot the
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
