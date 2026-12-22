import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import {
  researchProtocolKeys,
  useDailyBriefProtocolSync,
} from '@/hooks/useResearchProtocols';
import { getProject } from '@/services/researchEngineService';
import {
  researchProtocolService,
  type ResearchQuestionResponse,
} from '@/services/researchProtocolService';

vi.mock('@/services/researchEngineService', () => ({
  getProject: vi.fn(),
}));
vi.mock('@/services/researchProtocolService', () => ({
  researchProtocolService: {
    listQuestions: vi.fn(),
    createQuestion: vi.fn(),
    createQuestionVersion: vi.fn(),
    listProtocols: vi.fn(),
    createProtocol: vi.fn(),
    createProtocolVersion: vi.fn(),
  },
}));

const PROTOCOL_METHODS = [
  'listQuestions',
  'createQuestion',
  'createQuestionVersion',
  'listProtocols',
  'createProtocol',
  'createProtocolVersion',
] as const;

const BRIEF_PARAMETERS = {
  contract_version: 1,
  research_question: 'What changed?',
  inclusion_criteria: ['Peer reviewed'],
  exclusion_criteria: [],
  providers: ['openalex'],
  limit_per_provider: 25,
  notes: '',
};

function questionVersion(
  id: string,
  version: number,
  text: string
): ResearchQuestionResponse['current_version'] {
  return {
    id,
    question_id: 'question-1',
    version,
    parent_version_id: null,
    question: text,
    hypothesis: null,
    scope: null,
    framework: {},
    content_hash: 'q'.repeat(64),
    author_user_id: 'author-1',
    created_at: '2026-11-20T00:00:00Z',
  };
}

function renderSync(): {
  sync: ReturnType<typeof useDailyBriefProtocolSync>;
  invalidateQueries: ReturnType<typeof vi.spyOn>;
} {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidateQueries = vi.spyOn(queryClient, 'invalidateQueries');
  const { result } = renderHook(() => useDailyBriefProtocolSync('project-1'), {
    wrapper: ({ children }: { children: React.ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });
  return { sync: result.current, invalidateQueries };
}

function expectNoServiceCalls(): void {
  expect(getProject).not.toHaveBeenCalled();
  for (const method of PROTOCOL_METHODS) {
    expect(researchProtocolService[method]).not.toHaveBeenCalled();
  }
}

describe('useDailyBriefProtocolSync', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(getProject).mockResolvedValue({
      id: 'project-1',
      blueprint_id: 'blueprint-1',
    });
  });

  it('refuses a blank research question before any service call', async () => {
    const { sync, invalidateQueries } = renderSync();

    await expect(
      sync('blueprint-1', { ...BRIEF_PARAMETERS, research_question: '   ' })
    ).rejects.toThrow('A brief needs a research question.');
    expectNoServiceCalls();
    expect(invalidateQueries).not.toHaveBeenCalled();
  });

  it('refuses a brief without a research question before any service call', async () => {
    const { sync } = renderSync();
    const { research_question: _omitted, ...withoutQuestion } =
      BRIEF_PARAMETERS;

    await expect(sync('blueprint-1', withoutQuestion)).rejects.toThrow(
      'A brief needs a research question.'
    );
    expectNoServiceCalls();
  });

  it('refreshes the protocol cache once after a successful sync', async () => {
    let resolveProtocol: (value: never) => void = () => undefined;
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([]);
    vi.mocked(researchProtocolService.createQuestion).mockResolvedValue({
      id: 'question-1',
      current_version_id: 'question-version-1',
    } as never);
    vi.mocked(researchProtocolService.createProtocol).mockReturnValue(
      new Promise((resolve) => {
        resolveProtocol = resolve;
      })
    );
    const { sync, invalidateQueries } = renderSync();

    const pending = sync('blueprint-1', BRIEF_PARAMETERS);
    await waitFor(() =>
      expect(researchProtocolService.createProtocol).toHaveBeenCalled()
    );
    // The refresh waits for the write, so it never refetches the old state.
    expect(invalidateQueries).not.toHaveBeenCalled();

    resolveProtocol({} as never);
    await expect(pending).resolves.toBe('synced');
    expect(invalidateQueries).toHaveBeenCalledTimes(1);
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ['project', 'project-1', 'protocols'],
    });
    expect(invalidateQueries.mock.calls[0][0]).toEqual({
      queryKey: researchProtocolKeys.root('project-1'),
    });
  });

  it('refreshes the protocol cache once after a sync that throws', async () => {
    let rejectList: (reason: Error) => void = () => undefined;
    vi.mocked(researchProtocolService.listProtocols).mockReturnValue(
      new Promise((_resolve, reject) => {
        rejectList = reject;
      })
    );
    const { sync, invalidateQueries } = renderSync();

    const pending = sync('blueprint-1', BRIEF_PARAMETERS);
    await waitFor(() =>
      expect(researchProtocolService.listProtocols).toHaveBeenCalled()
    );
    expect(invalidateQueries).not.toHaveBeenCalled();

    rejectList(new Error('Protocol service unavailable'));
    await expect(pending).rejects.toThrow('Protocol service unavailable');
    expect(invalidateQueries).toHaveBeenCalledTimes(1);
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ['project', 'project-1', 'protocols'],
    });
  });

  it('finds the brief question through an older version of it', async () => {
    const older = questionVersion('question-version-1', 1, 'What changed?');
    const current = {
      ...questionVersion('question-version-2', 2, 'What changed?'),
      parent_version_id: 'question-version-1',
    };
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      {
        id: 'protocol-1',
        project_id: 'project-1',
        name: 'Daily Research Brief protocol',
        current_draft_version_id: 'protocol-version-1',
        current_approved_version_id: null,
        versions: [
          {
            id: 'protocol-version-1',
            question_version_id: 'question-version-1',
            blueprint_id: 'blueprint-0',
          },
        ],
      } as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      {
        id: 'question-1',
        project_id: 'project-1',
        current_version_id: 'question-version-2',
        current_version: current,
        versions: [older, current],
        created_at: '2026-11-20T00:00:00Z',
      },
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion).mockResolvedValue(
      {} as never
    );
    const { sync } = renderSync();

    await expect(sync('blueprint-1', BRIEF_PARAMETERS)).resolves.toBe('synced');
    expect(researchProtocolService.createProtocolVersion).toHaveBeenCalledWith(
      'protocol-1',
      expect.objectContaining({
        question_version_id: 'question-version-2',
        blueprint_id: 'blueprint-1',
        parent_version_id: 'protocol-version-1',
      })
    );
    expect(
      researchProtocolService.createQuestionVersion
    ).not.toHaveBeenCalled();
  });

  it('does not replace a missing protocol after losing its amendment response', async () => {
    const legacy = {
      id: 'selected',
      name: 'Research protocol',
      current_draft_version_id: 'draft',
      versions: [
        { id: 'draft', blueprint_id: 'previous', question_version_id: 'q1' },
      ],
    };
    vi.mocked(researchProtocolService.listProtocols)
      .mockResolvedValueOnce([legacy] as never)
      .mockResolvedValue([{ ...legacy, id: 'other' }] as never);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      {
        current_version_id: 'q1',
        current_version: questionVersion('q1', 1, 'What changed?'),
      } as never,
    ]);
    vi.mocked(
      researchProtocolService.createProtocolVersion
    ).mockRejectedValueOnce(new Error('Lost response'));
    const { sync } = renderSync();
    await expect(
      sync('blueprint-1', BRIEF_PARAMETERS, 'previous')
    ).rejects.toThrow('Lost response');
    await expect(
      sync('blueprint-1', BRIEF_PARAMETERS, 'previous')
    ).rejects.toThrow('The selected brief protocol was not found.');
    expect(researchProtocolService.createProtocolVersion).toHaveBeenCalledTimes(
      1
    );
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  it('does not guess between protocols sharing a historical binding', async () => {
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue(
      ['first', 'second'].map((id) => ({
        id,
        name: id,
        current_draft_version_id: 'current',
        versions: [
          { id: 'past', blueprint_id: 'previous' },
          { id: 'current', blueprint_id: 'other' },
        ],
      })) as never
    );
    const { sync } = renderSync();
    await expect(
      sync('blueprint-1', BRIEF_PARAMETERS, 'previous')
    ).rejects.toThrow('Multiple protocols match the previous brief.');
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
  });

  // Mutation check: disable the history lookup in useDailyBriefProtocolSync.
  // pnpm --dir frontend exec vitest run useDailyBriefProtocolSync.test.tsx -t 'after another tab moved the draft'
  it.each([
    ['after a lost response', 'blueprint-unknown', 'blueprint-1'],
    ['after another tab moved the draft', 'blueprint-0', 'blueprint-other'],
  ])(
    'amends the current legacy draft %s',
    async (_, previousId, draftBinding) => {
      vi.mocked(researchProtocolService.createQuestion).mockResolvedValue({
        current_version_id: 'duplicate-question-version',
      } as never);
      vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
        {
          id: 'protocol-legacy',
          project_id: 'project-1',
          name: 'Research protocol',
          current_draft_version_id: 'protocol-version-2',
          current_approved_version_id: null,
          versions: [
            {
              id: 'protocol-version-1',
              question_version_id: 'question-version-1',
              blueprint_id: 'blueprint-0',
            },
            {
              id: 'protocol-version-2',
              question_version_id: 'question-version-1',
              blueprint_id: draftBinding,
            },
          ],
        } as never,
      ]);
      vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
        {
          id: 'question-1',
          project_id: 'project-1',
          current_version_id: 'question-version-1',
          current_version: questionVersion(
            'question-version-1',
            1,
            'What changed?'
          ),
          versions: [],
          created_at: '2026-11-20T00:00:00Z',
        },
      ]);
      vi.mocked(
        researchProtocolService.createProtocolVersion
      ).mockResolvedValue({} as never);
      const { sync } = renderSync();

      await expect(
        sync('blueprint-1', BRIEF_PARAMETERS, previousId)
      ).resolves.toBe('synced');
      expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
      expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
      expect(
        researchProtocolService.createProtocolVersion
      ).toHaveBeenCalledTimes(1);
      expect(
        researchProtocolService.createProtocolVersion
      ).toHaveBeenCalledWith(
        'protocol-legacy',
        expect.objectContaining({
          question_version_id: 'question-version-1',
          blueprint_id: 'blueprint-1',
          parent_version_id: 'protocol-version-2',
        })
      );
    }
  );
});
