'use client';

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactElement,
} from 'react';
import { useRouter } from 'next/navigation';
import {
  AlertCircle,
  ArrowLeft,
  Loader2,
  Play,
  Plus,
  Save,
} from 'lucide-react';
import {
  getProject,
  getBlueprint,
  createBlueprint,
  startRun,
} from '@/services/researchEngineService';
import type {
  BlueprintResponse,
  BlueprintStepDef,
  BlueprintTemplateDetail,
  DailyBriefScopeConfirmation,
  ProjectResponse,
} from '@/services/researchEngineService';
import { useDailyBriefProtocolSync } from '@/hooks/useResearchProtocols';
import { APIErrorClass } from '@/types/api';
import { getApiErrorMessage } from '@/utils/apiErrorMessage';
import { DAILY_BRIEF_TEMPLATE_SOURCE } from '@/utils/dailyBriefProtocol';
import { StepCard } from './StepCard';
import { SourceSelector } from './SourceSelector';
import { TemplateSelector } from './TemplateSelector';
import { DailyResearchBriefSetup } from './DailyResearchBriefSetup';

type EditorProject = ProjectResponse & { blueprint_id?: string | null };

const STALE_BRIEF_MESSAGE =
  'This brief was saved again since this attempt. Retry to load the latest brief.';
const PROTOCOL_SYNC_FAILED_MESSAGE =
  'The brief was saved, but its protocol draft could not be created.';

// The step that failed: the alert shows its message and Retry repeats it.
type EditorFailure =
  | { step: 'load'; message: string }
  | { step: 'save'; message: string }
  | {
      step: 'protocol_sync';
      message: string;
      blueprintId: string;
      parameters: Record<string, unknown>;
      previousBlueprintId?: string;
    }
  | { step: 'stale'; message: string }
  | { step: 'start'; message: string };

// The API's own reason when it gave one; never a raw client exception.
function failureMessage(err: unknown, fallback: string): string {
  return err instanceof APIErrorClass
    ? getApiErrorMessage(err, fallback)
    : fallback;
}

// Reasons useDailyBriefProtocolSync throws on purpose as plain errors. They are
// written for the user, unlike the raw text of a client exception.
const PROTOCOL_SYNC_REASONS = new Set([
  'The brief protocol has no draft version.',
  'The brief protocol question was not found.',
  'The brief protocol settings changed. Review the draft before saving again.',
]);

function protocolSyncFailureMessage(err: unknown): string {
  return err instanceof Error && PROTOCOL_SYNC_REASONS.has(err.message)
    ? err.message
    : failureMessage(err, PROTOCOL_SYNC_FAILED_MESSAGE);
}

let _stepKeyCounter = 0;
function nextStepKey(): string {
  return `step_${Date.now()}_${_stepKeyCounter++}`;
}

type StepWithKey = BlueprintStepDef & { _key: string };

function withKey(step: BlueprintStepDef): StepWithKey {
  return { ...step, _key: nextStepKey() };
}

const DEFAULT_STEP: BlueprintStepDef = {
  type: 'search',
  name: '',
  description: '',
  parameters: {},
  mode: 'deterministic',
  temperature: 0,
};

export interface BlueprintEditorProps {
  projectId: string;
  readOnly?: boolean;
  approvedProtocolVersionId?: string;
  onBlueprintSaved?: (
    blueprintId: string,
    templateSource: string | null
  ) => void;
}

async function loadProjectBlueprint(projectId: string): Promise<{
  project: EditorProject;
  blueprint?: BlueprintResponse;
}> {
  const project = (await getProject(projectId)) as EditorProject | undefined;
  if (!project) throw new Error('Project not found');
  if (project.blueprint_id) {
    try {
      const blueprint = await getBlueprint(project.blueprint_id);
      return { project, blueprint };
    } catch {
      // A missing blueprint opens the template selector.
    }
  }
  return { project };
}

export function BlueprintEditor({
  projectId,
  readOnly = false,
  approvedProtocolVersionId,
  onBlueprintSaved,
}: BlueprintEditorProps): ReactElement {
  const router = useRouter();
  const syncDailyBriefProtocol = useDailyBriefProtocolSync(projectId);

  const [project, setProject] = useState<EditorProject | null>(null);
  const [blueprint, setBlueprint] = useState<BlueprintResponse | null>(null);
  const [showTemplateSelector, setShowTemplateSelector] = useState(false);

  // Editor state
  const [blueprintName, setBlueprintName] = useState('');
  const [steps, setSteps] = useState<StepWithKey[]>([]);
  const [globalParams, setGlobalParams] = useState<Record<string, unknown>>({});
  const [globalParamsText, setGlobalParamsText] = useState('{}');
  const [globalParamsError, setGlobalParamsError] = useState<string | null>(
    null
  );
  const [templateSource, setTemplateSource] = useState<string | null>(null);
  const [scopeConfirmation, setScopeConfirmation] =
    useState<DailyBriefScopeConfirmation | null>(null);
  const [topologyDirty, setTopologyDirty] = useState(false);
  const topologyRevisionRef = useRef(0);

  // UI state
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [starting, setStarting] = useState(false);
  const [failure, setFailure] = useState<EditorFailure | null>(null);
  // A stale retry may load a newer blueprint before its protocol has synced.
  // Keep the last binding within this project until an amendment succeeds.
  const briefBinding = useRef<{ projectId: string; blueprintId: string }>();

  const fetchData = useCallback((): Promise<void> => {
    return loadProjectBlueprint(projectId)
      .then(({ project: proj, blueprint: bp }) => {
        setFailure(null);
        setProject(proj);
        if (bp?.template_source !== DAILY_BRIEF_TEMPLATE_SOURCE) {
          briefBinding.current = undefined;
        } else if (briefBinding.current?.projectId !== projectId) {
          briefBinding.current = { projectId, blueprintId: bp.id };
        }
        if (bp) {
          setBlueprint(bp);
          onBlueprintSaved?.(bp.id, bp.template_source ?? null);
          setBlueprintName(bp.name);
          setSteps(bp.steps.map(withKey));
          setGlobalParams(bp.parameters);
          setGlobalParamsText(JSON.stringify(bp.parameters, null, 2));
          setTemplateSource(bp.template_source ?? null);
          setScopeConfirmation(null);
          topologyRevisionRef.current += 1;
          setTopologyDirty(false);
          setShowTemplateSelector(false);
        } else {
          setShowTemplateSelector(true);
        }
      })
      .catch(() => {
        setFailure({ step: 'load', message: 'Failed to load project.' });
      })
      .finally(() => setLoading(false));
  }, [onBlueprintSaved, projectId]);

  useEffect(() => {
    fetchData();
  }, [fetchData]);

  const markTopologyDirty = (): void => {
    topologyRevisionRef.current += 1;
    setTopologyDirty(true);
  };

  const handleTemplateSelect = (
    template: BlueprintTemplateDetail | null
  ): void => {
    setShowTemplateSelector(false);
    setBlueprint(null);
    setScopeConfirmation(null);
    markTopologyDirty();
    if (template) {
      setBlueprintName(template.name);
      setSteps(template.steps.map(withKey));
      const params = template.parameters;
      setGlobalParams(params);
      setGlobalParamsText(JSON.stringify(params, null, 2));
      setTemplateSource(template.template_source);
    } else {
      // Blank blueprint
      setBlueprintName(
        project?.name ? `${project.name} Blueprint` : 'New Blueprint'
      );
      setSteps([]);
      setGlobalParams({});
      setGlobalParamsText('{}');
      setTemplateSource(null);
    }
  };

  const handleGlobalParamsChange = (value: string): void => {
    setGlobalParamsText(value);
    try {
      const parsed = JSON.parse(value) as Record<string, unknown>;
      setGlobalParamsError(null);
      setGlobalParams(parsed);
      setScopeConfirmation(null);
    } catch {
      setGlobalParamsError('Invalid JSON');
    }
  };

  const handleStepChange = (index: number, updated: BlueprintStepDef): void => {
    setTemplateSource(null);
    setScopeConfirmation(null);
    markTopologyDirty();
    setSteps((prev) =>
      prev.map((s, i) => (i === index ? { ...updated, _key: s._key } : s))
    );
  };

  const handleMoveStep = (index: number, direction: -1 | 1): void => {
    const target = index + direction;
    if (target < 0 || target >= steps.length) return;
    setTemplateSource(null);
    setScopeConfirmation(null);
    markTopologyDirty();
    setSteps((prev) => {
      const next = [...prev];
      [next[index], next[target]] = [next[target], next[index]];
      return next;
    });
  };

  const handleRemoveStep = (index: number): void => {
    setTemplateSource(null);
    setScopeConfirmation(null);
    markTopologyDirty();
    setSteps((prev) => prev.filter((_, i) => i !== index));
  };

  const handleAddStep = (): void => {
    setTemplateSource(null);
    setScopeConfirmation(null);
    markTopologyDirty();
    setSteps((prev) => [...prev, withKey({ ...DEFAULT_STEP })]);
  };

  // The Save and Start run guards, shared by the buttons and by Retry, so
  // Retry is never offered for a step that would not run.
  const canSave =
    !readOnly && !saving && !!blueprintName.trim() && !globalParamsError;
  const canStart =
    !readOnly &&
    !starting &&
    !!blueprint?.id &&
    !topologyDirty &&
    steps.length > 0 &&
    !!approvedProtocolVersionId &&
    !(templateSource === 'daily_research_brief' && scopeConfirmation === null);
  const canRetryProtocolSync = !readOnly && !saving;

  const handleSave = async (): Promise<void> => {
    if (!canSave) return;

    const topologyRevisionAtSave = topologyRevisionRef.current;
    const parametersAtSave = globalParams;
    const previousBlueprintId = briefBinding.current?.blueprintId;
    setSaving(true);
    setFailure(null);
    let savedBrief: BlueprintResponse | null = null;
    try {
      const cleanSteps = steps.map(({ _key, ...rest }) => rest);
      const bp = await createBlueprint(projectId, {
        name: blueprintName.trim(),
        steps: cleanSteps,
        parameters: globalParams,
        ...(templateSource ? { template_source: templateSource } : {}),
      });

      if (bp && topologyRevisionRef.current === topologyRevisionAtSave) {
        setBlueprint(bp);
        setTemplateSource(bp.template_source ?? null);
        setTopologyDirty(false);
        onBlueprintSaved?.(bp.id, bp.template_source ?? null);
      }
      // The server saved this brief even when newer local edits keep the
      // editor dirty, so the workflow learns of it and its protocol draft is
      // still created.
      if (bp?.template_source === DAILY_BRIEF_TEMPLATE_SOURCE) {
        if (topologyRevisionRef.current !== topologyRevisionAtSave) {
          onBlueprintSaved?.(bp.id, bp.template_source);
        }
        savedBrief = bp;
      }
    } catch (err) {
      setFailure({
        step: 'save',
        message: failureMessage(err, 'Failed to save blueprint.'),
      });
      setSaving(false);
      return;
    }
    // A brief without a research question cannot be confirmed or started, so
    // its protocol draft waits for a save that has one.
    const question = parametersAtSave.research_question;
    if (savedBrief && typeof question === 'string' && question.trim()) {
      await runProtocolSync(
        savedBrief.id,
        parametersAtSave,
        previousBlueprintId
      );
    }
    setSaving(false);
  };

  const runProtocolSync = async (
    blueprintId: string,
    parameters: Record<string, unknown>,
    previousBlueprintId?: string
  ): Promise<void> => {
    try {
      const result = await syncDailyBriefProtocol(
        blueprintId,
        parameters,
        previousBlueprintId
      );
      if (result === 'stale') {
        // Retry reloads the newer brief.
        setFailure({ step: 'stale', message: STALE_BRIEF_MESSAGE });
      } else {
        briefBinding.current = { projectId, blueprintId };
      }
    } catch (err) {
      setFailure({
        step: 'protocol_sync',
        message: protocolSyncFailureMessage(err),
        blueprintId,
        parameters,
        previousBlueprintId,
      });
    }
  };

  // Re-runs only the protocol step of a brief that saved, without saving or
  // reloading the blueprint.
  const retryProtocolSync = async (
    blueprintId: string,
    parameters: Record<string, unknown>,
    previousBlueprintId?: string
  ): Promise<void> => {
    if (!canRetryProtocolSync) return;
    setFailure(null);
    setSaving(true);
    try {
      // A newer save (for example in another tab) owns the protocol draft
      // now; amending it for this older blueprint would displace it.
      const current = (await getProject(projectId)) as EditorProject;
      if (current.blueprint_id !== blueprintId) {
        setFailure({ step: 'stale', message: STALE_BRIEF_MESSAGE });
        return;
      }
      await runProtocolSync(blueprintId, parameters, previousBlueprintId);
    } catch (err) {
      setFailure({
        step: 'protocol_sync',
        message: protocolSyncFailureMessage(err),
        blueprintId,
        parameters,
        previousBlueprintId,
      });
    } finally {
      setSaving(false);
    }
  };

  const handleRetry = async (): Promise<void> => {
    if (!failure) return;
    switch (failure.step) {
      case 'save':
        await handleSave();
        return;
      case 'protocol_sync':
        await retryProtocolSync(
          failure.blueprintId,
          failure.parameters,
          failure.previousBlueprintId
        );
        return;
      case 'start':
        await handleStartRun();
        return;
      case 'load':
      case 'stale':
        setFailure(null);
        setLoading(true);
        void fetchData();
        return;
    }
  };

  const handleStartRun = async (): Promise<void> => {
    if (!canStart || !blueprint?.id || !approvedProtocolVersionId) return;
    setStarting(true);
    setFailure(null);
    try {
      const run = await startRun(blueprint.id, {
        protocol_version_id: approvedProtocolVersionId,
        parameters_override: {},
        ...(templateSource === 'daily_research_brief' && scopeConfirmation
          ? { scope_confirmation: scopeConfirmation }
          : {}),
      });
      if (run?.id) {
        router.push(`/research-engine/runs/${run.id}`);
      }
    } catch (err) {
      setFailure({
        step: 'start',
        message: failureMessage(err, 'Failed to start run.'),
      });
      setStarting(false);
    }
  };

  const isDailyBrief = templateSource === DAILY_BRIEF_TEMPLATE_SOURCE;
  const canRetryStep: Record<EditorFailure['step'], boolean> = {
    load: true,
    stale: true,
    save: canSave,
    protocol_sync: canRetryProtocolSync,
    start: canStart,
  };

  // Loading state
  if (loading) {
    return (
      <div className="space-y-6">
        <div className="h-4 w-32 rounded bg-muted animate-pulse" />
        <div className="flex items-start justify-between gap-4">
          <div className="space-y-2 flex-1">
            <div className="h-7 w-1/3 rounded bg-muted animate-pulse" />
            <div className="h-4 w-1/4 rounded bg-muted animate-pulse" />
          </div>
          <div className="h-9 w-20 rounded-lg bg-muted animate-pulse" />
        </div>
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <div className="lg:col-span-2 space-y-3">
            <div className="h-14 rounded-lg bg-muted animate-pulse" />
            <div className="h-14 rounded-lg bg-muted animate-pulse" />
            <div className="h-14 rounded-lg bg-muted animate-pulse" />
          </div>
          <div className="h-64 rounded-xl bg-muted animate-pulse" />
        </div>
        <span className="sr-only" role="status">
          Loading project
        </span>
      </div>
    );
  }

  if (readOnly && showTemplateSelector) {
    return (
      <div className="rounded-xl border border-border bg-card p-5">
        <h2 className="font-medium text-foreground">Research blueprint</h2>
        <p className="mt-1 text-sm text-muted-foreground">
          No blueprint was saved before this project was archived.
        </p>
      </div>
    );
  }

  // Template selector
  if (showTemplateSelector) {
    return (
      <div>
        <button
          type="button"
          onClick={() => router.push('/research-engine')}
          className="flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground mb-6 transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 rounded"
        >
          <ArrowLeft aria-hidden="true" className="h-4 w-4" />
          Back to projects
        </button>
        {project && (
          <h1 className="text-xl font-semibold text-foreground mb-6">
            {project.name}
          </h1>
        )}
        <TemplateSelector onSelect={handleTemplateSelect} />
      </div>
    );
  }

  // Editor
  return (
    <div>
      {/* Navigation */}
      <button
        type="button"
        onClick={() => router.push('/research-engine')}
        className="flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground mb-6 transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 rounded"
      >
        <ArrowLeft aria-hidden="true" className="h-4 w-4" />
        Back to projects
      </button>

      {/* Header */}
      <div className="flex flex-col md:flex-row md:items-start justify-between gap-4 mb-6">
        <div className="flex-1 min-w-0">
          <label htmlFor="blueprint-name" className="sr-only">
            Blueprint name
          </label>
          <input
            id="blueprint-name"
            type="text"
            value={blueprintName}
            disabled={readOnly}
            onChange={(e) => setBlueprintName(e.target.value)}
            className="text-xl font-semibold bg-transparent text-foreground border-none outline-hidden w-full focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 rounded placeholder:text-muted-foreground/60 transition-colors"
            placeholder="Blueprint name"
          />
          {project && (
            <p className="text-sm text-muted-foreground mt-1">
              Project: {project.name}
            </p>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2 shrink-0">
          <button
            type="button"
            onClick={handleSave}
            disabled={!canSave}
            className="flex items-center gap-2 px-4 py-2 rounded-lg border border-border bg-card text-sm font-medium text-foreground hover:border-primary/40 hover:bg-muted/50 transition-colors disabled:opacity-50 disabled:cursor-not-allowed focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
          >
            {saving ? (
              <Loader2 aria-hidden="true" className="h-4 w-4 animate-spin" />
            ) : (
              <Save aria-hidden="true" className="h-4 w-4" />
            )}
            {saving ? 'Saving' : 'Save'}
          </button>

          {blueprint && (
            <button
              type="button"
              onClick={handleStartRun}
              disabled={!canStart}
              className="flex items-center gap-2 px-4 py-2 rounded-lg bg-primary text-primary-foreground text-sm font-medium hover:bg-primary/90 transition-colors disabled:opacity-50 disabled:cursor-not-allowed focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
            >
              {starting ? (
                <Loader2 aria-hidden="true" className="h-4 w-4 animate-spin" />
              ) : (
                <Play aria-hidden="true" className="h-4 w-4" />
              )}
              {starting ? 'Starting' : 'Start run'}
            </button>
          )}
          {blueprint && isDailyBrief && topologyDirty ? (
            <p className="max-w-56 text-xs text-muted-foreground">
              Save your changes before starting a run.
            </p>
          ) : (
            blueprint &&
            !approvedProtocolVersionId && (
              <p className="max-w-56 text-xs text-muted-foreground">
                {isDailyBrief
                  ? "An independent supervisor must approve this brief's protocol before it can start."
                  : 'Approve a protocol version before starting a run.'}
              </p>
            )
          )}
        </div>
      </div>

      {/* Error */}
      {failure && (
        <div
          role="alert"
          className="flex items-start gap-3 p-4 rounded-xl border border-destructive/30 bg-destructive/5 mb-6"
        >
          <AlertCircle
            aria-hidden="true"
            className="h-5 w-5 text-destructive shrink-0 mt-0.5"
          />
          <div className="flex-1">
            <p className="text-sm text-foreground">{failure.message}</p>
            <button
              type="button"
              onClick={() => void handleRetry()}
              disabled={!canRetryStep[failure.step]}
              className="mt-1 text-sm font-medium text-primary underline-offset-4 hover:underline disabled:opacity-50 disabled:cursor-not-allowed disabled:no-underline focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 rounded"
            >
              Retry
            </button>
          </div>
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Steps list */}
        <div className="lg:col-span-2 space-y-3">
          <div className="flex items-center justify-between mb-2">
            <h2 className="text-sm font-medium text-foreground">
              Steps ({steps.length})
            </h2>
            <button
              type="button"
              onClick={handleAddStep}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-primary rounded-lg border border-border hover:border-primary/40 hover:bg-primary/5 transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
            >
              <Plus aria-hidden="true" className="h-3.5 w-3.5" />
              Add step
            </button>
          </div>

          {steps.length === 0 ? (
            <div className="text-center py-12 rounded-xl border border-dashed border-border bg-muted/20">
              <p className="text-sm text-muted-foreground mb-3">
                No steps yet. Add a step to define what this blueprint does.
              </p>
              <button
                type="button"
                onClick={handleAddStep}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-primary rounded-lg border border-border hover:border-primary/40 hover:bg-primary/5 transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
              >
                <Plus aria-hidden="true" className="h-3.5 w-3.5" />
                Add your first step
              </button>
            </div>
          ) : (
            steps.map((step, idx) => (
              <StepCard
                key={step._key}
                step={step}
                index={idx}
                totalSteps={steps.length}
                onChange={(updated) => handleStepChange(idx, updated)}
                onMoveUp={() => handleMoveStep(idx, -1)}
                onMoveDown={() => handleMoveStep(idx, 1)}
                onRemove={() => handleRemoveStep(idx)}
              />
            ))
          )}
        </div>

        {/* Global parameters sidebar */}
        <div className="space-y-4">
          <div className="rounded-xl border border-border bg-card shadow-xs p-4">
            <h3 className="text-sm font-medium text-foreground mb-3">
              {templateSource === 'daily_research_brief'
                ? 'Daily Research Brief'
                : 'Global parameters'}
            </h3>

            {templateSource === 'daily_research_brief' ? (
              <DailyResearchBriefSetup
                initialParameters={globalParams}
                onEdit={markTopologyDirty}
                onChange={(parameters, confirmation) => {
                  setGlobalParams(parameters);
                  setGlobalParamsText(JSON.stringify(parameters, null, 2));
                  setGlobalParamsError(null);
                  setScopeConfirmation(confirmation);
                }}
              />
            ) : (
              <>
                {/* Quick fields for common params */}
                <div className="space-y-3 mb-4">
                  <div>
                    <label
                      htmlFor="param-topic"
                      className="block text-xs font-medium text-muted-foreground mb-1"
                    >
                      Topic
                    </label>
                    <input
                      id="param-topic"
                      type="text"
                      value={(globalParams.topic as string) ?? ''}
                      onChange={(e) =>
                        setGlobalParams((prev) => {
                          const next = {
                            ...prev,
                            topic: e.target.value || undefined,
                          };
                          if (!next.topic) delete next.topic;
                          setGlobalParamsText(JSON.stringify(next, null, 2));
                          return next;
                        })
                      }
                      placeholder="Research topic"
                      className="w-full px-3 py-2 rounded-lg bg-background border border-border text-sm text-foreground placeholder:text-muted-foreground/60 focus:outline-hidden focus:border-primary focus-visible:ring-2 focus-visible:ring-ring transition-colors"
                    />
                  </div>

                  <div>
                    <label
                      htmlFor="param-date-start"
                      className="block text-xs font-medium text-muted-foreground mb-1"
                    >
                      Date range start
                    </label>
                    <input
                      id="param-date-start"
                      type="date"
                      value={(globalParams.date_start as string) ?? ''}
                      onChange={(e) =>
                        setGlobalParams((prev) => {
                          const next = {
                            ...prev,
                            date_start: e.target.value || undefined,
                          };
                          if (!next.date_start) delete next.date_start;
                          setGlobalParamsText(JSON.stringify(next, null, 2));
                          return next;
                        })
                      }
                      className="w-full px-3 py-2 rounded-lg bg-background border border-border text-sm text-foreground focus:outline-hidden focus:border-primary focus-visible:ring-2 focus-visible:ring-ring transition-colors"
                    />
                  </div>

                  <div>
                    <label
                      htmlFor="param-date-end"
                      className="block text-xs font-medium text-muted-foreground mb-1"
                    >
                      Date range end
                    </label>
                    <input
                      id="param-date-end"
                      type="date"
                      value={(globalParams.date_end as string) ?? ''}
                      onChange={(e) =>
                        setGlobalParams((prev) => {
                          const next = {
                            ...prev,
                            date_end: e.target.value || undefined,
                          };
                          if (!next.date_end) delete next.date_end;
                          setGlobalParamsText(JSON.stringify(next, null, 2));
                          return next;
                        })
                      }
                      className="w-full px-3 py-2 rounded-lg bg-background border border-border text-sm text-foreground focus:outline-hidden focus:border-primary focus-visible:ring-2 focus-visible:ring-ring transition-colors"
                    />
                  </div>

                  <div>
                    <span className="block text-xs font-medium text-muted-foreground mb-1">
                      Search sources
                    </span>
                    <SourceSelector
                      selected={
                        (Array.isArray(globalParams.sources)
                          ? globalParams.sources
                          : (steps.find((step) => step.type === 'search')
                              ?.parameters?.sources ?? [])) as string[]
                      }
                      onChange={(sources) => {
                        setTemplateSource(null);
                        setScopeConfirmation(null);
                        markTopologyDirty();
                        setSteps((prev) =>
                          prev.map((step) =>
                            step.type === 'search'
                              ? {
                                  ...step,
                                  parameters: { ...step.parameters, sources },
                                }
                              : step
                          )
                        );
                        setGlobalParams((prev) => {
                          const next = { ...prev, sources };
                          setGlobalParamsText(JSON.stringify(next, null, 2));
                          return next;
                        });
                      }}
                    />
                  </div>
                </div>

                {/* Raw JSON editor */}
                <div>
                  <label
                    htmlFor="param-raw-json"
                    className="block text-xs font-medium text-muted-foreground mb-1"
                  >
                    Raw JSON
                  </label>
                  <textarea
                    id="param-raw-json"
                    value={globalParamsText}
                    onChange={(e) => handleGlobalParamsChange(e.target.value)}
                    rows={6}
                    aria-invalid={!!globalParamsError}
                    className={`w-full px-3 py-2 rounded-lg bg-background border text-xs font-mono text-foreground focus:outline-hidden focus-visible:ring-2 focus-visible:ring-ring resize-none transition-colors ${
                      globalParamsError
                        ? 'border-destructive/50 focus:border-destructive'
                        : 'border-border focus:border-primary'
                    }`}
                  />
                  {globalParamsError && (
                    <p role="alert" className="mt-1 text-xs text-destructive">
                      {globalParamsError}
                    </p>
                  )}
                </div>
              </>
            )}
          </div>

          {/* Blueprint info */}
          {blueprint && (
            <div className="rounded-xl border border-border bg-card shadow-xs p-4">
              <h3 className="text-sm font-medium text-foreground mb-2">
                Blueprint info
              </h3>
              <dl className="space-y-1.5 text-xs text-muted-foreground">
                <div className="flex items-center gap-2">
                  <dt>ID</dt>
                  <dd className="font-mono text-foreground truncate">
                    {blueprint.id}
                  </dd>
                </div>
                {templateSource && (
                  <div className="flex items-center gap-2">
                    <dt>Template</dt>
                    <dd className="text-foreground truncate">
                      {templateSource}
                    </dd>
                  </div>
                )}
              </dl>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

export default BlueprintEditor;
