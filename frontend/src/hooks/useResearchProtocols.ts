'use client';

import { useCallback, useRef } from 'react';
import {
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
 * Create the Daily Research Brief's question version and protocol draft (or
 * amendment) for a newly saved brief blueprint. Approval still belongs to an
 * independent assigned supervisor in ProtocolPanel. `previousBlueprintId` is
 * the brief blueprint saved before this save: a brief saved before the fixed
 * protocol name existed amends the protocol bound to it.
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
  // pressing Save again does not create a duplicate question record.
  const unboundQuestion = useRef<{ text: string; versionId: string }>();

  return useCallback(
    async (blueprintId, parameters, previousBlueprintId) => {
      const questionText =
        typeof parameters.research_question === 'string'
          ? parameters.research_question.trim()
          : '';
      const snapshot = dailyBriefProtocolSnapshot(parameters);
      // A newer save (for example in another tab) owns the brief once the
      // project points at another blueprint. Each write below checks this
      // first, so a save that loses the race writes nothing.
      const isStale = async (): Promise<boolean> => {
        const project = (await getProject(projectId)) as {
          blueprint_id?: string | null;
        };
        return project.blueprint_id !== blueprintId;
      };
      try {
        const protocols =
          await researchProtocolService.listProtocols(projectId);
        // A legacy protocol is bound to the brief saved before this one, or,
        // when an earlier attempt's amendment committed but its response was
        // lost, already to this blueprint.
        const brief =
          findDailyBriefProtocol(protocols, previousBlueprintId) ??
          findDailyBriefProtocol(protocols, blueprintId);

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
        // Only a sync for this blueprint binds a draft to it, and the draft
        // was built from the same saved setup, so it is already in place.
        if (draft.blueprint_id === blueprintId) return 'synced';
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
        // Reuse the question version behind the draft when its text matches,
        // else the current one (a retry after its question version was
        // created); write a new version only when neither matches.
        const draftQuestion = (question.versions ?? []).find(
          (version) => version.id === draft.question_version_id
        );
        let questionVersionId =
          draftQuestion?.question === questionText
            ? draftQuestion.id
            : question.current_version_id;
        if (
          draftQuestion?.question !== questionText &&
          question.current_version.question !== questionText
        ) {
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
        await researchProtocolService.createProtocolVersion(brief.id, {
          question_version_id: questionVersionId,
          blueprint_id: blueprintId,
          snapshot,
          parent_version_id: draftId,
          amendment_reason: DAILY_BRIEF_AMENDMENT_REASON,
        });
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
