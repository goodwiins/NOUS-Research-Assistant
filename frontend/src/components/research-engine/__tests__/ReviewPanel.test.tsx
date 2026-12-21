import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { PendingReviewResponse } from '@/services/researchEngineService';
import { resumeRun, submitReview } from '@/services/researchEngineService';
import { APIErrorClass } from '@/types/api';
import { ReviewPanel } from '../ReviewPanel';

vi.mock('@/services/researchEngineService', async (importOriginal) => {
  const original =
    await importOriginal<typeof import('@/services/researchEngineService')>();
  return {
    ...original,
    submitReview: vi.fn(),
    resumeRun: vi.fn(),
  };
});

const RUN_ID = '11111111-1111-4111-8111-111111111111';

function screeningReview(): PendingReviewResponse {
  return {
    pending: true,
    descriptor: {
      run_id: RUN_ID,
      step_index: 1,
      stage_type: 'screen',
      review_kind: 'screening',
      contract_version: 1,
      output_hash: 'a'.repeat(64),
      status: 'pending',
    },
    stage_output: {
      screening: [
        {
          source_id: 'source-a',
          part_id: 'p0001',
          included: true,
          reason: 'Machine recommendation: population matches.',
        },
      ],
    },
    validation: {
      item_decisions: ['include', 'exclude', 'unresolved'],
      reason_required_for: ['exclude'],
    },
  };
}

describe('ReviewPanel', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(submitReview).mockResolvedValue({
      id: '99999999-9999-4999-8999-999999999999',
      run_id: RUN_ID,
      step_index: 1,
      stage_type: 'screen',
      review_kind: 'screening',
      output_hash: 'a'.repeat(64),
      decision: 'approve',
      decision_payload: {
        items: [
          {
            source_id: 'source-a',
            part_id: 'p0001',
            decision: 'exclude',
            reason: 'Wrong population',
          },
        ],
      },
      reviewer_id: '88888888-8888-4888-8888-888888888888',
      created_at: '2026-09-27T11:00:00Z',
      replay: false,
    });
  });

  it('shows original screening evidence and keeps local drafts explicitly ephemeral', () => {
    render(
      <ReviewPanel
        runId={RUN_ID}
        review={screeningReview()}
        sourceRecords={[
          {
            source_id: 'source-a',
            title: 'A Test Paper',
            authors: ['Ada Lovelace', 'Grace Hopper'],
            abstract: 'Original persisted abstract.',
            evidence_level: 'abstract',
            venue: 'Journal of Test Evidence',
            published_at: '2025-04-03',
            doi: '10.1000/test-paper',
            url: 'https://example.test/paper',
          },
        ]}
        onRefresh={vi.fn()}
      />
    );

    expect(screen.getByText('A Test Paper')).toBeInTheDocument();
    expect(
      screen.getByText('Original persisted abstract.')
    ).toBeInTheDocument();
    expect(screen.getByText(/evidence level: abstract/i)).toBeInTheDocument();
    expect(screen.getByText(/Ada Lovelace, Grace Hopper/)).toBeInTheDocument();
    expect(screen.getByText(/Journal of Test Evidence/)).toBeInTheDocument();
    expect(screen.getByText(/2025/)).toBeInTheDocument();
    expect(screen.getByText(/10\.1000\/test-paper/)).toBeInTheDocument();
    expect(
      screen.getByText(/choices on this page are drafts until you submit/i)
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/draft choices (were|are) saved/i)
    ).not.toBeInTheDocument();
  });

  it('blocks unresolved approval and requires a reason for exclusions', async () => {
    const onRefresh = vi.fn();
    render(
      <ReviewPanel
        runId={RUN_ID}
        review={screeningReview()}
        sourceRecords={[
          {
            source_id: 'source-a',
            title: 'A Test Paper',
            evidence_level: 'abstract',
          },
        ]}
        onRefresh={onRefresh}
      />
    );

    const group = screen.getByRole('group', { name: /a test paper/i });
    const approve = screen.getByRole('button', {
      name: /approve screening review/i,
    });
    expect(approve).toBeDisabled();

    fireEvent.click(within(group).getByRole('radio', { name: /exclude/i }));
    expect(approve).toBeDisabled();
    fireEvent.change(
      within(group).getByRole('textbox', { name: /reason for exclusion/i }),
      { target: { value: 'Wrong population' } }
    );
    expect(approve).toBeEnabled();

    fireEvent.click(approve);
    await waitFor(() =>
      expect(submitReview).toHaveBeenCalledWith(RUN_ID, 1, {
        review_kind: 'screening',
        output_hash: 'a'.repeat(64),
        decision: 'approve',
        decision_payload: {
          items: [
            {
              source_id: 'source-a',
              part_id: 'p0001',
              decision: 'exclude',
              reason: 'Wrong population',
            },
          ],
        },
      })
    );
    expect(onRefresh).toHaveBeenCalled();
  });

  it('renders original extraction data and quoted evidence', () => {
    const review: PendingReviewResponse = {
      pending: true,
      descriptor: {
        run_id: RUN_ID,
        step_index: 2,
        stage_type: 'extract',
        review_kind: 'extraction',
        contract_version: 1,
        output_hash: 'b'.repeat(64),
        status: 'pending',
      },
      stage_output: {
        extractions: [
          {
            source_id: 'source-a',
            part_id: 'p0001',
            data: { effect: 'positive' },
            evidence: [
              {
                pointer: '/effect',
                quote: 'The effect was positive.',
                page_reference: '4',
              },
            ],
          },
        ],
      },
    };

    render(
      <ReviewPanel
        runId={RUN_ID}
        review={review}
        sourceRecords={[
          {
            source_id: 'source-a',
            title: 'A Test Paper',
            evidence_level: 'full_text',
          },
        ]}
        onRefresh={vi.fn()}
      />
    );

    expect(screen.getByText(/"effect": "positive"/i)).toBeInTheDocument();
    expect(screen.getByText('The effect was positive.')).toBeInTheDocument();
    expect(screen.getByText(/page 4/i)).toBeInTheDocument();
    expect(screen.getByText(/evidence level: full text/i)).toBeInTheDocument();

    const group = screen.getByRole('group', {
      name: /extraction from a test paper, part p0001/i,
    });
    const approve = screen.getByRole('button', {
      name: /approve extraction review/i,
    });
    fireEvent.click(within(group).getByRole('radio', { name: /reject/i }));
    expect(approve).toBeDisabled();
    fireEvent.change(
      within(group).getByRole('textbox', { name: /reason for rejection/i }),
      { target: { value: 'Evidence does not support the extracted value' } }
    );
    expect(approve).toBeEnabled();
  });

  it('refreshes authoritative review state after a stale hash conflict', async () => {
    const onRefresh = vi.fn().mockResolvedValue(undefined);
    vi.mocked(submitReview).mockRejectedValue(
      new APIErrorClass({
        message: 'stale output',
        status_code: 409,
        type: 'http_error',
      })
    );
    render(
      <ReviewPanel
        runId={RUN_ID}
        review={screeningReview()}
        sourceRecords={[
          {
            source_id: 'source-a',
            title: 'A Test Paper',
            evidence_level: 'abstract',
          },
        ]}
        onRefresh={onRefresh}
      />
    );

    const group = screen.getByRole('group', { name: /a test paper/i });
    fireEvent.click(within(group).getByRole('radio', { name: /include/i }));
    fireEvent.click(
      screen.getByRole('button', { name: /approve screening review/i })
    );

    expect(
      await screen.findByRole('alert', { name: /review changed/i })
    ).toHaveTextContent(/refreshed/i);
    expect(onRefresh).toHaveBeenCalled();
  });

  it('records a decline without resuming the paused run', async () => {
    vi.mocked(submitReview).mockResolvedValue({
      id: '99999999-9999-4999-8999-999999999999',
      run_id: RUN_ID,
      step_index: 1,
      stage_type: 'screen',
      review_kind: 'screening',
      output_hash: 'a'.repeat(64),
      decision: 'decline',
      decision_payload: {
        items: [
          {
            source_id: 'source-a',
            part_id: 'p0001',
            decision: 'unresolved',
          },
        ],
      },
      reviewer_id: '88888888-8888-4888-8888-888888888888',
      created_at: '2026-09-27T11:00:00Z',
      replay: false,
    });
    render(
      <ReviewPanel
        runId={RUN_ID}
        review={screeningReview()}
        sourceRecords={[
          {
            source_id: 'source-a',
            title: 'A Test Paper',
            evidence_level: 'abstract',
          },
        ]}
        onRefresh={vi.fn()}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /decline review/i }));
    await waitFor(() =>
      expect(submitReview).toHaveBeenCalledWith(
        RUN_ID,
        1,
        expect.objectContaining({ decision: 'decline' })
      )
    );
    expect(resumeRun).not.toHaveBeenCalled();
  });

  it.each(['unverified', 'failed'])(
    'does not offer final approval for a %s artifact',
    (finalStatus) => {
      const review: PendingReviewResponse = {
        pending: true,
        descriptor: {
          run_id: RUN_ID,
          step_index: 5,
          stage_type: 'export',
          review_kind: 'final',
          contract_version: 1,
          output_hash: 'c'.repeat(64),
          status: 'pending',
        },
        stage_output: {
          exported: { final_status: finalStatus },
          markdown: '# Draft',
        },
      };

      render(
        <ReviewPanel
          runId={RUN_ID}
          review={review}
          sourceRecords={[]}
          onRefresh={vi.fn()}
        />
      );

      expect(screen.getByRole('alert')).toHaveTextContent(
        /cannot receive final approval/i
      );
      expect(
        screen.queryByRole('button', { name: /approve final review/i })
      ).not.toBeInTheDocument();
    }
  );

  it('shows claim coverage beside the persisted brief at the final decision', () => {
    const review: PendingReviewResponse = {
      pending: true,
      descriptor: {
        run_id: RUN_ID,
        step_index: 5,
        stage_type: 'export',
        review_kind: 'final',
        contract_version: 1,
        output_hash: 'c'.repeat(64),
        status: 'pending',
      },
      stage_output: {
        exported: {
          final_status: 'verified',
          verification: {
            claims: [
              {
                claim_id: 'c0001',
                status: 'supported',
                evidence_ids: ['e0001'],
              },
            ],
          },
        },
        markdown: '# Verified brief',
      },
    };

    render(
      <ReviewPanel
        runId={RUN_ID}
        review={review}
        sourceRecords={[]}
        onRefresh={vi.fn()}
      />
    );

    expect(screen.getByText('# Verified brief')).toBeVisible();
    // The formatted checks are visible by default.
    expect(
      screen.getByRole('heading', { name: 'Claim coverage and checks' })
    ).toBeVisible();
    expect(screen.getByText('1 of 1 claims supported')).toBeVisible();
    const passing = within(
      screen.getByRole('list', { name: /passing checks/i })
    );
    expect(passing.getByText('Claim c0001')).toBeVisible();
    expect(passing.getByText('Supported')).toBeVisible();
    expect(passing.getByText('e0001')).toBeVisible();
    // The raw JSON stays in a collapsed disclosure for auditing.
    const summary = screen.getByText('Show raw JSON');
    const coverage = summary.closest('details');
    expect(coverage).not.toBeNull();
    const checks = within(coverage as HTMLElement);
    const claimChecks = checks.getByText(/"claim_id": "c0001"/);
    expect(summary).toBeVisible();
    expect(claimChecks).not.toBeVisible();
    fireEvent.click(summary);
    expect(coverage).toHaveAttribute('open');
    expect(claimChecks).toBeVisible();
    expect(checks.getByText(/"status": "supported"/)).toBeVisible();
    expect(checks.getByText(/"e0001"/)).toBeVisible();
    expect(
      screen.getByRole('button', { name: /approve final review/i })
    ).toBeEnabled();
  });

  it('formats extraction fields and quotations, with raw JSON on request', () => {
    const review: PendingReviewResponse = {
      pending: true,
      descriptor: {
        run_id: RUN_ID,
        step_index: 2,
        stage_type: 'extract',
        review_kind: 'extraction',
        contract_version: 1,
        output_hash: 'b'.repeat(64),
        status: 'pending',
      },
      stage_output: {
        extractions: [
          {
            source_id: 'source-a',
            part_id: 'p0001',
            data: {
              effect: 'positive',
              sample_size: null,
              authors: ['Ada Lovelace', 'Grace Hopper'],
              year: 2025,
            },
            evidence: [
              {
                pointer: '/effect',
                quote: 'The effect was positive.',
                page_reference: '4',
                evidence_id: 'e0001',
              },
            ],
          },
        ],
      },
    };

    render(
      <ReviewPanel
        runId={RUN_ID}
        review={review}
        sourceRecords={[
          {
            source_id: 'source-a',
            title: 'A Test Paper',
            evidence_level: 'full_text',
          },
        ]}
        onRefresh={vi.fn()}
      />
    );

    const group = within(
      screen.getByRole('group', {
        name: /extraction from a test paper, part p0001/i,
      })
    );
    const fields = [
      ['effect', 'positive'],
      ['sample size', 'Not reported'],
      ['authors', 'Ada Lovelace, Grace Hopper'],
      ['year', '2025'],
    ];
    for (const [term, value] of fields) {
      const termElement = group.getByText(term, { selector: 'dt' });
      expect(termElement).toBeVisible();
      expect(termElement.nextElementSibling).toHaveTextContent(value);
      expect(termElement.nextElementSibling).toBeVisible();
    }
    expect(group.getByText('The effect was positive.')).toBeVisible();
    expect(group.getByText('Field: effect')).toBeVisible();

    const summary = group.getByText('Show raw JSON');
    const disclosure = summary.closest('details');
    expect(disclosure).not.toBeNull();
    expect(disclosure).not.toHaveAttribute('open');
    const rawJson = group.getByText(/"evidence_id": "e0001"/);
    expect(disclosure).toContainElement(rawJson);
    expect(rawJson).not.toBeVisible();
    fireEvent.click(summary);
    expect(disclosure).toHaveAttribute('open');
    expect(rawJson).toBeVisible();
    expect(rawJson).toHaveTextContent(/"sample_size": null/);
  });

  it('lists failed and uncertain claim checks ahead of passing ones', () => {
    const review: PendingReviewResponse = {
      pending: true,
      descriptor: {
        run_id: RUN_ID,
        step_index: 5,
        stage_type: 'export',
        review_kind: 'final',
        contract_version: 1,
        output_hash: 'c'.repeat(64),
        status: 'pending',
      },
      stage_output: {
        exported: {
          final_status: 'unverified',
          verification: {
            claims: [
              {
                claim_id: 'c0001',
                status: 'supported',
                reason: 'Quoted directly.',
                evidence_ids: ['e0001'],
              },
              {
                claim_id: 'c0002',
                status: 'unverified',
                reason: 'The passage does not mention ordering.',
                evidence_ids: ['e0002'],
              },
              {
                claim_id: 'c0003',
                status: 'contradicted',
                reason: 'The source reports residual errors.',
                evidence_ids: [],
              },
            ],
          },
          claims: [
            {
              claim_id: 'c0001',
              claim_text: 'Retrieval quality sets the ceiling.',
            },
            { claim_id: 'c0002', claim_text: 'Reranking improves ordering.' },
            {
              claim_id: 'c0003',
              claim_text: 'Verification removes all errors.',
            },
          ],
          evidence: [
            { evidence_id: 'e0001', source_id: 'source-a' },
            { evidence_id: 'e0002', source_id: 'source-b' },
          ],
        },
        markdown: '# Draft brief',
      },
    };

    render(
      <ReviewPanel
        runId={RUN_ID}
        review={review}
        sourceRecords={[
          {
            source_id: 'source-a',
            title: 'Safe Paper',
            url: 'https://example.test/safe',
          },
          {
            source_id: 'source-b',
            title: 'Unsafe Paper',
            url: 'javascript:alert(1)',
          },
        ]}
        onRefresh={vi.fn()}
      />
    );

    expect(screen.getByText('1 of 3 claims supported')).toBeVisible();

    const failedList = screen.getByRole('list', {
      name: 'Failed or uncertain checks (2)',
    });
    const passingList = screen.getByRole('list', {
      name: 'Passing checks (1)',
    });
    expect(
      failedList.compareDocumentPosition(passingList) &
        Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();

    const failed = within(failedList);
    expect(failed.getByText('Verification removes all errors.')).toBeVisible();
    expect(
      failed.getByText('Reason: The source reports residual errors.')
    ).toBeVisible();
    expect(failed.getByText('Contradicted')).toBeVisible();
    expect(failed.getByText('Reranking improves ordering.')).toBeVisible();
    expect(
      failed.getByText('Reason: The passage does not mention ordering.')
    ).toBeVisible();
    expect(failed.getByText('Unverified')).toBeVisible();
    expect(failed.getByText('No evidence linked.')).toBeVisible();
    expect(
      failed.queryByText('Retrieval quality sets the ceiling.')
    ).not.toBeInTheDocument();
    expect(failed.queryByText('Supported')).not.toBeInTheDocument();

    const passing = within(passingList);
    expect(
      passing.getByText('Retrieval quality sets the ceiling.')
    ).toBeVisible();
    expect(passing.getByText('Supported')).toBeVisible();

    expect(
      passing.getByRole('link', { name: 'e0001: Safe Paper' })
    ).toHaveAttribute('href', 'https://example.test/safe');
    expect(failed.getByText('e0002: Unsafe Paper')).toBeVisible();
    expect(
      failed.queryByRole('link', { name: /unsafe paper/i })
    ).not.toBeInTheDocument();
    expect(document.querySelector('a[href^="javascript:"]')).toBeNull();

    const summary = screen.getByText('Show raw JSON');
    const disclosure = summary.closest('details');
    expect(disclosure).not.toHaveAttribute('open');
    const rawJson = screen.getByText(/"claim_id": "c0003"/);
    expect(disclosure).toContainElement(rawJson);
    expect(rawJson).not.toBeVisible();
    fireEvent.click(summary);
    expect(rawJson).toBeVisible();
  });
});
