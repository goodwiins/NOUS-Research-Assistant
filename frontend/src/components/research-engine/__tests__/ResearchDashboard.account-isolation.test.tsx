import { QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { ResearchDashboard } from '../ResearchDashboard';
import { researchEngineKeys } from '@/hooks/useResearchEngine';
import { resetAccountSession } from '@/lib/account-session';
import { listProjects, listTemplates } from '@/services/researchEngineService';
import type { ResearchProject } from '@/store/research-engine-store';
import { createTestQueryClient } from '@/test/test-utils';

vi.mock('@/services/researchEngineService', () => ({
  listProjects: vi.fn(),
  listTemplates: vi.fn().mockResolvedValue([]),
}));
vi.mock('../ProjectCard', () => ({
  ProjectCard: ({ project }: { project: ResearchProject }) => (
    <p>{project.id}</p>
  ),
}));
vi.mock('../CreateProjectModal', () => ({ CreateProjectModal: () => null }));
beforeEach(() => {
  vi.mocked(listTemplates).mockResolvedValue([]);
});

it.each(['success', 'rejection'])(
  'ignores A research project %s after an account reset',
  async (outcome) => {
    const queryClient = createTestQueryClient();
    let resolve!: (value: never) => void;
    let reject!: (reason: Error) => void;
    vi.mocked(listProjects).mockReturnValueOnce(
      new Promise((yes, no) => {
        resolve = yes;
        reject = no;
      })
    );
    render(
      <QueryClientProvider client={queryClient}>
        <ResearchDashboard />
      </QueryClientProvider>
    );
    await waitFor(() => expect(listProjects).toHaveBeenCalledOnce());
    act(() => {
      resetAccountSession();
    });
    await act(async () => {
      if (outcome === 'success') resolve([{ id: 'A-only-project' }] as never);
      else reject(new Error('A-only-error'));
    });
    await waitFor(() =>
      expect(
        queryClient.getQueryState(researchEngineKeys.projects())?.fetchStatus
      ).toBe('idle')
    );
    expect(screen.queryByText('A-only-project')).not.toBeInTheDocument();
    expect(screen.queryByText(/A-only-error/)).not.toBeInTheDocument();
    expect(
      queryClient.getQueryData(researchEngineKeys.projects())
    ).toBeUndefined();
  }
);

it('renders projects from the projects query', async () => {
  const queryClient = createTestQueryClient();
  vi.mocked(listProjects).mockResolvedValueOnce([{ id: 'B-project' } as never]);
  render(
    <QueryClientProvider client={queryClient}>
      <ResearchDashboard />
    </QueryClientProvider>
  );
  expect(await screen.findByText('B-project')).toBeInTheDocument();
  expect(queryClient.getQueryData(researchEngineKeys.projects())).toEqual([
    { id: 'B-project' },
  ]);
});
