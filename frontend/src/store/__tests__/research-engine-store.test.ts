import { beforeEach, describe, expect, it } from 'vitest';
import type { ProjectResponse } from '@/services/researchEngineService';
import { useResearchEngineStore } from '../research-engine-store';

const RUN_ID = '11111111-1111-4111-8111-111111111111';

describe('research engine selection store', () => {
  beforeEach(() => {
    useResearchEngineStore.setState(
      useResearchEngineStore.getInitialState(),
      true
    );
  });

  it('starts with no selected project or run', () => {
    const state = useResearchEngineStore.getState();
    expect(state.activeProject).toBeNull();
    expect(state.activeRunId).toBeNull();
  });

  it('holds only the selected project and run', () => {
    const project = { id: 'project-1' } as ProjectResponse;
    const store = useResearchEngineStore.getState();

    store.setActiveProject(project);
    store.setActiveRunId(RUN_ID);

    const state = useResearchEngineStore.getState();
    expect(state.activeProject).toBe(project);
    expect(state.activeRunId).toBe(RUN_ID);
    expect(Object.keys(state).sort()).toEqual([
      'activeProject',
      'activeRunId',
      'setActiveProject',
      'setActiveRunId',
    ]);

    store.setActiveProject(null);
    store.setActiveRunId(null);
    expect(useResearchEngineStore.getState()).toMatchObject({
      activeProject: null,
      activeRunId: null,
    });
  });
});
