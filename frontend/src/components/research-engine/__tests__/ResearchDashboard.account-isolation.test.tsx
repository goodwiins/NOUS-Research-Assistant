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
const modal = vi.hoisted(() => ({
  onCreated: undefined as (() => void) | undefined,
}));
vi.mock('../CreateProjectModal', () => ({
  CreateProjectModal: ({ onCreated }: { onCreated: () => void }) => {
    modal.onCreated = onCreated;
    return null;
  },
}));
beforeEach(() => {
  vi.mocked(listProjects).mockReset();
  vi.mocked(listTemplates).mockResolvedValue([]);
});

function renderDashboard(): ReturnType<typeof createTestQueryClient> {
  const queryClient = createTestQueryClient();
  render(
    <QueryClientProvider client={queryClient}>
      <ResearchDashboard />
    </QueryClientProvider>
  );
  return queryClient;
}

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

it('hides A projects as soon as the account resets and reads B projects', async () => {
  let resolveB!: (value: never) => void;
  vi.mocked(listProjects)
    .mockResolvedValueOnce([{ id: 'A-project' } as never])
    .mockReturnValueOnce(
      new Promise((yes) => {
        resolveB = yes;
      })
    );
  const queryClient = renderDashboard();
  expect(await screen.findByText('A-project')).toBeInTheDocument();

  act(() => {
    queryClient.clear();
    resetAccountSession();
  });

  expect(screen.queryByText('A-project')).not.toBeInTheDocument();
  expect(
    screen.getByRole('status', { name: 'Loading projects' })
  ).toBeInTheDocument();
  await waitFor(() => expect(listProjects).toHaveBeenCalledTimes(2));
  await act(async () => {
    resolveB([{ id: 'B-project' }] as never);
  });
  expect(await screen.findByText('B-project')).toBeInTheDocument();
  expect(screen.queryByText('A-project')).not.toBeInTheDocument();
});

it('reads the list again when the dashboard mounts again', async () => {
  // The app's defaults: a cached list stays fresh for 5 minutes.
  const queryClient = createTestQueryClient();
  queryClient.setDefaultOptions({
    queries: { retry: false, staleTime: 5 * 60 * 1000, gcTime: Infinity },
  });
  vi.mocked(listProjects)
    .mockResolvedValueOnce([{ id: 'old-project' } as never])
    .mockResolvedValueOnce([
      { id: 'old-project' } as never,
      { id: 'new-project' } as never,
    ]);
  const first = render(
    <QueryClientProvider client={queryClient}>
      <ResearchDashboard />
    </QueryClientProvider>
  );
  expect(await screen.findByText('old-project')).toBeInTheDocument();
  first.unmount();

  render(
    <QueryClientProvider client={queryClient}>
      <ResearchDashboard />
    </QueryClientProvider>
  );

  expect(await screen.findByText('new-project')).toBeInTheDocument();
  expect(listProjects).toHaveBeenCalledTimes(2);
});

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

it('shows the loading skeleton while the projects request is pending', async () => {
  vi.mocked(listProjects).mockReturnValueOnce(new Promise(() => {}));
  renderDashboard();
  expect(
    screen.getByRole('status', { name: 'Loading projects' })
  ).toBeInTheDocument();
  expect(screen.queryByText('No projects yet')).not.toBeInTheDocument();
});

it('shows the empty state for an empty project list', async () => {
  vi.mocked(listProjects).mockResolvedValueOnce([]);
  renderDashboard();
  expect(await screen.findByText('No projects yet')).toBeInTheDocument();
  expect(
    screen.queryByRole('status', { name: 'Loading projects' })
  ).not.toBeInTheDocument();
});

it('shows the service error without the raw error for a failed request', async () => {
  vi.mocked(listProjects).mockRejectedValueOnce(
    new Error('internal projects failure')
  );
  renderDashboard();
  expect(await screen.findByRole('alert')).toHaveTextContent(
    'Service unavailable'
  );
  expect(
    screen.queryByText(/internal projects failure/)
  ).not.toBeInTheDocument();
});

it('reads the list again after a project is created during the first request', async () => {
  let resolveFirst!: (value: never[]) => void;
  vi.mocked(listProjects)
    .mockReturnValueOnce(
      new Promise((resolve) => {
        resolveFirst = resolve;
      })
    )
    .mockResolvedValueOnce([{ id: 'created-project' } as never]);
  renderDashboard();
  await waitFor(() => expect(listProjects).toHaveBeenCalledOnce());

  await act(async () => {
    modal.onCreated?.();
  });
  await waitFor(() => expect(listProjects).toHaveBeenCalledTimes(2));
  await act(async () => {
    resolveFirst([]);
  });

  expect(await screen.findByText('created-project')).toBeInTheDocument();
});
