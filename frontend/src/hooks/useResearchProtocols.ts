'use client';

import { useCallback, useRef } from 'react';
import {
  hashKey,
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from '@tanstack/react-query';

import {
  researchProtocolService,
  type ProtocolApprovalRequest,
  type ProtocolApprovalResponse,
  type ProtocolDeviationCreate,
  type ProtocolRegistrationCreate,
  type ProtocolRegistrationResponse,
  type ProtocolDeviationResponse,
  type ResearchProtocolCreate,
  type ResearchProtocolResponse,
  type ResearchProtocolVersionCreate,
  type ResearchQuestionCreate,
  type ResearchQuestionResponse,
  type ResearchQuestionVersionCreate,
} from '@/services/researchProtocolService';
import { getProject } from '@/services/researchEngineService';
import {
  DAILY_BRIEF_AMENDMENT_REASON,
  DAILY_BRIEF_PROTOCOL_NAME,
  dailyBriefProtocolSnapshot,
  findDailyBriefProtocol,
} from '@/utils/dailyBriefProtocol';

export const researchProtocolKeys = {
  root: (projectId: string) => ['project', projectId, 'protocols'] as const,
  questions: (projectId: string) =>
    [...researchProtocolKeys.root(projectId), 'questions'] as const,
  protocols: (projectId: string) =>
    [...researchProtocolKeys.root(projectId), 'list'] as const,
  registrations: (projectId: string, protocolId: string) =>
    [
      ...researchProtocolKeys.root(projectId),
      protocolId,
      'registrations',
    ] as const,
  deviations: (projectId: string, protocolId: string) =>
    [
      ...researchProtocolKeys.root(projectId),
      protocolId,
      'deviations',
    ] as const,
};

export function useResearchQuestions(
  projectId: string
): UseQueryResult<ResearchQuestionResponse[], Error> {
  return useQuery({
    queryKey: researchProtocolKeys.questions(projectId),
    queryFn: () => researchProtocolService.listQuestions(projectId),
    enabled: Boolean(projectId),
  });
}

export function useResearchProtocols(
  projectId: string
): UseQueryResult<ResearchProtocolResponse[], Error> {
  return useQuery({
    queryKey: researchProtocolKeys.protocols(projectId),
    queryFn: () => researchProtocolService.listProtocols(projectId),
    enabled: Boolean(projectId),
  });
}

export interface ResearchProtocolActions {
  createQuestion: UseMutationResult<
    ResearchQuestionResponse,
    Error,
    ResearchQuestionCreate
  >;
  createQuestionVersion: UseMutationResult<
    ResearchQuestionResponse,
    Error,
    { questionId: string; body: ResearchQuestionVersionCreate }
  >;
  createProtocol: UseMutationResult<
    ResearchProtocolResponse,
    Error,
    ResearchProtocolCreate
  >;
  createVersion: UseMutationResult<
    ResearchProtocolResponse,
    Error,
    { protocolId: string; body: ResearchProtocolVersionCreate }
  >;
  approve: UseMutationResult<
    ProtocolApprovalResponse,
    Error,
    { protocolId: string; versionId: string; body: ProtocolApprovalRequest }
  >;
  register: UseMutationResult<
    ProtocolRegistrationResponse,
    Error,
    { protocolId: string; body: ProtocolRegistrationCreate }
  >;
  recordDeviation: UseMutationResult<
    ProtocolDeviationResponse,
    Error,
    { protocolId: string; body: ProtocolDeviationCreate }
  >;
}

function useProtocolMutation<TVariables, TResult>(
  projectId: string,
  mutationFn: (variables: TVariables) => Promise<TResult>
): UseMutationResult<TResult, Error, TVariables> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn,
    onSuccess: async () => {
      await queryClient.invalidateQueries({
        queryKey: researchProtocolKeys.root(projectId),
      });
    },
  });
}

export function useProtocolActions(projectId: string): ResearchProtocolActions {
  return {
    createQuestion: useProtocolMutation<
      ResearchQuestionCreate,
      ResearchQuestionResponse
    >(projectId, (body) =>
      researchProtocolService.createQuestion(projectId, body)
    ),
    createQuestionVersion: useProtocolMutation<
      { questionId: string; body: ResearchQuestionVersionCreate },
      ResearchQuestionResponse
    >(projectId, ({ questionId, body }) =>
      researchProtocolService.createQuestionVersion(questionId, body)
    ),
    createProtocol: useProtocolMutation<
      ResearchProtocolCreate,
      ResearchProtocolResponse
    >(projectId, (body) =>
      researchProtocolService.createProtocol(projectId, body)
    ),
    createVersion: useProtocolMutation<
      { protocolId: string; body: ResearchProtocolVersionCreate },
      ResearchProtocolResponse
    >(projectId, ({ protocolId, body }) =>
      researchProtocolService.createProtocolVersion(protocolId, body)
    ),
    approve: useProtocolMutation<
      { protocolId: string; versionId: string; body: ProtocolApprovalRequest },
      ProtocolApprovalResponse
    >(projectId, ({ protocolId, versionId, body }) =>
      researchProtocolService.approveProtocolVersion(
        protocolId,
        versionId,
        body
      )
    ),
    register: useProtocolMutation<
      { protocolId: string; body: ProtocolRegistrationCreate },
      ProtocolRegistrationResponse
    >(projectId, ({ protocolId, body }) =>
      researchProtocolService.recordRegistration(protocolId, body)
    ),
    recordDeviation: useProtocolMutation<
      { protocolId: string; body: ProtocolDeviationCreate },
      ProtocolDeviationResponse
    >(projectId, ({ protocolId, body }) =>
      researchProtocolService.recordDeviation(protocolId, body)
    ),
  };
}

export function useProtocolRegistrations(
  projectId: string,
  protocolId?: string
): UseQueryResult<ProtocolRegistrationResponse[], Error> {
  return useQuery({
    queryKey: researchProtocolKeys.registrations(projectId, protocolId ?? ''),
    queryFn: () => researchProtocolService.listRegistrations(protocolId!),
    enabled: Boolean(protocolId),
  });
}

export function useProtocolDeviations(
  projectId: string,
  protocolId?: string
): UseQueryResult<ProtocolDeviationResponse[], Error> {
  return useQuery({
    queryKey: researchProtocolKeys.deviations(projectId, protocolId ?? ''),
    queryFn: () => researchProtocolService.listDeviations(protocolId!),
    enabled: Boolean(protocolId),
  });
}

/**
 * `stale`: a newer save (for example in another tab) owns the brief, so the
 * protocol draft was left as it is.
 */
export type DailyBriefProtocolSyncResult = 'synced' | 'stale';

/**
 * Sync the Daily Research Brief protocol with a newly saved brief blueprint.
 * The brief protocol is found with `findDailyBriefProtocol` against
 * `previousBlueprintId` (the brief blueprint the protocol is known to be bound
 * to), then against the new blueprint, which an earlier attempt of this same
 * save may already have amended. If a concurrent save moved the draft, its
 * history can still identify the protocol. A first save creates a new
 * question and protocol. With an existing brief protocol, the sync
 * creates a question version only when the trimmed question text changed,
 * then an amendment on the current draft; it never creates a first draft
 * there, and it throws when the draft or its question is missing. It returns
 * `'stale'` when a newer save owns the brief. Approval still belongs to an
 * independent assigned supervisor in ProtocolPanel.
 */
export function useDailyBriefProtocolSync(
  projectId: string
): (
  blueprintId: string,
  parameters: Record<string, unknown>,
  previousBlueprintId?: string
) => Promise<DailyBriefProtocolSyncResult> {
  const queryClient = useQueryClient();
  // A question created before a failed protocol call is reused on retry, so
  // pressing Save again does not create a duplicate question record. The
  // reuse holds only while the same hook instance stays mounted.
  const unboundQuestion = useRef<{ text: string; versionId: string }>();
  // An amendment can commit even if its response is lost. The selected draft
  // then moves to the new blueprint, leaving other legacy matches behind.
  const pendingAmendment = useRef<{
    projectId: string;
    previousBlueprintId?: string;
    blueprintId: string;
    protocolId: string;
    parentId: string;
    questionVersionId: string;
  }>();

  return useCallback(
    async (blueprintId, parameters, previousBlueprintId) => {
      const questionText =
        typeof parameters.research_question === 'string'
          ? parameters.research_question.trim()
          : '';
      // A brief needs a research question; never create a blank question.
      if (!questionText) {
        throw new Error('A brief needs a research question.');
      }
      const snapshot = dailyBriefProtocolSnapshot(parameters);
      // A newer save (for example in another tab) owns the brief once the
      // project points at another blueprint. Each write below is preceded by
      // this check as a separate request, so a question or question version
      // created before a later check found the save stale stays in place.
      const isStale = async (): Promise<boolean> => {
        const project = (await getProject(projectId)) as {
          blueprint_id?: string | null;
        };
        return project.blueprint_id !== blueprintId;
      };
      try {
        const protocols =
          await researchProtocolService.listProtocols(projectId);
        const attempt = pendingAmendment.current;
        const pending =
          attempt?.projectId === projectId &&
          attempt.previousBlueprintId === previousBlueprintId
            ? attempt
            : undefined;
        let brief = pending
          ? protocols.find((protocol) => protocol.id === pending.protocolId)
          : (findDailyBriefProtocol(protocols, previousBlueprintId) ??
            findDailyBriefProtocol(protocols, blueprintId));
        if (pending && !brief) {
          throw new Error('The selected brief protocol was not found.');
        }
        // Only a save can use history to recover identity. Older versions
        // never provide approval or controls for the current blueprint.
        if (!brief && previousBlueprintId) {
          const matches = protocols.filter((protocol) =>
            protocol.versions?.some(
              (version) => version.blueprint_id === previousBlueprintId
            )
          );
          if (matches.length > 1) {
            throw new Error('Multiple protocols match the previous brief.');
          }
          brief = matches[0];
        }

        if (!brief) {
          let questionVersionId =
            unboundQuestion.current?.text === questionText
              ? unboundQuestion.current.versionId
              : undefined;
          if (!questionVersionId) {
            if (await isStale()) return 'stale';
            const created = await researchProtocolService.createQuestion(
              projectId,
              { question: questionText, framework: {} }
            );
            questionVersionId = created.current_version_id;
            unboundQuestion.current = {
              text: questionText,
              versionId: questionVersionId,
            };
          }
          if (await isStale()) return 'stale';
          await researchProtocolService.createProtocol(projectId, {
            name: DAILY_BRIEF_PROTOCOL_NAME,
            question_version_id: questionVersionId,
            blueprint_id: blueprintId,
            snapshot,
          });
          unboundQuestion.current = undefined;
          return 'synced';
        }

        const draftId = brief.current_draft_version_id;
        const draft = brief.versions?.find((version) => version.id === draftId);
        if (!draftId || !draft) {
          throw new Error('The brief protocol has no draft version.');
        }
        if (
          pending?.blueprintId === blueprintId &&
          draft.blueprint_id === blueprintId &&
          draft.parent_version_id === pending.parentId &&
          draft.question_version_id === pending.questionVersionId
        ) {
          if (await isStale()) return 'stale';
          // IDs alone can also describe a competing amendment. Compare JSON
          // with stable object key order, preserving the order of arrays.
          if (hashKey([draft.snapshot]) !== hashKey([snapshot])) {
            throw new Error(
              'The brief protocol settings changed. Review the draft before saving again.'
            );
          }
          pendingAmendment.current = undefined;
          return 'synced';
        }
        const questions =
          await researchProtocolService.listQuestions(projectId);
        const question = questions.find(
          (candidate) =>
            candidate.current_version_id === draft.question_version_id ||
            (candidate.versions ?? []).some(
              (version) => version.id === draft.question_version_id
            )
        );
        if (!question) {
          throw new Error('The brief protocol question was not found.');
        }
        // Prefer the latest version when its text matches. A collaborator
        // may also have edited the question since the selected draft.
        const draftQuestion = question.versions?.find(
          (version) => version.id === draft.question_version_id
        );
        let questionVersionId: string;
        if (question.current_version.question === questionText) {
          questionVersionId = question.current_version_id;
        } else if (draftQuestion?.question === questionText) {
          questionVersionId = draftQuestion.id;
        } else {
          if (await isStale()) return 'stale';
          const updated = await researchProtocolService.createQuestionVersion(
            question.id,
            {
              question: questionText,
              framework: {},
              parent_version_id: question.current_version_id,
            }
          );
          questionVersionId = updated.current_version_id;
        }
        // Check again right before the amendment, after the slower calls
        // above; amending for this older blueprint would displace the draft.
        if (await isStale()) return 'stale';
        pendingAmendment.current = {
          projectId,
          previousBlueprintId,
          blueprintId,
          protocolId: brief.id,
          parentId: draftId,
          questionVersionId,
        };
        await researchProtocolService.createProtocolVersion(brief.id, {
          question_version_id: questionVersionId,
          blueprint_id: blueprintId,
          snapshot,
          parent_version_id: draftId,
          amendment_reason: DAILY_BRIEF_AMENDMENT_REASON,
        });
        pendingAmendment.current = undefined;
        return 'synced';
      } finally {
        await queryClient.invalidateQueries({
          queryKey: researchProtocolKeys.root(projectId),
        });
      }
    },
    [projectId, queryClient]
  );
}
