import { describe, expect, it } from 'vitest';

import type { ResearchProtocolResponse } from '@/services/researchProtocolService';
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

function protocol(
  id: string,
  name: string,
  pointers: { approved?: string; draft?: string },
  versions: Array<{ id: string; blueprintId: string }>
): ResearchProtocolResponse {
  return {
    id,
    name,
    current_approved_version_id: pointers.approved ?? null,
    current_draft_version_id: pointers.draft ?? null,
    versions: versions.map((version) => ({
      id: version.id,
      blueprint_id: version.blueprintId,
    })),
  } as ResearchProtocolResponse;
}

describe('findDailyBriefProtocol', () => {
  it('prefers the fixed-name protocol over a legacy blueprint match', () => {
    const legacy = protocol(
      'legacy',
      'Research protocol',
      { approved: 'v1', draft: 'v1' },
      [{ id: 'v1', blueprintId: 'blueprint-1' }]
    );
    const brief = protocol(
      'brief',
      'Daily Research Brief protocol',
      { draft: 'v2' },
      [{ id: 'v2', blueprintId: 'blueprint-9' }]
    );

    expect(findDailyBriefProtocol([legacy, brief], 'blueprint-1')).toBe(brief);
  });

  it('finds a legacy protocol through its approved version', () => {
    const legacy = protocol(
      'legacy',
      'Research protocol',
      { approved: 'v1', draft: 'v2' },
      [
        { id: 'v1', blueprintId: 'blueprint-1' },
        { id: 'v2', blueprintId: 'blueprint-2' },
      ]
    );

    expect(findDailyBriefProtocol([legacy], 'blueprint-1')).toBe(legacy);
  });

  it('finds a legacy protocol through its draft when nothing is approved', () => {
    const legacy = protocol('legacy', 'Research protocol', { draft: 'v1' }, [
      { id: 'v1', blueprintId: 'blueprint-1' },
    ]);

    expect(findDailyBriefProtocol([legacy], 'blueprint-1')).toBe(legacy);
  });

  it('prefers an approved match over a draft-only match listed before it', () => {
    const draftOnly = protocol(
      'draft-only',
      'Draft protocol',
      { draft: 'v1' },
      [{ id: 'v1', blueprintId: 'blueprint-1' }]
    );
    const approved = protocol(
      'approved',
      'Research protocol',
      { approved: 'v2', draft: 'v2' },
      [{ id: 'v2', blueprintId: 'blueprint-1' }]
    );

    expect(findDailyBriefProtocol([draftOnly, approved], 'blueprint-1')).toBe(
      approved
    );
  });

  it('keeps a historical binding out of the approval panel', () => {
    const moved = protocol('legacy', 'Research protocol', { draft: 'v2' }, [
      { id: 'v1', blueprintId: 'blueprint-1' },
      { id: 'v2', blueprintId: 'blueprint-2' },
    ]);
    expect(findDailyBriefProtocol([moved], 'blueprint-1')).toBeUndefined();
  });

  it('returns undefined for a protocol bound to a different blueprint', () => {
    const other = protocol(
      'other',
      'Research protocol',
      { approved: 'v1', draft: 'v2' },
      [
        { id: 'v1', blueprintId: 'blueprint-8' },
        { id: 'v2', blueprintId: 'blueprint-9' },
      ]
    );

    expect(findDailyBriefProtocol([other], 'blueprint-1')).toBeUndefined();
  });

  it('returns undefined without a blueprint id and without a fixed-name protocol', () => {
    const legacy = protocol(
      'legacy',
      'Research protocol',
      { approved: 'v1', draft: 'v1' },
      [{ id: 'v1', blueprintId: 'blueprint-1' }]
    );

    expect(findDailyBriefProtocol([legacy])).toBeUndefined();
  });

  it('returns undefined for an empty list', () => {
    expect(findDailyBriefProtocol([], 'blueprint-1')).toBeUndefined();
  });
});
