import { describe, expect, it } from 'vitest';

import {
  dailyBriefProtocolSnapshot,
  findDailyBriefProtocol,
} from '@/utils/dailyBriefProtocol';

const SCOPE = {
  contract_version: 1,
  research_question: 'What changed?',
  inclusion_criteria: ['Peer reviewed'],
  exclusion_criteria: ['Editorials'],
  providers: ['openalex', 'crossref'],
  limit_per_provider: 25,
  notes: 'Focus on benchmarks',
};

describe('dailyBriefProtocolSnapshot', () => {
  it('maps the brief scope to all seven protocol sections', () => {
    const snapshot = dailyBriefProtocolSnapshot(SCOPE);

    expect(snapshot).toEqual({
      eligibility: {
        inclusion_criteria: ['Peer reviewed'],
        exclusion_criteria: ['Editorials'],
      },
      sources_search: {
        providers: ['openalex', 'crossref'],
        limit_per_provider: 25,
      },
      selection: { method: 'daily_research_brief', exhaustive: false },
      extraction: { method: 'daily_research_brief' },
      appraisal_synthesis: { method: 'daily_research_brief' },
      outcomes: { notes: 'Focus on benchmarks' },
      reviewer_mode: { mode: 'single' },
    });
    for (const section of Object.values(snapshot)) {
      expect(typeof section).toBe('object');
      expect(Array.isArray(section)).toBe(false);
      expect(Object.keys(section).length).toBeGreaterThan(0);
    }
  });

  it('uses the method marker for outcomes when the notes are empty', () => {
    const snapshot = dailyBriefProtocolSnapshot({ ...SCOPE, notes: '  ' });

    expect(snapshot.outcomes).toEqual({ method: 'daily_research_brief' });
    expect(Object.keys(snapshot)).toHaveLength(7);
    for (const section of Object.values(snapshot)) {
      expect(Object.keys(section).length).toBeGreaterThan(0);
    }
  });
});

function protocolRecord(
  id: string,
  name: string,
  approvedVersionId: string | null,
  draftVersionId: string | null,
  blueprintId = 'blueprint-1'
): {
  id: string;
  name: string;
  current_approved_version_id: string | null;
  current_draft_version_id: string | null;
  versions: Array<{ id: string; blueprint_id: string }>;
} {
  const versionIds = [
    ...new Set([approvedVersionId, draftVersionId].filter(Boolean)),
  ] as string[];
  return {
    id,
    name,
    current_approved_version_id: approvedVersionId,
    current_draft_version_id: draftVersionId,
    versions: versionIds.map((versionId) => ({
      id: versionId,
      blueprint_id: blueprintId,
    })),
  };
}

describe('findDailyBriefProtocol', () => {
  it('prefers the fixed-name protocol over a legacy protocol bound to the blueprint', () => {
    const legacy = protocolRecord('legacy', 'Research protocol', 'v1', 'v1');
    const brief = protocolRecord(
      'brief',
      'Daily Research Brief protocol',
      null,
      'v2',
      'blueprint-other'
    );

    expect(findDailyBriefProtocol([legacy, brief], 'blueprint-1')).toBe(brief);
  });

  it('finds a legacy protocol whose approved version is bound to the blueprint', () => {
    // The newer draft is bound to another blueprint, so only the approved
    // version can match.
    const legacy = {
      ...protocolRecord('legacy', 'Research protocol', 'v1', 'v2'),
      versions: [
        { id: 'v1', blueprint_id: 'blueprint-1' },
        { id: 'v2', blueprint_id: 'blueprint-2' },
      ],
    };

    expect(findDailyBriefProtocol([legacy], 'blueprint-1')).toBe(legacy);
  });

  it('finds a legacy protocol whose draft is bound to the blueprint', () => {
    const legacy = protocolRecord('legacy', 'Research protocol', null, 'v1');

    expect(findDailyBriefProtocol([legacy], 'blueprint-1')).toBe(legacy);
  });

  it('returns undefined for a protocol bound to a different blueprint', () => {
    const other = protocolRecord(
      'other',
      'Research protocol',
      'v1',
      'v1',
      'blueprint-other'
    );

    expect(findDailyBriefProtocol([other], 'blueprint-1')).toBeUndefined();
  });

  it('returns undefined for an empty list', () => {
    expect(findDailyBriefProtocol([], 'blueprint-1')).toBeUndefined();
  });
});
