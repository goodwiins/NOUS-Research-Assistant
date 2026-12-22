import { create } from 'zustand';
import type {
  ProjectResponse,
  RunResponse,
  StepResponse,
} from '@/services/researchEngineService';

export type ResearchProject = ProjectResponse;

export type ResearchRun = RunResponse;

type QualityMark = NonNullable<StepResponse['quality_marks']>[number];
type RunStepStatus = 'pending' | 'running' | 'complete' | 'error';

export interface RunStepEvent {
  event: string;
  /** Persisted ResearchStep identity when a future stream supplies it. */
  id?: string;
  run_id?: string;
  step_index?: number;
  step_id?: string;
  step_type?: string;
  step_name?: string;
  token_count?: number;
  quality_marks?: QualityMark[];
  mode?: StepResponse['mode'];
  output?: string | Record<string, unknown>;
  sources?: string[];
  prompt?: string;
  full_prompt?: string;
  inputs_hash?: string;
  outputs_hash?: string;
  error?: string;
  error_message?: string;
  pause_reason?: RunResponse['pause_reason'];
  review_kind?: RunResponse['review_kind'];
  output_hash?: string;
  final_status?: 'verified' | 'unverified' | 'no_evidence';
  timestamp?: string;
}

export interface RunStepState {
  id?: string;
  run_id: string;
  step_index: number;
  step_type: string;
  step_name: string;
  status: RunStepStatus;
  mode?: StepResponse['mode'];
  temperature?: number;
  token_count: number;
  quality_marks: QualityMark[];
  output?: string | Record<string, unknown>;
  sources?: string[];
  prompt?: string;
  inputs_hash?: string;
  outputs_hash?: string;
  error_message?: string;
  started_at?: string | null;
  completed_at?: string | null;
}

// Research-engine projects and runs are TanStack Query-owned server state
// (`@/hooks/useResearchEngine`). This store keeps only the client selection.
interface ResearchEngineState {
  activeProject: ResearchProject | null;
  activeRunId: string | null;
  setActiveProject: (project: ResearchProject | null) => void;
  setActiveRunId: (runId: string | null) => void;
}

export const useResearchEngineStore = create<ResearchEngineState>((set) => ({
  activeProject: null,
  activeRunId: null,
  setActiveProject: (project) => set({ activeProject: project }),
  setActiveRunId: (runId) => set({ activeRunId: runId }),
}));
