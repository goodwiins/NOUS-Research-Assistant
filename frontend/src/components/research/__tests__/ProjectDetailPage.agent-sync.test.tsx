import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Mock, MockInstance } from 'vitest';
import { QueryClient } from '@tanstack/react-query';
import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@/test/test-utils';
import { resetAccountSession } from '@/lib/account-session';
import { setAppQueryClient } from '@/lib/query-client';
import { useAgentChatStore } from '@/store/agentChatStore';
import ProjectDetailPage from '../../../../app/(dashboard)/projects/[id]/page';
import { useProjectStore } from '@/store/projectStore';
import { projectService } from '@/services/projectService';
import { projectSkillService } from '@/services/projectSkillService';
import toast from 'react-hot-toast';

const mockPush = vi.fn();
const mockParams: { id: string } = { id: 'proj-1' };

vi.mock('next/navigation', () => ({
  useParams: () => mockParams,
  useRouter: () => ({ push: mockPush }),
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

vi.mock('@/stores/authStore', () => ({
  useAuthStore: () => ({ isAuthenticated: true }),
}));

vi.mock('@/store/projectStore', () => ({
  useProjectStore: vi.fn(),
}));

vi.mock('@/services/projectService', () => ({
  projectService: {
    listDrafts: vi.fn(),
    getDraft: vi.fn(),
    compareDrafts: vi.fn(),
    cancelGeneration: vi.fn(),
    generateDraft: vi.fn(),
    getGenerationStatus: vi.fn(),
    downloadDraftExport: vi.fn(),
    addDocumentToProject: vi.fn(),
  },
}));
vi.mock('react-hot-toast', () => ({
  default: {
    success: vi.fn(),
    error: vi.fn(),
  },
}));
vi.mock('@/services/projectSkillService', () => ({
  projectSkillService: { list: vi.fn() },
}));

vi.mock('@/components/research/ProjectHeader', () => ({
  ProjectHeader: ({ project }: { project: { name: string } }) => (
    <div>{project.name}</div>
  ),
}));
vi.mock('@/components/research/DocumentList', () => ({
  DocumentList: () => <div>Documents Content</div>,
}));
vi.mock('@/components/research/DraftGenerator', () => ({
  DraftGenerator: ({
    onGenerate,
  }: {
    onGenerate: (config: unknown) => void;
  }) => (
    <button
      onClick={() =>
        onGenerate({
          themes: ['A private theme'],
          style: 'academic',
          maxSections: 2,
          includeAbstract: true,
        })
      }
    >
      Draft Generator
    </button>
  ),
}));
vi.mock('@/components/research/DraftViewer', () => ({
  DraftViewer: ({ draft }: { draft: { title: string } }) => (
    <div>{draft.title}</div>
  ),
}));
vi.mock('@/components/research/DraftGenerationProgress', () => ({
  DraftGenerationProgress: () => <div>Draft Progress</div>,
}));
vi.mock('@/components/research/DraftComparison', () => ({
  DraftComparison: () => <div>Draft Comparison</div>,
}));
vi.mock('@/components/research/DraftExportModal', () => ({
  DraftExportModal: () => null,
}));
vi.mock('@/components/research/ProjectChatTab', () => ({
  ProjectChatTab: () => <div>Project Chat</div>,
}));
vi.mock('@/components/research/ExtractionMatrix', () => ({
  ExtractionMatrix: ({ projectId }: { projectId: string }) => (
    <div>Matrix {projectId}</div>
  ),
}));
vi.mock('@/components/research/ResearchPipeline', () => ({
  ResearchPipeline: () => <div>Pipeline</div>,
}));
vi.mock('@/components/research/NoteEditor', () => ({
  NoteEditor: () => null,
}));
vi.mock('@/components/research/NoteList', () => ({
  NoteList: () => <div>Notes</div>,
}));
vi.mock('@/components/research/ProjectSkillsTab', () => ({
  ProjectSkillsTab: () => <div>Project Skills Tab</div>,
}));
vi.mock('@/components/research-engine/ProjectWorkflow', () => ({
  ProjectWorkflow: ({ project }: { project: { id: string } }) => (
    <div>Workflow {project.id}</div>
  ),
}));
vi.mock('@/components/upload', () => ({
  // Simulates the wizard's "Done" step.
  DocumentUploadWizard: ({
    isOpen,
    onComplete,
  }: {
    isOpen: boolean;
    onComplete?: (documentIds: string[]) => void;
  }) =>
    isOpen ? (
      <button onClick={() => onComplete?.(['d1', 'd2'])}>Wizard Done</button>
    ) : null,
}));

const mockUseProjectStore = useProjectStore as unknown as Mock;
const mockProjectService = vi.mocked(projectService);
const mockProjectSkillService = vi.mocked(projectSkillService);

const mockFetchProject = vi.fn().mockResolvedValue(undefined);
const mockFetchProjectDocuments = vi.fn().mockResolvedValue(undefined);
const mockFetchProjectNotes = vi.fn().mockResolvedValue(undefined);
const mockFetchBibliography = vi.fn().mockResolvedValue(undefined);
const mockDownloadBibliography = vi.fn().mockResolvedValue(undefined);
const mockRemoveDocument = vi.fn().mockResolvedValue(undefined);
const mockCreateNote = vi.fn().mockResolvedValue(undefined);
const mockUpdateNote = vi.fn().mockResolvedValue(undefined);
const mockDeleteNote = vi.fn().mockResolvedValue(undefined);
const mockToggleNotePin = vi.fn().mockResolvedValue(undefined);
const mockClearError = vi.fn();

describe('ProjectDetailPage agent sync', () => {
  beforeEach(() => {
    mockParams.id = 'proj-1';
    window.history.replaceState(null, '', '/projects/proj-1');
    useAgentChatStore.getState().reset();
    vi.clearAllMocks();
    // Vitest config has `restoreMocks: true`, which resets `.mockResolvedValue`
    // set on bare `vi.fn()` between tests. Re-arm the resolutions here so the
    // page component's `fetchProject(...).then(...)` chain doesn't see undefined.
    mockFetchProject.mockResolvedValue(undefined);
    mockFetchProjectDocuments.mockResolvedValue(undefined);
    mockFetchProjectNotes.mockResolvedValue(undefined);
    mockFetchBibliography.mockResolvedValue(undefined);
    mockDownloadBibliography.mockResolvedValue(undefined);
    mockRemoveDocument.mockResolvedValue(undefined);
    mockCreateNote.mockResolvedValue(undefined);
    mockUpdateNote.mockResolvedValue(undefined);
    mockDeleteNote.mockResolvedValue(undefined);
    mockToggleNotePin.mockResolvedValue(undefined);
    mockProjectSkillService.list.mockRejectedValue({
      error: { status_code: 404 },
    });

    mockUseProjectStore.mockReturnValue({
      currentProject: {
        id: 'proj-1',
        name: 'Project One',
        workspace_id: 'ws-1',
        created_at: '2026-03-25T00:00:00Z',
        updated_at: '2026-03-25T00:00:00Z',
      },
      projectDocuments: [],
      projectNotes: [],
      bibliography: null,
      loading: false,
      mutating: false,
      documentsLoading: false,
      notesLoading: false,
      error: null,
      fetchProject: mockFetchProject,
      fetchProjectDocuments: mockFetchProjectDocuments,
      fetchProjectNotes: mockFetchProjectNotes,
      removeDocument: mockRemoveDocument,
      createNote: mockCreateNote,
      updateNote: mockUpdateNote,
      deleteNote: mockDeleteNote,
      toggleNotePin: mockToggleNotePin,
      fetchBibliography: mockFetchBibliography,
      downloadBibliography: mockDownloadBibliography,
      clearError: mockClearError,
    });

    mockProjectService.listDrafts.mockResolvedValue({
      drafts: [
        {
          id: 'draft-1',
          project_id: 'proj-1',
          version: 1,
          title: 'Draft One',
          themes: ['theme'],
          word_count: 500,
          citation_count: 2,
          is_current: true,
          created_at: '2026-03-25T00:00:00Z',
        },
      ],
      total: 1,
      skip: 0,
      limit: 50,
    });
    mockProjectService.getDraft.mockResolvedValue({
      id: 'draft-1',
      project_id: 'proj-1',
      version: 1,
      title: 'Draft One',
      content: 'Draft content',
      themes: ['theme'],
      word_count: 500,
      citation_count: 2,
      is_current: true,
      created_at: '2026-03-25T00:00:00Z',
    });
  });

  it('reloads drafts when project data changes while the drafts tab is active', async () => {
    render(<ProjectDetailPage />);

    await screen.findByText('Project One');

    fireEvent.click(screen.getByRole('tab', { name: /drafts/i }));

    await waitFor(() => {
      expect(mockProjectService.listDrafts).toHaveBeenCalledTimes(1);
    });

    await act(async () => {
      useAgentChatStore.setState({ projectDataVersion: 1 });
    });

    await waitFor(() => {
      expect(mockProjectService.listDrafts).toHaveBeenCalledTimes(2);
    });
  });

  it('opens the draft named by a chat completion link', async () => {
    window.history.replaceState(
      null,
      '',
      '/projects/proj-1?tab=drafts&draftId=draft-1'
    );
    mockProjectService.listDrafts.mockResolvedValue({
      drafts: [
        {
          id: 'draft-2',
          project_id: 'proj-1',
          version: 2,
          title: 'Draft Two',
          is_current: true,
          created_at: '2026-03-26T00:00:00Z',
        },
        {
          id: 'draft-1',
          project_id: 'proj-1',
          version: 1,
          title: 'Draft One',
          is_current: false,
          created_at: '2026-03-25T00:00:00Z',
        },
      ],
      total: 2,
      skip: 0,
      limit: 50,
    } as never);

    render(<ProjectDetailPage />);

    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /drafts/i })).toHaveAttribute(
        'aria-selected',
        'true'
      );
      expect(mockProjectService.getDraft).toHaveBeenCalledWith(
        'proj-1',
        'draft-1'
      );
    });
  });

  it('keeps workflow, source, matrix, and draft reads on the collection id', async () => {
    window.history.replaceState(null, '', '/projects/proj-1?tab=workflow');
    const { user } = render(<ProjectDetailPage />);

    expect(await screen.findByText('Workflow proj-1')).toBeInTheDocument();
    expect(mockFetchProjectDocuments).toHaveBeenCalledWith('proj-1');

    await user.click(screen.getByRole('button', { name: /more tabs/i }));
    await user.click(screen.getByRole('menuitem', { name: /matrix/i }));
    expect(await screen.findByText('Matrix proj-1')).toBeInTheDocument();

    await user.click(screen.getByRole('tab', { name: /drafts/i }));
    await waitFor(() =>
      expect(mockProjectService.listDrafts).toHaveBeenCalledWith('proj-1', {
        limit: 50,
      })
    );
  });

  it('opens a linked draft beyond the first page of versions', async () => {
    window.history.replaceState(
      null,
      '',
      '/projects/proj-1?tab=drafts&draftId=draft-1'
    );
    mockProjectService.listDrafts.mockResolvedValue({
      drafts: Array.from({ length: 50 }, (_, index) => ({
        id: `draft-${51 - index}`,
        project_id: 'proj-1',
        version: 51 - index,
        title: `Draft ${51 - index}`,
        is_current: index === 0,
        created_at: '2026-03-26T00:00:00Z',
      })),
      total: 51,
      skip: 0,
      limit: 50,
    } as never);
    mockProjectService.getDraft.mockImplementation(
      async (_projectId, draftId) => ({
        id: draftId,
        project_id: 'proj-1',
        version: draftId === 'draft-1' ? 1 : 51,
        title: draftId === 'draft-1' ? 'Draft One' : 'Draft 51',
        content: 'Draft content',
        themes: ['theme'],
        word_count: 500,
        citation_count: 2,
        is_current: draftId !== 'draft-1',
        created_at: '2026-03-25T00:00:00Z',
      })
    );

    render(<ProjectDetailPage />);

    expect(await screen.findByText('Draft One')).toBeInTheDocument();
    expect(mockProjectService.getDraft).toHaveBeenCalledWith(
      'proj-1',
      'draft-1'
    );
  });

  it('opens a completion link while already viewing the project', async () => {
    const { rerender } = render(<ProjectDetailPage />);
    expect(
      await screen.findByRole('tab', { name: /documents/i })
    ).toHaveAttribute('aria-selected', 'true');

    window.history.pushState(
      null,
      '',
      '/projects/proj-1?tab=drafts&draftId=draft-1'
    );
    rerender(<ProjectDetailPage />);

    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /drafts/i })).toHaveAttribute(
        'aria-selected',
        'true'
      );
      expect(mockProjectService.getDraft).toHaveBeenCalledWith(
        'proj-1',
        'draft-1'
      );
    });
  });

  it('loads an uppercase-UUID project URL under the canonical lowercase id (GOO-778)', async () => {
    const id = '0f8e2a1c-3b4d-4e5f-8a9b-0c1d2e3f4a5b';
    mockParams.id = id.toUpperCase();

    render(<ProjectDetailPage />);

    await waitFor(() => expect(mockFetchProject).toHaveBeenCalledWith(id));
    expect(mockFetchProjectDocuments).toHaveBeenCalledWith(id);
    expect(mockFetchProjectNotes).toHaveBeenCalledWith(id);
  });

  it('refreshes project data when the refresh button is clicked', async () => {
    const { user } = render(<ProjectDetailPage />);

    await screen.findByText('Project One');

    expect(mockFetchProject).toHaveBeenCalledTimes(1);
    expect(mockFetchProjectDocuments).toHaveBeenCalledTimes(1);
    expect(mockFetchProjectNotes).toHaveBeenCalledTimes(1);

    await act(async () => {
      await user.click(screen.getByRole('button', { name: /refresh/i }));
    });

    await waitFor(() => {
      expect(mockFetchProject).toHaveBeenCalledTimes(2);
      expect(mockFetchProjectDocuments).toHaveBeenCalledTimes(2);
      expect(mockFetchProjectNotes).toHaveBeenCalledTimes(2);
    });
  });

  it('adds Skills as a secondary tab only when the backend catalog is available', async () => {
    mockProjectSkillService.list.mockResolvedValue({
      skills: [],
      pending_change_requests: [],
      capabilities: { can_edit: false, can_admin: false },
    } as never);
    const { user } = render(<ProjectDetailPage />);

    await screen.findByText('Project One');
    await user.click(screen.getByRole('button', { name: /more tabs/i }));
    const skills = await screen.findByRole('menuitem', { name: /skills/i });
    await user.click(skills);

    expect(await screen.findByText('Project Skills Tab')).toBeInTheDocument();
  });

  describe('linking wizard uploads to the project', () => {
    let invalidateQueries: MockInstance<QueryClient['invalidateQueries']>;

    beforeEach(() => {
      // A fresh spied client per test so call counts never leak between cases.
      const client = new QueryClient();
      invalidateQueries = vi
        .spyOn(client, 'invalidateQueries')
        .mockResolvedValue(undefined);
      setAppQueryClient(client);
    });

    afterEach(() => {
      // Restore the "not mounted" state.
      setAppQueryClient(null);
    });

    const openWizardAndFinish = async (): Promise<void> => {
      const { user } = render(<ProjectDetailPage />);
      await screen.findByText('Project One');
      mockFetchProjectDocuments.mockClear();
      await user.click(screen.getByRole('button', { name: /upload/i }));
      await user.click(
        await screen.findByRole('button', { name: 'Wizard Done' })
      );
    };

    it('tells the user when a document could not be added to the project', async () => {
      mockProjectService.addDocumentToProject
        .mockResolvedValueOnce({} as never)
        .mockRejectedValueOnce(new Error('403 Forbidden'));

      await openWizardAndFinish();

      await waitFor(() => {
        expect(vi.mocked(toast.error)).toHaveBeenCalledWith(
          '1 of 2 documents could not be added to this project'
        );
      });
      expect(mockProjectService.addDocumentToProject.mock.calls).toEqual([
        ['proj-1', 'd1'],
        ['proj-1', 'd2'],
      ]);
      // Still refresh so the documents that did link are shown.
      expect(mockFetchProjectDocuments).toHaveBeenCalledWith('proj-1');
    });

    it('stays quiet when every uploaded document links to the project', async () => {
      mockProjectService.addDocumentToProject.mockResolvedValue({} as never);

      await openWizardAndFinish();

      await waitFor(() => {
        expect(mockFetchProjectDocuments).toHaveBeenCalledWith('proj-1');
      });
      expect(mockProjectService.addDocumentToProject).toHaveBeenCalledTimes(2);
      expect(vi.mocked(toast.error)).not.toHaveBeenCalled();
    });

    it('invalidates the project documents query once when every link succeeds', async () => {
      mockProjectService.addDocumentToProject.mockResolvedValue({} as never);

      await openWizardAndFinish();

      await waitFor(() => {
        expect(mockFetchProjectDocuments).toHaveBeenCalledWith('proj-1');
      });
      expect(invalidateQueries).toHaveBeenCalledOnce();
      expect(invalidateQueries).toHaveBeenCalledWith({
        queryKey: ['project', 'proj-1', 'documents'],
      });
    });

    it('invalidates the project documents query once when some links fail', async () => {
      mockProjectService.addDocumentToProject
        .mockResolvedValueOnce({} as never)
        .mockRejectedValueOnce(new Error('403 Forbidden'));

      await openWizardAndFinish();

      await waitFor(() => {
        expect(mockFetchProjectDocuments).toHaveBeenCalledWith('proj-1');
      });
      expect(invalidateQueries).toHaveBeenCalledOnce();
      expect(invalidateQueries).toHaveBeenCalledWith({
        queryKey: ['project', 'proj-1', 'documents'],
      });
    });

    it('does not invalidate the project documents query when every link fails', async () => {
      mockProjectService.addDocumentToProject.mockRejectedValue(
        new Error('403 Forbidden')
      );

      await openWizardAndFinish();

      await waitFor(() => {
        expect(mockFetchProjectDocuments).toHaveBeenCalledWith('proj-1');
      });
      expect(vi.mocked(toast.error)).toHaveBeenCalledWith(
        '2 of 2 documents could not be added to this project'
      );
      expect(invalidateQueries).not.toHaveBeenCalled();
    });
  });

  it.each(['resolve', 'reject'] as const)(
    'stops draft polling after account reset when A poll %s',
    async (outcome) => {
      mockProjectService.generateDraft.mockResolvedValue({
        task_id: 'A-task',
      } as never);
      let resolve!: (value: never) => void;
      let reject!: (error: Error) => void;
      mockProjectService.getGenerationStatus.mockReturnValueOnce(
        new Promise((yes, no) => {
          resolve = yes;
          reject = no;
        })
      );
      render(<ProjectDetailPage />);
      fireEvent.click(await screen.findByRole('tab', { name: /drafts/i }));
      fireEvent.click(
        await screen.findByRole('button', { name: 'Draft Generator' })
      );
      await waitFor(() =>
        expect(mockProjectService.getGenerationStatus).toHaveBeenCalledOnce()
      );
      vi.useFakeTimers();
      try {
        act(() => {
          resetAccountSession();
        });
        await act(async () => {
          if (outcome === 'resolve') resolve({ status: 'running' } as never);
          else reject(new Error('A poll failed'));
          await vi.advanceTimersByTimeAsync(2500);
        });
        expect(mockProjectService.getGenerationStatus).toHaveBeenCalledOnce();
      } finally {
        vi.useRealTimers();
      }
    }
  );
});
