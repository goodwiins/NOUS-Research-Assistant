import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BlueprintEditor } from '../BlueprintEditor';
import { StepCard } from '../StepCard';
import {
  createBlueprint,
  getBlueprint,
  getCapabilities,
  getProject,
  getTemplateDetail,
  listTemplates,
  startRun,
} from '@/services/researchEngineService';
import {
  researchProtocolService,
  type ResearchQuestionResponse,
} from '@/services/researchProtocolService';
import { APIErrorClass } from '@/types/api';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/services/researchEngineService', () => ({
  getProject: vi.fn(),
  getBlueprint: vi.fn(),
  listTemplates: vi.fn(),
  getTemplateDetail: vi.fn(),
  getCapabilities: vi.fn(),
  createBlueprint: vi.fn(),
  startRun: vi.fn(),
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

const TEMPLATE_STEPS = [
  'search',
  'screen',
  'extract',
  'synthesize',
  'verify',
  'export',
].map((type) => ({
  type,
  name: `${type} step`,
  parameters: {},
  mode: 'deterministic' as const,
  temperature: 0,
}));

const TEMPLATE_DETAIL = {
  slug: 'daily_research_brief',
  name: 'Daily Research Brief',
  description: 'A bounded brief',
  template_source: 'daily_research_brief',
  contract_version: 1,
  parameters: {
    contract_version: 1,
    research_question: '',
    inclusion_criteria: [],
    exclusion_criteria: [],
    providers: ['openalex', 'crossref'],
    limit_per_provider: 25,
    notes: '',
  },
  constraints: {
    providers: { min: 1, max: 4 },
    limit_per_provider: { min: 1, max: 50 },
  },
  coverage: { exhaustive: false },
  steps: TEMPLATE_STEPS,
};

const CAPABILITIES = [
  {
    id: 'openalex',
    label: 'OpenAlex',
    daily_brief_eligible: true,
    available: true,
    features: { full_text: false, date_filter: false, cursor: true },
  },
  {
    id: 'crossref',
    label: 'Crossref',
    daily_brief_eligible: true,
    available: true,
    features: { full_text: false, date_filter: false, cursor: false },
  },
];

function renderEditor(
  projectId = 'project-1',
  approvedProtocolVersionId: string | null = 'protocol-version-2',
  onBlueprintSaved?: (
    blueprintId: string,
    templateSource: string | null
  ) => void
): ReturnType<typeof render> {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <BlueprintEditor
        projectId={projectId}
        approvedProtocolVersionId={approvedProtocolVersionId ?? undefined}
        onBlueprintSaved={onBlueprintSaved}
      />
    </QueryClientProvider>
  );
}

describe('BlueprintEditor loading', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(getProject).mockResolvedValue({
      id: 'project-1',
      name: 'Research',
      blueprint_id: 'blueprint-1',
    });
    vi.mocked(getBlueprint).mockResolvedValue({
      id: 'blueprint-1',
      name: 'Paper discovery',
      steps: [],
      parameters: {},
    });
    vi.mocked(listTemplates).mockResolvedValue([]);
    vi.mocked(getTemplateDetail).mockResolvedValue(TEMPLATE_DETAIL);
    vi.mocked(getCapabilities).mockResolvedValue(CAPABILITIES);
  });

  it('loads the saved blueprint after the request completes', async () => {
    renderEditor();
    expect(screen.getByText('Loading project')).toBeInTheDocument();
    expect(
      await screen.findByRole('textbox', { name: 'Blueprint name' })
    ).toHaveValue('Paper discovery');
    expect(screen.queryByText('Loading project')).not.toBeInTheDocument();
  });

  it('recovers from a failed load through Retry', async () => {
    vi.mocked(getProject).mockRejectedValueOnce(
      new Error('Network unavailable')
    );
    renderEditor();
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Failed to load project.'
    );
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(screen.getByText('Loading project')).toBeInTheDocument();
    expect(
      await screen.findByRole('textbox', { name: 'Blueprint name' })
    ).toHaveValue('Paper discovery');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('saves the current edits again through Retry after a failed save', async () => {
    vi.mocked(createBlueprint)
      .mockRejectedValueOnce(new Error('Save unavailable'))
      .mockResolvedValueOnce({
        id: 'blueprint-2',
        name: 'Edited name',
        steps: [],
        parameters: {},
      });

    renderEditor();
    const name = await screen.findByRole('textbox', { name: 'Blueprint name' });
    fireEvent.change(name, { target: { value: 'Edited name' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Failed to save blueprint.'
    );

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(createBlueprint).toHaveBeenCalledTimes(2));
    expect(createBlueprint).toHaveBeenLastCalledWith(
      'project-1',
      expect.objectContaining({ name: 'Edited name' })
    );
    await waitFor(() =>
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    );
    expect(screen.getByRole('textbox', { name: 'Blueprint name' })).toHaveValue(
      'Edited name'
    );
    expect(getProject).toHaveBeenCalledTimes(1);
    expect(getBlueprint).toHaveBeenCalledTimes(1);
  });

  it('offers Retry for a failed save only while the save could run', async () => {
    vi.mocked(createBlueprint)
      .mockRejectedValueOnce(new Error('Save unavailable'))
      .mockResolvedValueOnce({
        id: 'blueprint-2',
        name: 'Edited name',
        steps: [],
        parameters: {},
      });

    renderEditor();
    const name = await screen.findByRole('textbox', { name: 'Blueprint name' });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Failed to save blueprint.'
    );

    fireEvent.change(name, { target: { value: '  ' } });
    const retry = screen.getByRole('button', { name: 'Retry' });
    expect(retry).toBeDisabled();
    fireEvent.click(retry);
    expect(createBlueprint).toHaveBeenCalledTimes(1);

    fireEvent.change(name, { target: { value: 'Edited name' } });
    expect(retry).toBeEnabled();
    fireEvent.click(retry);
    await waitFor(() => expect(createBlueprint).toHaveBeenCalledTimes(2));
  });

  it('shows the server reason when a save is rejected', async () => {
    vi.mocked(createBlueprint).mockRejectedValue(
      new APIErrorClass({
        message: 'Blueprint was changed elsewhere',
        status_code: 409,
        type: 'http_error',
      })
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Blueprint was changed elsewhere');
    expect(alert).not.toHaveTextContent('Failed to save blueprint.');
  });

  it('fetches full template detail before applying and saves its template source', async () => {
    vi.mocked(getProject).mockResolvedValue({
      id: 'project-1',
      name: 'Research',
    });
    vi.mocked(listTemplates).mockResolvedValue([
      {
        slug: 'daily_research_brief',
        name: 'Daily Research Brief',
        description: 'A bounded brief',
        step_count: 6,
      },
    ]);
    let resolveDetail: (value: typeof TEMPLATE_DETAIL) => void = () =>
      undefined;
    vi.mocked(getTemplateDetail).mockReturnValue(
      new Promise((resolve) => {
        resolveDetail = resolve;
      })
    );
    vi.mocked(createBlueprint).mockResolvedValue({
      id: 'blueprint-1',
      ...TEMPLATE_DETAIL,
      project_id: 'project-1',
      version: 1,
      is_immutable: false,
      created_at: '2026-09-28T00:00:00Z',
      updated_at: '2026-09-28T00:00:00Z',
    });

    renderEditor();
    fireEvent.click(
      await screen.findByRole('button', { name: /Daily Research Brief/i })
    );
    expect(getTemplateDetail).toHaveBeenCalledWith('daily_research_brief');
    expect(
      screen.queryByRole('textbox', { name: 'Blueprint name' })
    ).not.toBeInTheDocument();

    resolveDetail(TEMPLATE_DETAIL);
    expect(
      await screen.findByRole('textbox', { name: 'Blueprint name' })
    ).toHaveValue('Daily Research Brief');
    expect(screen.getByText('Steps (6)')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(createBlueprint).toHaveBeenCalledWith(
      'project-1',
      expect.objectContaining({
        template_source: 'daily_research_brief',
        steps: TEMPLATE_STEPS,
      })
    );
  });

  it('clears template_source when the user creates a custom topology', async () => {
    vi.mocked(getBlueprint).mockResolvedValue({
      id: 'blueprint-1',
      name: 'Daily Research Brief',
      template_source: 'daily_research_brief',
      steps: TEMPLATE_STEPS,
      parameters: TEMPLATE_DETAIL.parameters,
    });
    vi.mocked(createBlueprint).mockResolvedValue({
      id: 'blueprint-custom',
      name: 'Daily Research Brief',
      steps: [...TEMPLATE_STEPS, TEMPLATE_STEPS[0]],
      parameters: TEMPLATE_DETAIL.parameters,
    });

    renderEditor();
    expect(await screen.findByText('Steps (6)')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Add step' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    const request = vi.mocked(createBlueprint).mock.calls[0][1];
    expect(request).not.toHaveProperty('template_source');
    expect(request.steps).toHaveLength(7);
  });

  it('requires an exact scope confirmation before starting a Daily Brief', async () => {
    const parameters = {
      ...TEMPLATE_DETAIL.parameters,
      research_question: 'What changed?',
      inclusion_criteria: ['Peer reviewed'],
    };
    vi.mocked(getBlueprint).mockResolvedValue({
      id: 'blueprint-1',
      name: 'Daily Research Brief',
      template_source: 'daily_research_brief',
      steps: TEMPLATE_STEPS,
      parameters,
    });
    vi.mocked(startRun).mockResolvedValue({ id: 'run-1' });

    renderEditor();
    const start = await screen.findByRole('button', { name: 'Start run' });
    expect(start).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Confirm scope' }));
    expect(start).toBeEnabled();
    fireEvent.click(start);

    expect(startRun).toHaveBeenCalledWith('blueprint-1', {
      protocol_version_id: 'protocol-version-2',
      parameters_override: {},
      scope_confirmation: {
        confirmed: true,
        research_question: 'What changed?',
        inclusion_criteria: ['Peer reviewed'],
        exclusion_criteria: [],
        providers: ['openalex', 'crossref'],
        limit_per_provider: 25,
        notes: '',
      },
    });
  });

  it('keeps an edited Daily Brief draft from starting the old blueprint until save succeeds', async () => {
    const parameters = {
      ...TEMPLATE_DETAIL.parameters,
      research_question: 'What changed?',
      inclusion_criteria: ['Peer reviewed'],
    };
    vi.mocked(getBlueprint).mockResolvedValue({
      id: 'blueprint-1',
      name: 'Daily Research Brief',
      template_source: 'daily_research_brief',
      steps: TEMPLATE_STEPS,
      parameters,
    });
    vi.mocked(createBlueprint)
      .mockRejectedValueOnce(new Error('Save unavailable'))
      .mockResolvedValueOnce({
        id: 'blueprint-custom',
        name: 'Daily Research Brief',
        steps: [
          ...TEMPLATE_STEPS,
          {
            type: 'search',
            name: '',
            description: '',
            parameters: {},
            mode: 'deterministic',
            temperature: 0,
          },
        ],
        parameters,
      });
    vi.mocked(startRun).mockResolvedValue({ id: 'run-custom' });

    renderEditor();
    const start = await screen.findByRole('button', { name: 'Start run' });
    fireEvent.click(screen.getByRole('checkbox', { name: 'Confirm scope' }));
    expect(start).toBeEnabled();

    fireEvent.click(screen.getByRole('button', { name: 'Add step' }));
    expect(start).toBeDisabled();
    fireEvent.click(start);
    expect(startRun).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Failed to save blueprint.'
    );
    expect(start).toBeDisabled();
    expect(startRun).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(start).toBeEnabled());
    expect(createBlueprint).toHaveBeenLastCalledWith(
      'project-1',
      expect.objectContaining({
        steps: expect.arrayContaining([
          expect.objectContaining({ type: 'search', name: '' }),
        ]),
      })
    );
    expect(
      vi.mocked(createBlueprint).mock.calls.at(-1)?.[1]
    ).not.toHaveProperty('template_source');

    fireEvent.click(start);
    expect(startRun).toHaveBeenCalledWith('blueprint-custom', {
      protocol_version_id: 'protocol-version-2',
      parameters_override: {},
    });
  });

  it('requires an approved protocol before starting a saved blueprint', async () => {
    vi.mocked(getBlueprint).mockResolvedValue({
      id: 'blueprint-1',
      name: 'Paper discovery',
      steps: [TEMPLATE_STEPS[0]],
      parameters: { topic: 'Saved method' },
    });
    vi.mocked(startRun).mockResolvedValue({ id: 'run-1' });

    const rendered = renderEditor('project-1', null);
    const start = await screen.findByRole('button', { name: 'Start run' });
    expect(start).toBeDisabled();
    expect(
      screen.getByText('Approve a protocol version before starting a run.')
    ).toBeInTheDocument();

    rendered.rerender(
      <QueryClientProvider
        client={
          new QueryClient({
            defaultOptions: { queries: { retry: false } },
          })
        }
      >
        <BlueprintEditor
          projectId="project-1"
          approvedProtocolVersionId="protocol-version-2"
        />
      </QueryClientProvider>
    );
    fireEvent.click(screen.getByRole('button', { name: 'Start run' }));
    expect(startRun).toHaveBeenCalledWith('blueprint-1', {
      protocol_version_id: 'protocol-version-2',
      parameters_override: {},
    });
  });

  it('keeps a newer topology dirty when an older save resolves', async () => {
    vi.mocked(getBlueprint).mockResolvedValue({
      id: 'blueprint-1',
      name: 'Custom brief',
      steps: TEMPLATE_STEPS,
      parameters: {},
    });
    const staleResponse = {
      id: 'blueprint-stale',
      name: 'Custom brief',
      steps: [
        ...TEMPLATE_STEPS,
        {
          type: 'search',
          name: '',
          description: '',
          parameters: {},
          mode: 'deterministic' as const,
          temperature: 0,
        },
      ],
      parameters: {},
    };
    let resolveSave: (value: typeof staleResponse) => void = () => undefined;
    vi.mocked(createBlueprint).mockReturnValue(
      new Promise((resolve) => {
        resolveSave = resolve;
      })
    );

    renderEditor();
    const start = await screen.findByRole('button', { name: 'Start run' });
    expect(start).toBeEnabled();

    fireEvent.click(screen.getByRole('button', { name: 'Add step' }));
    expect(screen.getByText('Steps (7)')).toBeInTheDocument();
    expect(start).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(
      await screen.findByRole('button', { name: 'Saving' })
    ).toBeDisabled();
    expect(vi.mocked(createBlueprint).mock.calls[0][1].steps).toHaveLength(7);

    fireEvent.click(screen.getByRole('button', { name: 'Add step' }));
    expect(screen.getByText('Steps (8)')).toBeInTheDocument();

    await act(async () => resolveSave(staleResponse));
    await screen.findByRole('button', { name: 'Save' });
    expect(start).toBeDisabled();
    expect(screen.queryByText('blueprint-stale')).not.toBeInTheDocument();
    fireEvent.click(start);
    expect(startRun).not.toHaveBeenCalled();
  });
});

const BRIEF_PARAMETERS = {
  ...TEMPLATE_DETAIL.parameters,
  research_question: 'What changed?',
  inclusion_criteria: ['Peer reviewed'],
};

const SAVED_BRIEF = {
  id: 'blueprint-1',
  name: 'Daily Research Brief',
  template_source: 'daily_research_brief',
  steps: TEMPLATE_STEPS,
  parameters: BRIEF_PARAMETERS,
};

const EXPECTED_SNAPSHOT = {
  eligibility: {
    inclusion_criteria: ['Peer reviewed'],
    exclusion_criteria: [],
  },
  sources_search: {
    providers: ['openalex', 'crossref'],
    limit_per_provider: 25,
  },
  selection: { method: 'daily_research_brief', exhaustive: false },
  extraction: { method: 'daily_research_brief' },
  appraisal_synthesis: { method: 'daily_research_brief' },
  outcomes: { method: 'daily_research_brief' },
  reviewer_mode: { mode: 'single' },
};

function questionRecord(
  text: string,
  versionId = 'question-version-1'
): ResearchQuestionResponse {
  const version = {
    id: versionId,
    question_id: 'question-1',
    version: 1,
    parent_version_id: null,
    question: text,
    hypothesis: null,
    scope: null,
    framework: {},
    content_hash: 'q'.repeat(64),
    author_user_id: 'author-1',
    created_at: '2026-11-20T00:00:00Z',
  };
  return {
    id: 'question-1',
    project_id: 'project-1',
    current_version_id: versionId,
    current_version: version,
    versions: [version],
    created_at: '2026-11-20T00:00:00Z',
  };
}

const BRIEF_PROTOCOL = {
  id: 'protocol-1',
  project_id: 'project-1',
  name: 'Daily Research Brief protocol',
  current_draft_version_id: 'protocol-version-1',
  current_approved_version_id: null,
  versions: [
    {
      id: 'protocol-version-1',
      question_version_id: 'question-version-1',
      blueprint_id: 'blueprint-1',
    },
  ],
};

// After a supervisor approves the draft, the server keeps the draft pointer on
// that same approved version.
const APPROVED_BRIEF_PROTOCOL = {
  ...BRIEF_PROTOCOL,
  current_approved_version_id: 'protocol-version-1',
  versions: [{ ...BRIEF_PROTOCOL.versions[0], status: 'approved' }],
};

// A brief approved before the fixed protocol name: its protocol has the
// default name and its approved version is bound to the saved brief.
const LEGACY_PROTOCOL = {
  ...APPROVED_BRIEF_PROTOCOL,
  id: 'protocol-legacy',
  name: 'Research protocol',
};

function savedBriefResponse(
  id: string
): Awaited<ReturnType<typeof createBlueprint>> {
  return {
    ...SAVED_BRIEF,
    id,
    project_id: 'project-1',
    version: 1,
    is_immutable: false,
    created_at: '2026-11-26T00:00:00Z',
    updated_at: '2026-11-26T00:00:00Z',
  };
}

describe('BlueprintEditor Daily Research Brief protocol flow', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    // As on the server, each saved blueprint becomes the project's current
    // one, so the brief's pre-amendment check sees the save it follows.
    vi.mocked(getProject).mockImplementation(async () => {
      const saves = vi.mocked(createBlueprint).mock.results;
      const last = saves[saves.length - 1];
      const saved =
        last?.type === 'return'
          ? await last.value.catch(() => undefined)
          : undefined;
      return {
        id: 'project-1',
        name: 'Research',
        blueprint_id: saved?.id ?? 'blueprint-1',
      };
    });
    vi.mocked(getBlueprint).mockResolvedValue(SAVED_BRIEF);
    vi.mocked(listTemplates).mockResolvedValue([
      {
        slug: 'daily_research_brief',
        name: 'Daily Research Brief',
        description: 'A bounded brief',
        step_count: 6,
      },
    ]);
    vi.mocked(getTemplateDetail).mockResolvedValue(TEMPLATE_DETAIL);
    vi.mocked(getCapabilities).mockResolvedValue(CAPABILITIES);
  });

  it('creates the question and protocol draft from the first brief save', async () => {
    // The project has no blueprint until this save; later reads see it.
    vi.mocked(getProject).mockResolvedValueOnce({
      id: 'project-1',
      name: 'Research',
    });
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-new')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([]);
    vi.mocked(researchProtocolService.createQuestion).mockResolvedValue(
      questionRecord('What changed?', 'question-version-new')
    );
    vi.mocked(researchProtocolService.createProtocol).mockResolvedValue(
      BRIEF_PROTOCOL as never
    );

    renderEditor('project-1', null);
    fireEvent.click(
      await screen.findByRole('button', { name: /Daily Research Brief/i })
    );
    fireEvent.change(
      await screen.findByRole('textbox', { name: 'Research question' }),
      { target: { value: '  What changed?  ' } }
    );
    fireEvent.change(screen.getByRole('textbox', { name: 'What to include' }), {
      target: { value: 'Peer reviewed' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(researchProtocolService.createProtocol).toHaveBeenCalled()
    );
    expect(vi.mocked(createBlueprint).mock.calls[0][1].parameters).toEqual(
      expect.objectContaining({ research_question: '  What changed?  ' })
    );
    expect(researchProtocolService.createQuestion).toHaveBeenCalledWith(
      'project-1',
      { question: 'What changed?', framework: {} }
    );
    expect(researchProtocolService.createProtocol).toHaveBeenCalledWith(
      'project-1',
      {
        name: 'Daily Research Brief protocol',
        question_version_id: 'question-version-new',
        blueprint_id: 'blueprint-new',
        snapshot: EXPECTED_SNAPSHOT,
      }
    );
    const order = [
      vi.mocked(createBlueprint).mock.invocationCallOrder[0],
      vi.mocked(researchProtocolService.createQuestion).mock
        .invocationCallOrder[0],
      vi.mocked(researchProtocolService.createProtocol).mock
        .invocationCallOrder[0],
    ];
    expect(order).toEqual([...order].sort((a, b) => a - b));
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
    expect(
      await screen.findByText(
        "An independent supervisor must approve this brief's protocol before it can start."
      )
    ).toBeInTheDocument();
    expect(
      screen.queryByText('Approve a protocol version before starting a run.')
    ).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('amends the brief protocol on re-save without a new question version when the question is unchanged', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      BRIEF_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion).mockResolvedValue(
      BRIEF_PROTOCOL as never
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(researchProtocolService.createProtocolVersion).toHaveBeenCalled()
    );
    expect(researchProtocolService.createProtocolVersion).toHaveBeenCalledWith(
      'protocol-1',
      {
        question_version_id: 'question-version-1',
        blueprint_id: 'blueprint-2',
        snapshot: EXPECTED_SNAPSHOT,
        parent_version_id: 'protocol-version-1',
        amendment_reason:
          'Daily Research Brief setup changed and was saved again.',
      }
    );
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(
      researchProtocolService.createQuestionVersion
    ).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  it('amends the legacy protocol bound to the saved brief on re-save', async () => {
    // Saved and approved before the fixed protocol name existed.
    const legacyProtocol = {
      ...BRIEF_PROTOCOL,
      id: 'protocol-legacy',
      name: 'Research protocol',
      current_approved_version_id: 'protocol-version-1',
    };
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      legacyProtocol as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion).mockResolvedValue(
      legacyProtocol as never
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(researchProtocolService.createProtocolVersion).toHaveBeenCalled()
    );
    expect(researchProtocolService.createProtocolVersion).toHaveBeenCalledTimes(
      1
    );
    expect(researchProtocolService.createProtocolVersion).toHaveBeenCalledWith(
      'protocol-legacy',
      {
        question_version_id: 'question-version-1',
        blueprint_id: 'blueprint-2',
        snapshot: EXPECTED_SNAPSHOT,
        parent_version_id: 'protocol-version-1',
        amendment_reason:
          'Daily Research Brief setup changed and was saved again.',
      }
    );
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(
      researchProtocolService.createQuestionVersion
    ).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  it('creates the brief protocol on re-save when the only protocol is bound to another blueprint', async () => {
    const otherProtocol = {
      ...BRIEF_PROTOCOL,
      id: 'protocol-other',
      name: 'Research protocol',
      current_approved_version_id: 'protocol-version-1',
      versions: [
        {
          ...BRIEF_PROTOCOL.versions[0],
          blueprint_id: 'blueprint-other',
        },
      ],
    };
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      otherProtocol as never,
    ]);
    vi.mocked(researchProtocolService.createQuestion).mockResolvedValue(
      questionRecord('What changed?', 'question-version-new')
    );
    vi.mocked(researchProtocolService.createProtocol).mockResolvedValue(
      BRIEF_PROTOCOL as never
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(researchProtocolService.createProtocol).toHaveBeenCalled()
    );
    expect(researchProtocolService.createQuestion).toHaveBeenCalledWith(
      'project-1',
      { question: 'What changed?', framework: {} }
    );
    expect(researchProtocolService.createProtocol).toHaveBeenCalledWith(
      'project-1',
      {
        name: 'Daily Research Brief protocol',
        question_version_id: 'question-version-new',
        blueprint_id: 'blueprint-2',
        snapshot: EXPECTED_SNAPSHOT,
      }
    );
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
  });

  it('retries the legacy protocol amendment against the brief saved before Save', async () => {
    const legacyProtocol = {
      ...BRIEF_PROTOCOL,
      id: 'protocol-legacy',
      name: 'Research protocol',
      current_approved_version_id: 'protocol-version-1',
    };
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      legacyProtocol as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion)
      .mockRejectedValueOnce(
        new APIErrorClass({
          message: 'Protocol service unavailable',
          status_code: 503,
          type: 'http_error',
        })
      )
      .mockResolvedValueOnce(legacyProtocol as never);

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Protocol service unavailable'
    );

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() =>
      expect(
        researchProtocolService.createProtocolVersion
      ).toHaveBeenCalledTimes(2)
    );
    expect(
      vi.mocked(researchProtocolService.createProtocolVersion).mock.calls[1]
    ).toEqual([
      'protocol-legacy',
      expect.objectContaining({
        blueprint_id: 'blueprint-2',
        parent_version_id: 'protocol-version-1',
      }),
    ]);
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  it('amends the legacy protocol when Save follows a failed legacy amendment', async () => {
    const legacyProtocol = {
      ...BRIEF_PROTOCOL,
      id: 'protocol-legacy',
      name: 'Research protocol',
      current_approved_version_id: 'protocol-version-1',
    };
    vi.mocked(createBlueprint)
      .mockResolvedValueOnce(savedBriefResponse('blueprint-2'))
      .mockResolvedValueOnce(savedBriefResponse('blueprint-3'));
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      legacyProtocol as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion)
      .mockRejectedValueOnce(
        new APIErrorClass({
          message: 'Protocol service unavailable',
          status_code: 503,
          type: 'http_error',
        })
      )
      .mockResolvedValueOnce(legacyProtocol as never);

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Protocol service unavailable'
    );

    // Save again instead of the alert's Retry: blueprint-2 never synced, so
    // the legacy protocol is still found through blueprint-1.
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(
        researchProtocolService.createProtocolVersion
      ).toHaveBeenCalledTimes(2)
    );
    expect(
      vi.mocked(researchProtocolService.createProtocolVersion).mock.calls[1]
    ).toEqual([
      'protocol-legacy',
      expect.objectContaining({
        blueprint_id: 'blueprint-3',
        parent_version_id: 'protocol-version-1',
      }),
    ]);
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  it('finds the legacy protocol through the last synced brief when edits stay pending after Save', async () => {
    // A draft-only legacy protocol, bound to the loaded brief.
    const legacyProtocol = {
      ...BRIEF_PROTOCOL,
      id: 'protocol-legacy',
      name: 'Research protocol',
    };
    // After the first save, its amendment is the draft, bound to blueprint-2.
    const amendedLegacyProtocol = {
      ...legacyProtocol,
      current_draft_version_id: 'protocol-version-2',
      versions: [
        ...legacyProtocol.versions,
        {
          id: 'protocol-version-2',
          question_version_id: 'question-version-1',
          blueprint_id: 'blueprint-2',
        },
      ],
    };
    let resolveSave: (
      value: Awaited<ReturnType<typeof createBlueprint>>
    ) => void = () => undefined;
    vi.mocked(createBlueprint)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveSave = resolve;
        })
      )
      .mockResolvedValueOnce(savedBriefResponse('blueprint-3'));
    vi.mocked(researchProtocolService.listProtocols)
      .mockResolvedValueOnce([legacyProtocol as never])
      .mockResolvedValue([amendedLegacyProtocol as never]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion).mockResolvedValue(
      amendedLegacyProtocol as never
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'Notes' }), {
      target: { value: 'Added while saving' },
    });
    await act(async () => resolveSave(savedBriefResponse('blueprint-2')));
    await waitFor(() =>
      expect(researchProtocolService.createProtocolVersion).toHaveBeenCalled()
    );
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled()
    );

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(
        researchProtocolService.createProtocolVersion
      ).toHaveBeenCalledTimes(2)
    );
    expect(
      vi.mocked(researchProtocolService.createProtocolVersion).mock.calls[1]
    ).toEqual([
      'protocol-legacy',
      expect.objectContaining({
        blueprint_id: 'blueprint-3',
        parent_version_id: 'protocol-version-2',
      }),
    ]);
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  it.each([
    { action: 'Retry', competing: false },
    { action: 'Save', competing: false },
    { action: 'Retry', competing: true },
  ])(
    'keeps the selected legacy protocol on $action after a lost amendment response (competing draft: $competing)',
    async ({ action, competing }) => {
      // A draft-only legacy protocol, bound to the loaded brief.
      const legacyProtocol = {
        ...BRIEF_PROTOCOL,
        id: 'protocol-legacy',
        name: 'Research protocol',
      };
      const other = { ...legacyProtocol, id: 'protocol-other', name: 'Other' };
      // The server committed the amendment, bound to blueprint-2, but the
      // response was lost.
      const amendedLegacyProtocol = {
        ...legacyProtocol,
        current_draft_version_id: 'protocol-version-2',
        versions: [
          ...legacyProtocol.versions,
          {
            id: 'protocol-version-2',
            parent_version_id: 'protocol-version-1',
            question_version_id: 'question-version-1',
            blueprint_id: 'blueprint-2',
            // JSON object keys can be reordered on the server.
            snapshot: {
              ...EXPECTED_SNAPSHOT,
              sources_search: {
                limit_per_provider: competing ? 50 : 25,
                providers: ['openalex', 'crossref'],
              },
            },
          },
        ],
      };
      vi.mocked(createBlueprint)
        .mockResolvedValueOnce(savedBriefResponse('blueprint-2'))
        .mockResolvedValue(savedBriefResponse('blueprint-3'));
      vi.mocked(researchProtocolService.listProtocols)
        .mockResolvedValueOnce([legacyProtocol, other] as never)
        .mockResolvedValue([other, amendedLegacyProtocol] as never);
      vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
        questionRecord('What changed?'),
      ]);
      vi.mocked(
        researchProtocolService.createProtocolVersion
      ).mockRejectedValueOnce(
        new APIErrorClass({
          message: 'Protocol service unavailable',
          status_code: 503,
          type: 'http_error',
        })
      );

      renderEditor();
      fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
      expect(await screen.findByRole('alert')).toHaveTextContent(
        'Protocol service unavailable'
      );

      fireEvent.click(screen.getByRole('button', { name: action }));
      await waitFor(() =>
        expect(researchProtocolService.listProtocols).toHaveBeenCalledTimes(2)
      );
      if (competing) {
        await waitFor(() =>
          expect(screen.getByRole('alert')).toHaveTextContent(
            'The brief protocol settings changed. Review the draft before saving again.'
          )
        );
      } else {
        await waitFor(() =>
          expect(screen.queryByRole('alert')).not.toBeInTheDocument()
        );
      }
      expect(
        researchProtocolService.createProtocolVersion
      ).toHaveBeenCalledTimes(action === 'Retry' ? 1 : 2);
      if (action === 'Save') {
        expect(
          researchProtocolService.createProtocolVersion
        ).toHaveBeenLastCalledWith(
          'protocol-legacy',
          expect.objectContaining({
            parent_version_id: 'protocol-version-2',
            blueprint_id: 'blueprint-3',
          })
        );
      }
      expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
      expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
    }
  );

  it('reuses the question version behind the legacy draft when the brief question is unchanged', async () => {
    const legacyProtocol = {
      ...BRIEF_PROTOCOL,
      id: 'protocol-legacy',
      name: 'Research protocol',
      current_approved_version_id: 'protocol-version-1',
    };
    // A collaborator published question version 2 with other text after the
    // legacy draft, which still references version 1.
    const draftQuestion = questionRecord('What changed?');
    const newer = questionRecord('Something else?', 'question-version-2');
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      legacyProtocol as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      {
        ...newer,
        versions: [
          ...(draftQuestion.versions ?? []),
          ...(newer.versions ?? []),
        ],
      },
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion).mockResolvedValue(
      legacyProtocol as never
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(researchProtocolService.createProtocolVersion).toHaveBeenCalled()
    );
    expect(researchProtocolService.createProtocolVersion).toHaveBeenCalledWith(
      'protocol-legacy',
      expect.objectContaining({
        question_version_id: 'question-version-1',
        blueprint_id: 'blueprint-2',
        parent_version_id: 'protocol-version-1',
      })
    );
    expect(
      researchProtocolService.createQuestionVersion
    ).not.toHaveBeenCalled();
  });

  it('leaves the protocol draft alone when another tab saved a newer brief during Save', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      BRIEF_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    // The first read loads the editor; by the time this tab's Save reaches
    // the amendment, another tab has saved blueprint-3.
    vi.mocked(getProject)
      .mockResolvedValueOnce({
        id: 'project-1',
        name: 'Research',
        blueprint_id: 'blueprint-1',
      })
      .mockResolvedValue({
        id: 'project-1',
        name: 'Research',
        blueprint_id: 'blueprint-3',
      });

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'This brief was saved again since this attempt.'
    );
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
    // The check runs right before the write, after the slower protocol reads.
    const checkOrder = vi.mocked(getProject).mock.invocationCallOrder;
    expect(checkOrder[checkOrder.length - 1]).toBeGreaterThan(
      vi.mocked(researchProtocolService.listQuestions).mock
        .invocationCallOrder[0]
    );

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() =>
      expect(getBlueprint).toHaveBeenLastCalledWith('blueprint-3')
    );
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
  });

  it('writes no question version when another tab saved a newer brief during Save', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      BRIEF_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(getProject)
      .mockResolvedValueOnce({
        id: 'project-1',
        name: 'Research',
        blueprint_id: 'blueprint-1',
      })
      .mockResolvedValue({
        id: 'project-1',
        name: 'Research',
        blueprint_id: 'blueprint-3',
      });

    renderEditor();
    fireEvent.change(
      await screen.findByRole('textbox', { name: 'Research question' }),
      { target: { value: 'What changed this week?' } }
    );
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'This brief was saved again since this attempt.'
    );
    expect(
      researchProtocolService.createQuestionVersion
    ).not.toHaveBeenCalled();
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
  });

  it('amends nothing when a newer save lands after the question version', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      BRIEF_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    // Another tab saves blueprint-3 while this tab writes the question version.
    vi.mocked(researchProtocolService.createQuestionVersion).mockImplementation(
      async () => {
        vi.mocked(getProject).mockResolvedValue({
          id: 'project-1',
          name: 'Research',
          blueprint_id: 'blueprint-3',
        });
        return questionRecord('What changed this week?', 'question-version-2');
      }
    );

    renderEditor();
    fireEvent.change(
      await screen.findByRole('textbox', { name: 'Research question' }),
      { target: { value: 'What changed this week?' } }
    );
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'This brief was saved again since this attempt.'
    );
    expect(researchProtocolService.createQuestionVersion).toHaveBeenCalledTimes(
      1
    );
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
  });

  it('creates no first brief protocol when another tab saved a newer brief during Save', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([]);
    vi.mocked(getProject)
      .mockResolvedValueOnce({
        id: 'project-1',
        name: 'Research',
        blueprint_id: 'blueprint-1',
      })
      .mockResolvedValue({
        id: 'project-1',
        name: 'Research',
        blueprint_id: 'blueprint-3',
      });

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'This brief was saved again since this attempt.'
    );
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  it('creates no first brief protocol when a newer save lands after the question', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([]);
    // Another tab saves blueprint-3 while this tab creates the question.
    vi.mocked(researchProtocolService.createQuestion).mockImplementation(
      async () => {
        vi.mocked(getProject).mockResolvedValue({
          id: 'project-1',
          name: 'Research',
          blueprint_id: 'blueprint-3',
        });
        return questionRecord('What changed?', 'question-version-new');
      }
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'This brief was saved again since this attempt.'
    );
    expect(researchProtocolService.createQuestion).toHaveBeenCalledTimes(1);
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  it('creates a question version before amending when the brief question changed', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      BRIEF_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createQuestionVersion).mockResolvedValue(
      questionRecord('What changed this week?', 'question-version-2')
    );
    vi.mocked(researchProtocolService.createProtocolVersion).mockResolvedValue(
      BRIEF_PROTOCOL as never
    );

    renderEditor();
    fireEvent.change(
      await screen.findByRole('textbox', { name: 'Research question' }),
      { target: { value: 'What changed this week? ' } }
    );
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(researchProtocolService.createProtocolVersion).toHaveBeenCalled()
    );
    expect(researchProtocolService.createQuestionVersion).toHaveBeenCalledWith(
      'question-1',
      {
        question: 'What changed this week?',
        framework: {},
        parent_version_id: 'question-version-1',
      }
    );
    expect(researchProtocolService.createProtocolVersion).toHaveBeenCalledWith(
      'protocol-1',
      expect.objectContaining({
        question_version_id: 'question-version-2',
        blueprint_id: 'blueprint-2',
        parent_version_id: 'protocol-version-1',
      })
    );
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
  });

  it('amends from the approved draft when a brief is saved again after approval', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      APPROVED_BRIEF_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion).mockResolvedValue(
      APPROVED_BRIEF_PROTOCOL as never
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(researchProtocolService.createProtocolVersion).toHaveBeenCalled()
    );
    expect(researchProtocolService.createProtocolVersion).toHaveBeenCalledWith(
      'protocol-1',
      expect.objectContaining({
        parent_version_id: 'protocol-version-1',
        blueprint_id: 'blueprint-2',
      })
    );
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('reports a brief protocol without a draft version and amends nothing', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      { ...BRIEF_PROTOCOL, current_draft_version_id: null } as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The brief protocol has no draft version.'
    );
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
  });

  it('reports a brief protocol whose question is missing and amends nothing', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      BRIEF_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      {
        ...questionRecord('What changed?', 'question-version-other'),
        id: 'question-other',
      },
    ]);

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The brief protocol question was not found.'
    );
    expect(
      researchProtocolService.createQuestionVersion
    ).not.toHaveBeenCalled();
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
  });

  it('makes no protocol calls when a brief is saved with a blank question', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );

    renderEditor();
    fireEvent.change(
      await screen.findByRole('textbox', { name: 'Research question' }),
      { target: { value: '   ' } }
    );
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(createBlueprint).toHaveBeenCalled());
    await screen.findByRole('button', { name: 'Save' });
    expect(vi.mocked(createBlueprint).mock.calls[0][1].parameters).toEqual(
      expect.objectContaining({ research_question: '   ' })
    );
    for (const method of [
      'listQuestions',
      'createQuestion',
      'createQuestionVersion',
      'listProtocols',
      'createProtocol',
      'createProtocolVersion',
    ] as const) {
      expect(researchProtocolService[method]).not.toHaveBeenCalled();
    }
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('shows the brief waiting message for a saved brief without an approved protocol', async () => {
    renderEditor('project-1', null);
    expect(
      await screen.findByText(
        "An independent supervisor must approve this brief's protocol before it can start."
      )
    ).toBeInTheDocument();
    expect(
      screen.queryByText('Approve a protocol version before starting a run.')
    ).not.toBeInTheDocument();
  });

  it('marks a saved brief unsaved when a setup field changes after save', async () => {
    renderEditor();
    const start = await screen.findByRole('button', { name: 'Start run' });
    const confirm = screen.getByRole('checkbox', { name: 'Confirm scope' });
    fireEvent.click(confirm);
    expect(start).toBeEnabled();

    fireEvent.change(
      screen.getByRole('textbox', { name: 'Research question' }),
      {
        target: { value: 'What changed this week?' },
      }
    );
    fireEvent.click(confirm);

    expect(confirm).toBeChecked();
    expect(start).toBeDisabled();
    expect(
      screen.getByText('Save your changes before starting a run.')
    ).toBeInTheDocument();
    fireEvent.click(start);
    expect(startRun).not.toHaveBeenCalled();
  });

  it('keeps an unedited saved brief startable when only the scope confirmation toggles', async () => {
    renderEditor();
    const start = await screen.findByRole('button', { name: 'Start run' });
    const confirm = screen.getByRole('checkbox', { name: 'Confirm scope' });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    expect(start).toBeDisabled();
    fireEvent.click(confirm);

    expect(start).toBeEnabled();
    expect(
      screen.queryByText('Save your changes before starting a run.')
    ).not.toBeInTheDocument();
  });

  it('shows the server reason when starting a run is rejected', async () => {
    vi.mocked(startRun).mockRejectedValue(
      new APIErrorClass({
        message:
          'Scope confirmation does not match effective Daily Brief parameters',
        status_code: 422,
        type: 'http_error',
      })
    );

    renderEditor();
    const start = await screen.findByRole('button', { name: 'Start run' });
    fireEvent.click(screen.getByRole('checkbox', { name: 'Confirm scope' }));
    fireEvent.click(start);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(
      'Scope confirmation does not match effective Daily Brief parameters'
    );
    expect(alert).not.toHaveTextContent('Failed to start run.');
  });

  it('retries the start from the alert after a rejected start', async () => {
    vi.mocked(startRun)
      .mockRejectedValueOnce(
        new APIErrorClass({
          message:
            'Scope confirmation does not match effective Daily Brief parameters',
          status_code: 422,
          type: 'http_error',
        })
      )
      .mockResolvedValueOnce({ id: 'run-1' });

    renderEditor();
    const start = await screen.findByRole('button', { name: 'Start run' });
    fireEvent.click(screen.getByRole('checkbox', { name: 'Confirm scope' }));
    fireEvent.click(start);
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Scope confirmation does not match effective Daily Brief parameters'
    );

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(startRun).toHaveBeenCalledTimes(2));
    const [first, second] = vi.mocked(startRun).mock.calls;
    expect(second).toEqual(first);
    expect(second[0]).toBe('blueprint-1');
    expect(second[1]).toEqual(
      expect.objectContaining({
        scope_confirmation: expect.objectContaining({ confirmed: true }),
      })
    );
    await waitFor(() =>
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    );
    expect(getProject).toHaveBeenCalledTimes(1);
    for (const method of Object.values(researchProtocolService)) {
      expect(method).not.toHaveBeenCalled();
    }
  });

  it('retries the failed start, not an earlier protocol step', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([]);
    vi.mocked(researchProtocolService.createQuestion).mockResolvedValue(
      questionRecord('What changed?', 'question-version-new')
    );
    vi.mocked(researchProtocolService.createProtocol).mockRejectedValueOnce(
      new APIErrorClass({
        message: 'Protocol service unavailable',
        status_code: 503,
        type: 'http_error',
      })
    );
    vi.mocked(startRun)
      .mockRejectedValueOnce(
        new APIErrorClass({
          message: 'Run queue unavailable',
          status_code: 503,
          type: 'http_error',
        })
      )
      .mockResolvedValueOnce({ id: 'run-1' });

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Protocol service unavailable'
    );

    fireEvent.click(screen.getByRole('checkbox', { name: 'Confirm scope' }));
    const start = screen.getByRole('button', { name: 'Start run' });
    await waitFor(() => expect(start).toBeEnabled());
    fireEvent.click(start);
    const alert = await screen.findByRole('alert');
    await waitFor(() =>
      expect(alert).toHaveTextContent('Run queue unavailable')
    );
    expect(alert).not.toHaveTextContent('Protocol service unavailable');

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(startRun).toHaveBeenCalledTimes(2));
    expect(startRun).toHaveBeenLastCalledWith(
      'blueprint-2',
      expect.objectContaining({ protocol_version_id: 'protocol-version-2' })
    );
    expect(researchProtocolService.createProtocol).toHaveBeenCalledTimes(1);
  });

  it('offers Retry for a failed start only while the start could run', async () => {
    vi.mocked(startRun)
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce({ id: 'run-1' });

    renderEditor();
    const start = await screen.findByRole('button', { name: 'Start run' });
    const confirm = screen.getByRole('checkbox', { name: 'Confirm scope' });
    fireEvent.click(confirm);
    fireEvent.click(start);
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Failed to start run.'
    );

    // Clearing the scope confirmation blocks Start run, so Retry is blocked too.
    fireEvent.click(confirm);
    const retry = screen.getByRole('button', { name: 'Retry' });
    expect(start).toBeDisabled();
    expect(retry).toBeDisabled();
    fireEvent.click(retry);
    expect(startRun).toHaveBeenCalledTimes(1);

    fireEvent.click(confirm);
    expect(retry).toBeEnabled();
    fireEvent.click(retry);
    await waitFor(() => expect(startRun).toHaveBeenCalledTimes(2));
  });

  it('shows the reason the protocol step gave when the brief protocol has no draft', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      { ...BRIEF_PROTOCOL, current_draft_version_id: null } as never,
    ]);

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('The brief protocol has no draft version.');
    expect(alert).not.toHaveTextContent(
      'The brief was saved, but its protocol draft could not be created.'
    );
  });

  it('shows fixed text instead of a raw client error when a start fails', async () => {
    vi.mocked(startRun).mockRejectedValue(new TypeError('Failed to fetch'));

    renderEditor();
    const start = await screen.findByRole('button', { name: 'Start run' });
    fireEvent.click(screen.getByRole('checkbox', { name: 'Confirm scope' }));
    fireEvent.click(start);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Failed to start run.');
    expect(alert).not.toHaveTextContent('Failed to fetch');
  });

  it('reports a failed protocol step and retries Save without a duplicate question', async () => {
    vi.mocked(createBlueprint)
      .mockResolvedValueOnce(savedBriefResponse('blueprint-2'))
      .mockResolvedValueOnce(savedBriefResponse('blueprint-3'));
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([]);
    vi.mocked(researchProtocolService.createQuestion).mockResolvedValue(
      questionRecord('What changed?', 'question-version-new')
    );
    vi.mocked(researchProtocolService.createProtocol)
      .mockRejectedValueOnce({})
      .mockResolvedValueOnce(BRIEF_PROTOCOL as never);

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The brief was saved, but its protocol draft could not be created.'
    );

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(researchProtocolService.createProtocol).toHaveBeenCalledTimes(2)
    );
    expect(researchProtocolService.createQuestion).toHaveBeenCalledTimes(1);
    expect(
      vi.mocked(researchProtocolService.createProtocol).mock.calls[1][1]
    ).toEqual(
      expect.objectContaining({
        question_version_id: 'question-version-new',
        blueprint_id: 'blueprint-3',
      })
    );
    await waitFor(() =>
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    );
  });

  it('confirms the exact saved question so a padded brief question can start', async () => {
    vi.mocked(getBlueprint).mockResolvedValue({
      ...SAVED_BRIEF,
      parameters: {
        ...BRIEF_PARAMETERS,
        research_question: '  What changed?  ',
      },
    });
    vi.mocked(startRun).mockResolvedValue({ id: 'run-1' });

    renderEditor();
    const start = await screen.findByRole('button', { name: 'Start run' });
    fireEvent.click(screen.getByRole('checkbox', { name: 'Confirm scope' }));
    fireEvent.click(start);

    expect(startRun).toHaveBeenCalledWith(
      'blueprint-1',
      expect.objectContaining({
        scope_confirmation: expect.objectContaining({
          research_question: '  What changed?  ',
        }),
      })
    );
  });

  it('creates the protocol draft for a saved brief even when newer edits keep the editor unsaved', async () => {
    let resolveSave: (
      value: Awaited<ReturnType<typeof createBlueprint>>
    ) => void = () => undefined;
    vi.mocked(createBlueprint).mockReturnValue(
      new Promise((resolve) => {
        resolveSave = resolve;
      })
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([]);
    vi.mocked(researchProtocolService.createQuestion).mockResolvedValue(
      questionRecord('What changed?', 'question-version-new')
    );
    vi.mocked(researchProtocolService.createProtocol).mockResolvedValue(
      BRIEF_PROTOCOL as never
    );

    const onBlueprintSaved = vi.fn();
    renderEditor('project-1', 'protocol-version-2', onBlueprintSaved);
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'Notes' }), {
      target: { value: 'Added while saving' },
    });
    await act(async () => resolveSave(savedBriefResponse('blueprint-2')));

    await waitFor(() =>
      expect(researchProtocolService.createProtocol).toHaveBeenCalled()
    );
    expect(researchProtocolService.createProtocol).toHaveBeenCalledWith(
      'project-1',
      expect.objectContaining({
        blueprint_id: 'blueprint-2',
        snapshot: EXPECTED_SNAPSHOT,
      })
    );
    expect(onBlueprintSaved).toHaveBeenLastCalledWith(
      'blueprint-2',
      'daily_research_brief'
    );
    expect(screen.getByRole('button', { name: 'Start run' })).toBeDisabled();
    expect(
      screen.getByText('Save your changes before starting a run.')
    ).toBeInTheDocument();
  });

  it('retries only the protocol step from the alert after a protocol failure', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([]);
    vi.mocked(researchProtocolService.createQuestion).mockResolvedValue(
      questionRecord('What changed?', 'question-version-new')
    );
    vi.mocked(researchProtocolService.createProtocol)
      .mockRejectedValueOnce(
        new APIErrorClass({
          message: 'Protocol service unavailable',
          status_code: 503,
          type: 'http_error',
        })
      )
      .mockResolvedValueOnce(BRIEF_PROTOCOL as never);

    vi.mocked(getProject)
      .mockResolvedValueOnce({
        id: 'project-1',
        name: 'Research',
        blueprint_id: 'blueprint-1',
      })
      .mockResolvedValue({
        id: 'project-1',
        name: 'Research',
        blueprint_id: 'blueprint-2',
      });

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Protocol service unavailable'
    );

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() =>
      expect(researchProtocolService.createProtocol).toHaveBeenCalledTimes(2)
    );
    expect(
      vi.mocked(researchProtocolService.createProtocol).mock.calls[1][1]
    ).toEqual(
      expect.objectContaining({
        question_version_id: 'question-version-new',
        blueprint_id: 'blueprint-2',
      })
    );
    expect(createBlueprint).toHaveBeenCalledTimes(1);
    expect(researchProtocolService.createQuestion).toHaveBeenCalledTimes(1);
    expect(getBlueprint).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    );
  });

  it('drops a protocol retry once a newer save owns the brief', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([]);
    vi.mocked(researchProtocolService.createQuestion).mockResolvedValue(
      questionRecord('What changed?', 'question-version-new')
    );
    vi.mocked(researchProtocolService.createProtocol).mockRejectedValueOnce(
      new APIErrorClass({
        message: 'Protocol service unavailable',
        status_code: 503,
        type: 'http_error',
      })
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Protocol service unavailable'
    );

    // Another tab saves blueprint-3 before this tab presses Retry.
    vi.mocked(getProject).mockResolvedValue({
      id: 'project-1',
      name: 'Research',
      blueprint_id: 'blueprint-3',
    });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'This brief was saved again since this attempt.'
    );
    expect(researchProtocolService.createProtocol).toHaveBeenCalledTimes(1);
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
    expect(getBlueprint).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(getBlueprint).toHaveBeenCalledTimes(2));
    expect(getBlueprint).toHaveBeenLastCalledWith('blueprint-3');
    expect(researchProtocolService.createProtocol).toHaveBeenCalledTimes(1);
  });

  it('amends the legacy protocol when a brief approved before the fixed protocol name is saved again', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      LEGACY_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion).mockResolvedValue(
      LEGACY_PROTOCOL as never
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(researchProtocolService.createProtocolVersion).toHaveBeenCalled()
    );
    expect(researchProtocolService.createProtocolVersion).toHaveBeenCalledTimes(
      1
    );
    expect(researchProtocolService.createProtocolVersion).toHaveBeenCalledWith(
      'protocol-legacy',
      expect.objectContaining({
        question_version_id: 'question-version-1',
        blueprint_id: 'blueprint-2',
        parent_version_id: 'protocol-version-1',
      })
    );
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  it('retries a failed legacy amendment from the alert on the same legacy protocol', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      LEGACY_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion)
      .mockRejectedValueOnce({})
      .mockResolvedValueOnce(LEGACY_PROTOCOL as never);

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The brief was saved, but its protocol draft could not be created.'
    );

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() =>
      expect(
        researchProtocolService.createProtocolVersion
      ).toHaveBeenCalledTimes(2)
    );
    expect(
      vi.mocked(researchProtocolService.createProtocolVersion).mock.calls[1]
    ).toEqual([
      'protocol-legacy',
      expect.objectContaining({
        blueprint_id: 'blueprint-2',
        parent_version_id: 'protocol-version-1',
      }),
    ]);
    expect(createBlueprint).toHaveBeenCalledTimes(1);
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  it('amends the same legacy protocol when Save is pressed again after a failed amendment', async () => {
    vi.mocked(createBlueprint)
      .mockResolvedValueOnce(savedBriefResponse('blueprint-2'))
      .mockResolvedValueOnce(savedBriefResponse('blueprint-3'));
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      LEGACY_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion)
      .mockRejectedValueOnce({})
      .mockResolvedValueOnce(LEGACY_PROTOCOL as never);

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The brief was saved, but its protocol draft could not be created.'
    );

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(
        researchProtocolService.createProtocolVersion
      ).toHaveBeenCalledTimes(2)
    );
    expect(
      vi.mocked(researchProtocolService.createProtocolVersion).mock.calls[1]
    ).toEqual([
      'protocol-legacy',
      expect.objectContaining({
        blueprint_id: 'blueprint-3',
        parent_version_id: 'protocol-version-1',
      }),
    ]);
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });

  // Mutation check for BlueprintEditor.tsx:172. Replace the project guard with else.
  // pnpm --dir frontend exec vitest run BlueprintEditor.test.tsx -t 'after a stale retry'
  it('retains the legacy binding after a stale retry reloads an unsynced brief', async () => {
    vi.mocked(createBlueprint)
      .mockResolvedValueOnce(savedBriefResponse('blueprint-2'))
      .mockResolvedValueOnce(savedBriefResponse('blueprint-4'));
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      LEGACY_PROTOCOL as never,
    ]);
    vi.mocked(researchProtocolService.listQuestions).mockResolvedValue([
      questionRecord('What changed?'),
    ]);
    vi.mocked(researchProtocolService.createProtocolVersion)
      .mockRejectedValueOnce({})
      .mockResolvedValueOnce(LEGACY_PROTOCOL as never);

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    await screen.findByRole('alert');

    // The other tab saved its blueprint but never amended the protocol.
    const newer = { id: 'project-1', blueprint_id: 'blueprint-3' };
    vi.mocked(getProject)
      .mockResolvedValueOnce(newer)
      .mockResolvedValueOnce(newer);
    vi.mocked(getBlueprint).mockResolvedValueOnce(
      savedBriefResponse('blueprint-3')
    );
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'This brief was saved again since this attempt.'
    );
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(researchProtocolService.listProtocols).toHaveBeenCalledTimes(2)
    );
    await screen.findByRole('button', { name: 'Save' });
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
    expect(
      researchProtocolService.createProtocolVersion
    ).toHaveBeenLastCalledWith(
      'protocol-legacy',
      expect.objectContaining({
        blueprint_id: 'blueprint-4',
        parent_version_id: 'protocol-version-1',
      })
    );
  });

  it('creates the brief protocol on re-save when the only protocol is bound to another blueprint', async () => {
    vi.mocked(createBlueprint).mockResolvedValue(
      savedBriefResponse('blueprint-2')
    );
    vi.mocked(researchProtocolService.listProtocols).mockResolvedValue([
      {
        ...LEGACY_PROTOCOL,
        versions: [
          { ...LEGACY_PROTOCOL.versions[0], blueprint_id: 'blueprint-other' },
        ],
      } as never,
    ]);
    vi.mocked(researchProtocolService.createQuestion).mockResolvedValue(
      questionRecord('What changed?', 'question-version-new')
    );
    vi.mocked(researchProtocolService.createProtocol).mockResolvedValue(
      BRIEF_PROTOCOL as never
    );

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(researchProtocolService.createProtocol).toHaveBeenCalled()
    );
    expect(researchProtocolService.createQuestion).toHaveBeenCalledWith(
      'project-1',
      { question: 'What changed?', framework: {} }
    );
    expect(researchProtocolService.createProtocol).toHaveBeenCalledWith(
      'project-1',
      {
        name: 'Daily Research Brief protocol',
        question_version_id: 'question-version-new',
        blueprint_id: 'blueprint-2',
        snapshot: EXPECTED_SNAPSHOT,
      }
    );
    expect(
      researchProtocolService.createProtocolVersion
    ).not.toHaveBeenCalled();
  });

  it('makes no protocol calls when a non-brief blueprint is saved', async () => {
    vi.mocked(getBlueprint).mockResolvedValue({
      id: 'blueprint-1',
      name: 'Paper discovery',
      steps: [TEMPLATE_STEPS[0]],
      parameters: { topic: 'Saved method', research_question: 'Unrelated' },
    });
    vi.mocked(createBlueprint).mockResolvedValue({
      id: 'blueprint-2',
      name: 'Paper discovery',
      steps: [TEMPLATE_STEPS[0]],
      parameters: { topic: 'Saved method', research_question: 'Unrelated' },
    });

    renderEditor();
    fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
    await waitFor(() => expect(createBlueprint).toHaveBeenCalled());
    await screen.findByRole('button', { name: 'Save' });
    expect(researchProtocolService.listProtocols).not.toHaveBeenCalled();
    expect(researchProtocolService.createQuestion).not.toHaveBeenCalled();
    expect(researchProtocolService.createProtocol).not.toHaveBeenCalled();
  });
});

describe('StepCard contract', () => {
  it('offers exactly the six backend-supported step types', () => {
    render(
      <StepCard
        step={TEMPLATE_STEPS[0]}
        index={0}
        totalSteps={1}
        onChange={vi.fn()}
        onMoveUp={vi.fn()}
        onMoveDown={vi.fn()}
        onRemove={vi.fn()}
      />
    );
    fireEvent.click(screen.getByRole('button', { name: /search step/i }));
    const typeSelect = screen.getByRole('combobox', { name: 'Step type' });
    expect(
      within(typeSelect)
        .getAllByRole('option')
        .map((option) => option.getAttribute('value'))
    ).toEqual([
      'search',
      'screen',
      'extract',
      'synthesize',
      'verify',
      'export',
    ]);
  });
});
