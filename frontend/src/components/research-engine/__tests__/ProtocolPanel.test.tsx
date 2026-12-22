import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ProtocolPanel } from '../ProtocolPanel';
import {
  useProtocolActions,
  useProtocolDeviations,
  useProtocolRegistrations,
  useResearchProtocols,
  useResearchQuestions,
} from '@/hooks/useResearchProtocols';

vi.mock('@/hooks/useResearchProtocols', () => ({
  useResearchQuestions: vi.fn(),
  useResearchProtocols: vi.fn(),
  useProtocolActions: vi.fn(),
  useProtocolRegistrations: vi.fn(),
  useProtocolDeviations: vi.fn(),
}));

interface MutationStub {
  mutate: ReturnType<typeof vi.fn>;
  isPending: boolean;
  error: null;
}

interface ActionStubs {
  createQuestion: MutationStub;
  createQuestionVersion: MutationStub;
  createProtocol: MutationStub;
  createVersion: MutationStub;
  approve: MutationStub;
  register: MutationStub;
  recordDeviation: MutationStub;
}

const mutation = (): MutationStub => ({
  mutate: vi.fn(),
  isPending: false,
  error: null,
});

const question = {
  id: 'question-1',
  project_id: 'collection-1',
  current_version_id: 'question-version-2',
  current_version: {
    id: 'question-version-2',
    question_id: 'question-1',
    version: 2,
    parent_version_id: 'question-version-1',
    question: 'Does the intervention improve recovery?',
    hypothesis: null,
    scope: 'Adults',
    framework: {},
    content_hash: 'q'.repeat(64),
    author_user_id: 'editor-1',
    created_at: '2026-01-02T00:00:00Z',
  },
  versions: [],
  created_at: '2026-01-01T00:00:00Z',
};

const initialVersion = {
  id: 'protocol-version-1',
  protocol_id: 'protocol-1',
  version: 1,
  parent_version_id: null,
  question_version_id: 'question-version-1',
  blueprint_id: 'blueprint-1',
  execution_plan: {
    blueprint_id: 'blueprint-1',
    blueprint_version: 1,
    steps: [],
    parameters: {},
  },
  snapshot: {
    eligibility: { population: 'Adults' },
    sources_search: {},
    selection: {},
    extraction: {},
    appraisal_synthesis: {},
    outcomes: {},
    reviewer_mode: {},
  },
  content_hash: 'a'.repeat(64),
  status: 'approved',
  change_kind: 'initial',
  amendment_reason: null,
  author_user_id: 'editor-1',
  approved_by_user_id: 'supervisor-1',
  approved_at: '2026-01-01T12:00:00Z',
  superseded_at: null,
  created_at: '2026-01-01T00:00:00Z',
};

const draftVersion = {
  ...initialVersion,
  id: 'protocol-version-2',
  version: 2,
  parent_version_id: 'protocol-version-1',
  question_version_id: 'question-version-2',
  snapshot: {
    ...initialVersion.snapshot,
    eligibility: { population: 'Adults over 50' },
  },
  content_hash: 'b'.repeat(64),
  status: 'draft',
  change_kind: 'amendment',
  amendment_reason: 'Narrow the population',
  approved_by_user_id: null,
  approved_at: null,
  created_at: '2026-01-02T00:00:00Z',
};

function arrange(
  canApprove: boolean,
  extraProtocols: Array<Record<string, unknown>> = [],
  canManage = true,
  protocolName = 'Recovery protocol'
): ActionStubs {
  vi.mocked(useResearchQuestions).mockReturnValue({
    data: [{ ...question, versions: [question.current_version] }],
    isLoading: false,
    error: null,
  } as ReturnType<typeof useResearchQuestions>);
  vi.mocked(useResearchProtocols).mockReturnValue({
    data: [
      {
        id: 'protocol-1',
        project_id: 'collection-1',
        name: protocolName,
        current_draft_version_id: draftVersion.id,
        current_approved_version_id: initialVersion.id,
        versions: [
          { ...initialVersion, can_approve: false },
          { ...draftVersion, can_approve: canApprove },
        ],
        can_edit: true,
        can_manage: canManage,
        can_approve: canApprove,
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-02T00:00:00Z',
      },
      ...extraProtocols,
    ],
    isLoading: false,
    error: null,
  } as ReturnType<typeof useResearchProtocols>);
  const actions = {
    createQuestion: mutation(),
    createQuestionVersion: mutation(),
    createProtocol: mutation(),
    createVersion: mutation(),
    approve: mutation(),
    register: mutation(),
    recordDeviation: mutation(),
  };
  vi.mocked(useProtocolActions).mockReturnValue(
    actions as ReturnType<typeof useProtocolActions>
  );
  vi.mocked(useProtocolRegistrations).mockReturnValue({
    data: [],
  } as ReturnType<typeof useProtocolRegistrations>);
  vi.mocked(useProtocolDeviations).mockReturnValue({ data: [] } as ReturnType<
    typeof useProtocolDeviations
  >);
  return actions;
}

describe('ProtocolPanel', () => {
  beforeEach(() => vi.clearAllMocks());

  it('shows version provenance, snapshot differences, and approved binding', () => {
    arrange(false);
    const onApprovedVersionChange = vi.fn();
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        readOnly={false}
        onApprovedVersionChange={onApprovedVersionChange}
      />
    );

    expect(screen.getAllByText('Version 2')).toHaveLength(2);
    expect(screen.getByText(/Narrow the population/)).toBeInTheDocument();
    fireEvent.click(screen.getAllByText('Compare snapshot')[1]);
    expect(
      screen.getByText('Changed sections: eligibility')
    ).toBeInTheDocument();
    expect(screen.getByText(/Approved by supervisor-1/)).toBeInTheDocument();
    expect(screen.getByText(/Protocol content hash:/)).toBeInTheDocument();
    expect(
      screen.getByText(/independent assigned supervisor/)
    ).toBeInTheDocument();
    expect(onApprovedVersionChange).toHaveBeenCalledWith('protocol-version-1');
  });

  it('lets only a server-authorized supervisor approve the exact version and hash', () => {
    const actions = arrange(true);
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );

    fireEvent.change(screen.getByRole('textbox', { name: 'Approval reason' }), {
      target: { value: 'Independent review completed' },
    });
    fireEvent.click(
      screen.getByRole('button', { name: 'Approve exact version' })
    );

    expect(actions.approve.mutate).toHaveBeenCalledWith(
      {
        protocolId: 'protocol-1',
        versionId: 'protocol-version-2',
        body: expect.objectContaining({
          expected_protocol_version: 2,
          expected_content_hash: 'b'.repeat(64),
          expected_current_approved_version_id: 'protocol-version-1',
          reason: 'Independent review completed',
        }),
      },
      expect.any(Object)
    );
    const firstApprovalKey = actions.approve.mutate.mock.calls[0][0].body
      .idempotency_key as string;
    fireEvent.click(
      screen.getByRole('button', { name: 'Approve exact version' })
    );
    expect(actions.approve.mutate.mock.calls[1][0].body.idempotency_key).toBe(
      firstApprovalKey
    );
    fireEvent.change(screen.getByRole('textbox', { name: 'Approval reason' }), {
      target: { value: 'Updated independent review rationale' },
    });
    fireEvent.click(
      screen.getByRole('button', { name: 'Approve exact version' })
    );
    expect(
      actions.approve.mutate.mock.calls[2][0].body.idempotency_key
    ).not.toBe(firstApprovalKey);

    fireEvent.click(screen.getByText('Recorded registration receipts'));
    fireEvent.change(
      screen.getByRole('textbox', { name: 'Registry provider' }),
      {
        target: { value: 'OSF' },
      }
    );
    fireEvent.change(
      screen.getByRole('textbox', {
        name: 'External registration identifier',
      }),
      { target: { value: 'osf-123' } }
    );
    fireEvent.change(
      screen.getByRole('textbox', {
        name: 'External registration receipt (JSON)',
      }),
      { target: { value: '{"record_id":"osf-123"}' } }
    );
    fireEvent.click(screen.getByRole('button', { name: 'Record receipt' }));
    expect(actions.register.mutate).toHaveBeenCalledWith(
      {
        protocolId: 'protocol-1',
        body: expect.objectContaining({
          protocol_version_id: 'protocol-version-1',
          protocol_version_hash: 'a'.repeat(64),
          provider: 'OSF',
          external_identifier: 'osf-123',
          receipt: { record_id: 'osf-123' },
          status: 'registered',
        }),
      },
      expect.any(Object)
    );
  });

  it('requires a receipt object before registering and limits registration to managers', () => {
    const actions = arrange(false, [], false);
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );

    fireEvent.click(screen.getByText('Recorded registration receipts'));
    expect(
      screen.queryByRole('textbox', { name: 'Registry provider' })
    ).not.toBeInTheDocument();
    expect(actions.register.mutate).not.toHaveBeenCalled();
  });

  it('rejects malformed registration receipt JSON before calling the API', () => {
    const actions = arrange(false);
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );

    fireEvent.click(screen.getByText('Recorded registration receipts'));
    fireEvent.change(
      screen.getByRole('textbox', { name: 'Registry provider' }),
      {
        target: { value: 'OSF' },
      }
    );
    fireEvent.change(
      screen.getByRole('textbox', {
        name: 'External registration identifier',
      }),
      { target: { value: 'osf-123' } }
    );
    fireEvent.change(
      screen.getByRole('textbox', {
        name: 'External registration receipt (JSON)',
      }),
      { target: { value: '{invalid' } }
    );
    fireEvent.click(screen.getByRole('button', { name: 'Record receipt' }));

    expect(
      screen.getByText(
        'Enter the external registry receipt as a non-empty JSON object.'
      )
    ).toBeInTheDocument();
    expect(actions.register.mutate).not.toHaveBeenCalled();
  });

  it('records a run-bound deviation for an approved protocol version', () => {
    const actions = arrange(false);
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );

    fireEvent.click(screen.getByText('Protocol deviations (0)'));
    fireEvent.change(screen.getByLabelText('Deviation run ID'), {
      target: { value: 'run-1' },
    });
    fireEvent.change(
      screen.getByLabelText('Deviation output reference (optional)'),
      {
        target: { value: 'step-1' },
      }
    );
    fireEvent.change(screen.getByLabelText('Observed protocol difference'), {
      target: { value: 'One additional database was searched' },
    });
    fireEvent.change(screen.getByLabelText('Deviation rationale'), {
      target: { value: 'The primary index was temporarily unavailable' },
    });
    fireEvent.change(screen.getByLabelText('Deviation disposition'), {
      target: { value: 'documented' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Record deviation' }));

    expect(actions.recordDeviation.mutate).toHaveBeenCalledWith(
      {
        protocolId: 'protocol-1',
        body: {
          protocol_version_id: 'protocol-version-1',
          run_id: 'run-1',
          output_reference: 'step-1',
          observed_difference: 'One additional database was searched',
          rationale: 'The primary index was temporarily unavailable',
          disposition: 'documented',
        },
      },
      expect.any(Object)
    );
  });

  it('does not expose an approval bound to a different execution blueprint', () => {
    arrange(false);
    const onApprovedVersionChange = vi.fn();
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-2"
        readOnly={false}
        onApprovedVersionChange={onApprovedVersionChange}
      />
    );

    expect(
      screen.getByText(/current execution blueprint differs/)
    ).toBeInTheDocument();
    expect(onApprovedVersionChange).toHaveBeenCalledWith(undefined);
  });

  it('replaces the question and snapshot forms with the brief setup line for a Daily Research Brief', () => {
    arrange(true, [], true, 'Daily Research Brief protocol');
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        dailyBrief
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );

    expect(
      screen.queryByRole('textbox', { name: 'Research question' })
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole('textbox', { name: 'Protocol eligibility' })
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(
        /This protocol is created from the Daily Research Brief setup/
      )
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: 'Approve exact version' })
    ).toBeInTheDocument();
    expect(screen.getAllByText('Compare snapshot')).toHaveLength(2);
    expect(screen.getByText('Approved version 1')).toBeInTheDocument();
  });

  it('keeps the question and snapshot forms for a non-brief blueprint', () => {
    arrange(true);
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );

    expect(
      screen.getByRole('textbox', { name: 'Research question' })
    ).toBeInTheDocument();
    expect(
      screen.getByRole('textbox', { name: 'Protocol eligibility' })
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/created from the Daily Research Brief setup/)
    ).not.toBeInTheDocument();
  });

  it('selects the Daily Research Brief protocol by default for a brief blueprint', () => {
    const briefDraft = {
      ...initialVersion,
      id: 'brief-version-1',
      protocol_id: 'protocol-brief',
      blueprint_id: 'blueprint-brief',
      content_hash: 'c'.repeat(64),
      status: 'draft',
      approved_by_user_id: null,
      approved_at: null,
      can_approve: true,
    };
    arrange(false, [
      {
        id: 'protocol-brief',
        project_id: 'collection-1',
        name: 'Daily Research Brief protocol',
        current_draft_version_id: briefDraft.id,
        current_approved_version_id: null,
        versions: [briefDraft],
        can_edit: true,
        can_manage: true,
        can_approve: true,
        created_at: '2026-01-03T00:00:00Z',
        updated_at: '2026-01-03T00:00:00Z',
      },
    ]);
    const onApprovedVersionChange = vi.fn();
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-brief"
        dailyBrief
        readOnly={false}
        onApprovedVersionChange={onApprovedVersionChange}
      />
    );

    expect(screen.getByLabelText('Protocol record')).toHaveValue(
      'protocol-brief'
    );
    expect(screen.getByText(/No approved protocol exists/)).toBeInTheDocument();
    expect(
      screen.getByText(/Approval is bound to version 1 and hash c{64}/)
    ).toBeInTheDocument();
    expect(onApprovedVersionChange).toHaveBeenLastCalledWith(undefined);

    fireEvent.change(screen.getByLabelText('Protocol record'), {
      target: { value: 'protocol-1' },
    });
    expect(screen.getByText('Approved version 1')).toBeInTheDocument();
  });

  it('shows the stored snapshot of a first brief draft for review', () => {
    arrange(true);
    const singleDraft = {
      ...draftVersion,
      parent_version_id: null,
      can_approve: true,
    };
    vi.mocked(useResearchProtocols).mockReturnValue({
      data: [
        {
          id: 'protocol-1',
          project_id: 'collection-1',
          name: 'Daily Research Brief protocol',
          current_draft_version_id: singleDraft.id,
          current_approved_version_id: null,
          versions: [singleDraft],
          can_edit: true,
          can_manage: true,
          can_approve: true,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-02T00:00:00Z',
        },
      ],
      isLoading: false,
      error: null,
    } as ReturnType<typeof useResearchProtocols>);
    const rendered = render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        dailyBrief
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );

    fireEvent.click(screen.getByText('Compare snapshot'));
    expect(
      screen.getByText(/Question version question-version-2/)
    ).toBeInTheDocument();
    expect(screen.getByText('eligibility')).toBeInTheDocument();
    expect(screen.getByText('reviewer_mode')).toBeInTheDocument();
    expect(screen.getByText(/Adults over 50/)).toBeInTheDocument();
    expect(screen.getByText('Execution plan')).toBeInTheDocument();

    rendered.rerender(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );
    expect(
      screen.queryByText(/Question version question-version-2/)
    ).not.toBeInTheDocument();
  });

  it('shows the question behind the brief draft in brief mode', () => {
    arrange(true, [], true, 'Daily Research Brief protocol');
    const manualVersion = {
      ...question.current_version,
      id: 'manual-question-version',
      question_id: 'question-manual',
      version: 1,
      parent_version_id: null,
      question: 'Which sources cover recovery?',
    };
    vi.mocked(useResearchQuestions).mockReturnValue({
      data: [
        {
          ...question,
          id: 'question-manual',
          current_version_id: manualVersion.id,
          current_version: manualVersion,
          versions: [manualVersion],
        },
        { ...question, versions: [question.current_version] },
      ],
      isLoading: false,
      error: null,
    } as ReturnType<typeof useResearchQuestions>);
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        dailyBrief
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );

    expect(screen.getByLabelText('Research question record')).toHaveValue(
      'question-1'
    );
    fireEvent.click(screen.getByText('Question version history'));
    expect(
      screen.getByText('Does the intervention improve recovery?', {
        selector: 'p',
      })
    ).toBeInTheDocument();
    expect(
      screen.queryByText('Which sources cover recovery?', { selector: 'p' })
    ).not.toBeInTheDocument();
  });

  it('shows the question behind the brief draft through an older question version', () => {
    arrange(true, [], true, 'Daily Research Brief protocol');
    // The brief draft is bound to question-version-1, which question-1 has
    // since moved past; only its version history still holds it.
    const protocolResult = vi.mocked(useResearchProtocols)('collection-1');
    const [briefProtocol] = protocolResult.data ?? [];
    vi.mocked(useResearchProtocols).mockReturnValue({
      ...protocolResult,
      data: [
        {
          ...briefProtocol,
          versions: (briefProtocol.versions ?? []).map((version) =>
            version.id === draftVersion.id
              ? { ...version, question_version_id: 'question-version-1' }
              : version
          ),
        },
      ],
    } as ReturnType<typeof useResearchProtocols>);
    const olderVersion = {
      ...question.current_version,
      id: 'question-version-1',
      version: 1,
      parent_version_id: null,
      question: 'Does the intervention help recovery?',
    };
    const manualVersion = {
      ...question.current_version,
      id: 'manual-question-version',
      question_id: 'question-manual',
      version: 1,
      parent_version_id: null,
      question: 'Which sources cover recovery?',
    };
    vi.mocked(useResearchQuestions).mockReturnValue({
      data: [
        {
          ...question,
          id: 'question-manual',
          current_version_id: manualVersion.id,
          current_version: manualVersion,
          versions: [manualVersion],
        },
        { ...question, versions: [olderVersion, question.current_version] },
      ],
      isLoading: false,
      error: null,
    } as ReturnType<typeof useResearchQuestions>);
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        dailyBrief
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );

    expect(screen.getByLabelText('Research question record')).toHaveValue(
      'question-1'
    );
  });

  it('shows an empty state without approve controls when a brief has no protocol yet', () => {
    // The only protocol is bound to a different blueprint than the brief.
    arrange(true);
    const onApprovedVersionChange = vi.fn();
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-2"
        dailyBrief
        readOnly={false}
        onApprovedVersionChange={onApprovedVersionChange}
      />
    );

    expect(
      screen.getByText(/No protocol exists for this brief yet/)
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Approve exact version' })
    ).not.toBeInTheDocument();
    expect(screen.queryByText('Protocol history')).not.toBeInTheDocument();
    expect(screen.queryByText(/Recovery protocol/)).not.toBeInTheDocument();
    expect(onApprovedVersionChange).toHaveBeenLastCalledWith(undefined);
  });

  it('keeps a legacy approval bound to the brief blueprint under another protocol name', () => {
    arrange(false);
    const onApprovedVersionChange = vi.fn();
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        dailyBrief
        readOnly={false}
        onApprovedVersionChange={onApprovedVersionChange}
      />
    );

    expect(
      screen.queryByText(/No protocol exists for this brief yet/)
    ).not.toBeInTheDocument();
    expect(screen.getByText('Approved version 1')).toBeInTheDocument();
    expect(
      screen.getByText(/created from the Daily Research Brief setup/)
    ).toBeInTheDocument();
    expect(onApprovedVersionChange).toHaveBeenLastCalledWith(
      'protocol-version-1'
    );
  });

  it('keeps a legacy draft bound to the brief blueprint under another protocol name', () => {
    arrange(false);
    // The legacy protocol has a draft bound to the brief, never approved.
    const legacyDraft = {
      ...draftVersion,
      parent_version_id: null,
      version: 1,
      can_approve: false,
    };
    vi.mocked(useResearchProtocols).mockReturnValue({
      data: [
        {
          id: 'protocol-1',
          project_id: 'collection-1',
          name: 'Research protocol',
          current_draft_version_id: legacyDraft.id,
          current_approved_version_id: null,
          versions: [legacyDraft],
          can_edit: true,
          can_manage: true,
          can_approve: false,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-02T00:00:00Z',
        },
      ],
      isLoading: false,
      error: null,
    } as ReturnType<typeof useResearchProtocols>);
    const onApprovedVersionChange = vi.fn();
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        dailyBrief
        readOnly={false}
        onApprovedVersionChange={onApprovedVersionChange}
      />
    );

    expect(
      screen.queryByText(/No protocol exists for this brief yet/)
    ).not.toBeInTheDocument();
    expect(screen.getByText('Protocol history')).toBeInTheDocument();
    expect(
      screen.getByText(/created from the Daily Research Brief setup/)
    ).toBeInTheDocument();
    expect(onApprovedVersionChange).toHaveBeenLastCalledWith(undefined);
  });

  it('prefers the Daily Research Brief protocol over a legacy protocol bound to the same blueprint', () => {
    const briefDraft = {
      ...initialVersion,
      id: 'brief-version-1',
      protocol_id: 'protocol-brief',
      content_hash: 'c'.repeat(64),
      status: 'draft',
      approved_by_user_id: null,
      approved_at: null,
      can_approve: false,
    };
    arrange(false, [
      {
        id: 'protocol-brief',
        project_id: 'collection-1',
        name: 'Daily Research Brief protocol',
        current_draft_version_id: briefDraft.id,
        current_approved_version_id: null,
        versions: [briefDraft],
        can_edit: true,
        can_manage: true,
        can_approve: false,
        created_at: '2026-01-03T00:00:00Z',
        updated_at: '2026-01-03T00:00:00Z',
      },
    ]);
    const onApprovedVersionChange = vi.fn();
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        dailyBrief
        readOnly={false}
        onApprovedVersionChange={onApprovedVersionChange}
      />
    );

    expect(screen.getByLabelText('Protocol record')).toHaveValue(
      'protocol-brief'
    );
    expect(onApprovedVersionChange).toHaveBeenLastCalledWith(undefined);
  });

  it('requires an explicit protocol selection when multiple records exist', () => {
    arrange(false, [
      {
        id: 'protocol-2',
        project_id: 'collection-1',
        name: 'Secondary protocol',
        current_draft_version_id: null,
        current_approved_version_id: null,
        versions: [],
        can_edit: true,
        can_approve: false,
        created_at: '2026-01-03T00:00:00Z',
        updated_at: '2026-01-03T00:00:00Z',
      },
    ]);
    render(
      <ProtocolPanel
        projectId="collection-1"
        blueprintId="blueprint-1"
        readOnly={false}
        onApprovedVersionChange={vi.fn()}
      />
    );

    fireEvent.change(screen.getByLabelText('Protocol record'), {
      target: { value: 'protocol-2' },
    });
    expect(screen.getByText(/No approved protocol exists/)).toBeInTheDocument();
  });
});
