/**
 * ArtifactPanel: renders the focused artifact beside the chat — header
 * actions (close, pin, rail toggle, full-page link) and per-kind bodies.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import React from 'react';
import { flushSync } from 'react-dom';
import { act, cleanup } from '@testing-library/react';
import { render, screen, waitFor } from '@/test/test-utils';
import * as DialogPrimitive from '@radix-ui/react-dialog';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog';

import { ArtifactPanel } from '../ArtifactPanel';
import {
  useArtifactPanelStore,
  type Artifact,
} from '@/store/artifactPanelStore';
import { documentService } from '@/services/documentService';
import { projectService } from '@/services/projectService';
import { useChatStore } from '@/store/chat-store';
import type { PdfAskHandler } from '@/types/pdf-chat';

const quoteFlow = vi.hoisted(() => ({
  ask: undefined as PdfAskHandler | undefined,
  setContext: vi.fn(),
  push: vi.fn(),
  stage: vi.fn(() => 'intent-token'),
}));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: quoteFlow.push }),
}));
vi.mock('@/lib/pdf/chat-intent', () => ({
  stagePdfQuoteIntent: (...args: unknown[]) => quoteFlow.stage(...args),
}));
vi.mock('@/components/chat/ChatRagContext', () => ({
  useChatRag: () => ({ setPdfContext: quoteFlow.setContext }),
}));

// GOO-781: the handoff card polls the chat's handoff. Unmocked, it went out
// through the real api-client, whose 1000 ms retry backoff outlived the file
// and ran after the test environment was torn down. "No handoff yet" is the
// real server's answer for a chat that has none.
vi.mock('@/hooks/chat/useThreadHandoff', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/chat/useThreadHandoff')>()),
  useThreadHandoff: () => ({ data: null, isError: false, refetch: vi.fn() }),
}));

vi.mock('@/services/documentService', () => ({
  documentService: {
    getDocument: vi.fn(),
  },
}));

vi.mock('@/services/projectService', () => ({
  projectService: {
    getNote: vi.fn(),
    getDraft: vi.fn(),
    getDraftCitations: vi.fn(),
  },
}));

// The inline viewer fetches blob URLs through the api client; its behavior is
// covered by its own extraction source. Stub it to isolate panel wiring.
vi.mock('@/components/documents/DocumentInlineViewer', () => ({
  DocumentInlineViewer: ({
    filename,
    onAskAboutPdf,
  }: {
    filename: string;
    onAskAboutPdf?: PdfAskHandler;
  }) => {
    quoteFlow.ask = onAskAboutPdf;
    return <div data-testid="inline-viewer">{filename}</div>;
  },
}));

const mockGetDocument = vi.mocked(documentService.getDocument);

const docArtifact: Artifact = {
  kind: 'document',
  id: 'doc-1',
  title: 'RLHF Survey',
};

function ArtifactWithRadixPalette(): React.ReactElement {
  const [open, setOpen] = React.useState(false);
  return (
    <>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogTrigger asChild>
          <button type="button">Open palette</button>
        </DialogTrigger>
        <DialogContent
          aria-label="Command palette"
          onEscapeKeyDown={() => {
            // Radix removes its portal during the Escape dispatch. This is
            // the ordering the panel's global listener must tolerate.
            flushSync(() => setOpen(false));
          }}
        >
          <DialogTitle>Command palette</DialogTitle>
          <DialogDescription>Search commands</DialogDescription>
          <DialogPrimitive.Close asChild>
            <button type="button">Close palette</button>
          </DialogPrimitive.Close>
        </DialogContent>
      </Dialog>
      <ArtifactPanel artifact={docArtifact} />
    </>
  );
}

describe('ArtifactPanel', () => {
  // GOO-781: a test that runs on fake timers unmounts and flushes them here,
  // while the environment is alive. Radix HoverCard calls its close handler
  // twice (pointerleave, then blur) and keeps only the second timer id, so
  // its unmount clears one timer and the other fired after teardown
  // ("window is not defined"). This hook runs before the setup file's
  // cleanup, so it unmounts first itself.
  afterEach(() => {
    if (!vi.isFakeTimers()) return;
    cleanup();
    act(() => {
      vi.runOnlyPendingTimers();
    });
    vi.useRealTimers();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    useChatStore.getState().reset();
    vi.mocked(projectService.getDraftCitations).mockResolvedValue({
      citations: [],
      total: 0,
    });
    act(() => {
      useArtifactPanelStore.setState({
        artifact: docArtifact,
        isOpen: true,
        pinned: false,
      });
    });
    // The API client resolves to the raw response body — no { data } wrapper.
    mockGetDocument.mockResolvedValue({
      id: 'doc-1',
      user_id: 'u1',
      organization_id: 'org1',
      title: 'RLHF Survey',
      filename: 'rlhf-survey.pdf',
      file_type: 'pdf',
      processing_status: 'indexed',
      metadata: {},
    } as Awaited<ReturnType<typeof documentService.getDocument>>);
  });

  it('renders a document artifact through the inline viewer', async () => {
    render(<ArtifactPanel artifact={docArtifact} />);

    expect(
      screen.getByRole('region', { name: 'Artifact viewer' })
    ).toBeInTheDocument();
    expect(screen.getByText('RLHF Survey')).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId('inline-viewer')).toHaveTextContent(
        'rlhf-survey.pdf'
      )
    );
    expect(mockGetDocument).toHaveBeenCalledWith('doc-1');
  });

  it.each([undefined, [0, 4]])(
    'keeps quote origin separate from explicit scope %s',
    async (range) => {
      render(<ArtifactPanel artifact={docArtifact} />);
      await screen.findByTestId('inline-viewer');
      act(() => {
        quoteFlow.ask?.(range, '> selected', [1, 1]);
      });
      expect(quoteFlow.setContext).toHaveBeenCalledExactlyOnceWith({
        documentId: 'doc-1',
        title: 'RLHF Survey',
        selectionQuote: '> selected',
        selectionQuoteRange: [1, 1],
        ...(range ? { selectionPageRange: range } : {}),
      });
    }
  );

  it.each([false, true])(
    'starts a new chat when Ask targets another or a linear document (branch=%s)',
    async (branching) => {
      useChatStore.setState({
        currentThreadId: 'existing',
        messagePagination: {
          existing: {
            hasMore: false,
            loadingOlder: false,
            loadedCount: 2,
            message_branching: branching,
            branch_document_id: branching ? 'other-pdf' : null,
            selected_message_id: 'old-answer',
          },
        },
      });
      render(<ArtifactPanel artifact={docArtifact} />);
      await screen.findByTestId('inline-viewer');
      act(() => {
        quoteFlow.ask?.(undefined, '> Selected', [1, 1]);
      });
      expect(quoteFlow.setContext).not.toHaveBeenCalled();
      expect(useChatStore.getState().currentThreadId).toBeNull();
      expect(quoteFlow.push).toHaveBeenCalledWith(
        '/chat?new=1&pdfDocumentId=doc-1&pdfQuoteIntent=intent-token&pdfQuoteStartIndex=1&pdfQuoteEndIndex=1'
      );
    }
  );

  it('shows an error state when the document fetch fails', async () => {
    mockGetDocument.mockRejectedValue(new Error('403'));
    render(<ArtifactPanel artifact={docArtifact} />);

    await waitFor(() => expect(screen.getByRole('alert')).toBeInTheDocument());
    expect(screen.getByText("Couldn't load this document")).toBeInTheDocument();
  });

  it('links to the full document page', () => {
    render(<ArtifactPanel artifact={docArtifact} />);
    expect(
      screen.getByRole('link', { name: 'Open full page' })
    ).toHaveAttribute('href', '/documents/doc-1');
  });

  it('close button hides the panel but keeps the artifact', async () => {
    const { user } = render(<ArtifactPanel artifact={docArtifact} />);
    const close = screen.getByRole('button', {
      name: 'Close artifact panel',
    });
    expect(close).toHaveClass('h-11', 'w-11');
    await user.click(close);
    const s = useArtifactPanelStore.getState();
    expect(s.isOpen).toBe(false);
    expect(s.artifact).toEqual(docArtifact);
  });

  it('Escape closes the panel without focus inside it', async () => {
    const { user } = render(<ArtifactPanel artifact={docArtifact} />);
    // Focus stays where it was (the composer, in the app) — the panel never
    // grabs it, so a handler scoped to the <aside> would never fire.
    await user.keyboard('{Escape}');
    expect(useArtifactPanelStore.getState().isOpen).toBe(false);
  });

  it('leaves Escape to an overlay stacked above the panel', async () => {
    const overlay = document.createElement('div');
    overlay.setAttribute('data-dismissable-overlay', '');
    document.body.appendChild(overlay);
    try {
      const { user } = render(<ArtifactPanel artifact={docArtifact} />);
      await user.keyboard('{Escape}');
      expect(useArtifactPanelStore.getState().isOpen).toBe(true);
    } finally {
      overlay.remove();
    }
  });

  it('keeps the artifact open when a Radix palette consumes Escape', async () => {
    const { user } = render(<ArtifactWithRadixPalette />);
    await user.click(screen.getByRole('button', { name: 'Open palette' }));
    expect(
      screen.getByRole('dialog', { name: 'Command palette' })
    ).toBeInTheDocument();

    const palette = screen.getByRole('dialog', { name: 'Command palette' });
    const escape = new KeyboardEvent('keydown', {
      key: 'Escape',
      bubbles: true,
      cancelable: true,
    });
    // Radix's DismissableLayer normally calls preventDefault after dismissing
    // the dialog. Keep that call observable while leaving defaultPrevented
    // false so this regression isolates the original composed event path.
    const preventDefault = vi.fn();
    Object.defineProperty(escape, 'preventDefault', {
      configurable: true,
      value: preventDefault,
    });
    act(() => {
      palette.dispatchEvent(escape);
    });

    await waitFor(() =>
      expect(
        screen.queryByRole('dialog', { name: 'Command palette' })
      ).not.toBeInTheDocument()
    );
    expect(escape.defaultPrevented).toBe(false);
    expect(preventDefault).toHaveBeenCalled();
    expect(useArtifactPanelStore.getState().isOpen).toBe(true);
  });

  it('pin button toggles the pinned flag with aria-pressed', async () => {
    const { user } = render(<ArtifactPanel artifact={docArtifact} />);
    const pin = screen.getByRole('button', { name: 'Pin this artifact' });
    expect(pin).toHaveAttribute('aria-pressed', 'false');
    await user.click(pin);
    expect(useArtifactPanelStore.getState().pinned).toBe(true);
  });

  it('rail toggle renders only when a handler is provided and fires it', async () => {
    const onToggleRail = vi.fn();
    const { user, rerender } = render(
      <ArtifactPanel artifact={docArtifact} onToggleRail={onToggleRail} />
    );
    await user.click(screen.getByRole('button', { name: 'Show context rail' }));
    expect(onToggleRail).toHaveBeenCalledTimes(1);

    rerender(<ArtifactPanel artifact={docArtifact} />);
    expect(
      screen.queryByRole('button', { name: /context rail/i })
    ).not.toBeInTheDocument();
  });

  it('renders citations and re-focuses the panel on a cited document open', async () => {
    const citations = [
      {
        title: 'Paper A',
        documentId: 'doc-9',
        score: 0.9,
        content: 'passage',
      },
    ] as never[];
    const artifact: Artifact = {
      kind: 'citations',
      citations,
      activeCitationId: 'doc-9',
      traceId: 'trace-1',
    };
    act(() => {
      useArtifactPanelStore.setState({ artifact, isOpen: true });
    });
    const { user } = render(<ArtifactPanel artifact={artifact} />);

    expect(screen.getByText('Paper A')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /open document/i }));

    expect(useArtifactPanelStore.getState().artifact).toEqual({
      kind: 'document',
      id: 'doc-9',
      title: 'Paper A',
    });
  });

  it('titles a set of retrieved-only sources "Retrieved, not cited", not "Sources"', () => {
    const artifact: Artifact = {
      kind: 'citations',
      citations: [
        {
          title: 'EJ1172284',
          documentId: 'doc-3',
          score: 172,
          content: 'passage',
          retrievedOnly: true,
        },
      ],
    };
    render(<ArtifactPanel artifact={artifact} />);

    expect(
      screen.getByRole('heading', { name: 'Retrieved, not cited' })
    ).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Sources' })).toBeNull();
    expect(
      screen.getByText('Retrieved for this answer, not cited in it')
    ).toBeInTheDocument();
    expect(screen.queryByText('Grounded in your sources')).toBeNull();
    // The kind label beside the title must not call them sources either.
    expect(screen.queryByText('Sources')).toBeNull();
    expect(screen.getByText('Retrieved')).toBeInTheDocument();
  });

  it('keeps the "Sources" title for cited sources', () => {
    const artifact: Artifact = {
      kind: 'citations',
      citations: [
        { title: 'Paper A', documentId: 'doc-9', score: 0.9, content: 'p' },
      ],
    };
    render(<ArtifactPanel artifact={artifact} />);

    expect(
      screen.getByRole('heading', { name: 'Sources' })
    ).toBeInTheDocument();
    expect(screen.getByText('Grounded in your sources')).toBeInTheDocument();
  });

  it('cite dispatches the append-mode populate-chat-input bridge event', async () => {
    const citations = [
      { title: 'Paper A', documentId: 'doc-9', score: 0.9, content: 'p' },
    ] as never[];
    const artifact: Artifact = { kind: 'citations', citations };
    const listener = vi.fn();
    window.addEventListener('populate-chat-input', listener);
    try {
      const { user } = render(<ArtifactPanel artifact={artifact} />);
      await user.click(screen.getByRole('button', { name: 'Cite' }));
      expect(listener).toHaveBeenCalledTimes(1);
      expect((listener.mock.calls[0][0] as CustomEvent).detail).toEqual({
        text: '"Paper A"',
        mode: 'append',
      });
    } finally {
      window.removeEventListener('populate-chat-input', listener);
    }
  });

  it('renders a note artifact as markdown', async () => {
    vi.mocked(projectService.getNote).mockResolvedValue({
      id: 'note-1',
      project_id: 'proj-1',
      title: 'Reading notes',
      content: '# Heading\n\nBody text.',
      is_pinned: false,
      created_at: '2026-08-11',
      updated_at: '2026-08-11',
    });
    const artifact: Artifact = {
      kind: 'note',
      projectId: 'proj-1',
      id: 'note-1',
      title: 'Reading notes',
    };
    render(<ArtifactPanel artifact={artifact} />);

    await waitFor(() =>
      expect(screen.getByText('Body text.')).toBeInTheDocument()
    );
    expect(projectService.getNote).toHaveBeenCalledWith('proj-1', 'note-1');
  });

  it('renders a draft artifact with version metadata', async () => {
    vi.mocked(projectService.getDraft).mockResolvedValue({
      id: 'draft-1',
      project_id: 'proj-1',
      version: 3,
      title: 'Survey draft',
      content: 'Draft body.',
      themes: [],
      word_count: 1200,
      citation_count: 14,
      is_current: true,
      created_at: '2026-08-11',
    });
    const artifact: Artifact = {
      kind: 'draft',
      projectId: 'proj-1',
      id: 'draft-1',
      title: 'Survey draft',
    };
    render(<ArtifactPanel artifact={artifact} />);

    await waitFor(() =>
      expect(screen.getByText('Draft body.')).toBeInTheDocument()
    );
    expect(screen.getByText(/v3/)).toBeInTheDocument();
    expect(screen.getByText('1200 words')).toBeInTheDocument();
    expect(screen.getByText('14 citations')).toBeInTheDocument();
  });

  it('opens the document referenced by a draft [Doc N] citation', async () => {
    // Hovering and clicking the citation starts HoverCard timers; see the
    // afterEach above.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(projectService.getDraft).mockResolvedValue({
      id: 'draft-1',
      project_id: 'proj-1',
      version: 4,
      title: 'Transformer survey',
      content: 'Deep transitions increase representational depth [Doc 6].',
      themes: [],
      word_count: 8,
      citation_count: 6,
      is_current: true,
      created_at: '2026-09-15',
    });
    vi.mocked(projectService.getDraftCitations).mockResolvedValue({
      citations: [
        {
          id: 'draft-citation-6',
          citation_index: 6,
          document_id: 'doc-6',
          snippet: 'Deep transition architectures',
          context: 'Representational depth between sequential states.',
        },
      ],
      total: 1,
    });
    const artifact: Artifact = {
      kind: 'draft',
      projectId: 'proj-1',
      id: 'draft-1',
      title: 'Transformer survey',
    };
    const { user } = render(<ArtifactPanel artifact={artifact} />);

    const citation = await screen.findByRole('button', {
      name: 'Source 6: Document 6',
    });
    await user.click(citation);

    expect(projectService.getDraftCitations).toHaveBeenCalledWith(
      'proj-1',
      'draft-1'
    );
    expect(useArtifactPanelStore.getState().artifact).toEqual({
      kind: 'document',
      id: 'doc-6',
      title: 'Document 6',
    });
  });

  it('shows an error state when a note fetch fails', async () => {
    vi.mocked(projectService.getNote).mockRejectedValue(new Error('404'));
    const artifact: Artifact = {
      kind: 'note',
      projectId: 'proj-1',
      id: 'note-x',
      title: 'Missing note',
    };
    render(<ArtifactPanel artifact={artifact} />);

    await waitFor(() => expect(screen.getByRole('alert')).toBeInTheDocument());
    expect(screen.getByText("Couldn't load this note")).toBeInTheDocument();
  });

  it('traps Tab inside the panel in sheet mode', async () => {
    // Below md the panel is a modal bottom sheet, so Tab must not walk the
    // obscured composer behind it.
    const realMatchMedia = window.matchMedia;
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      configurable: true,
      value: (query: string) => ({
        matches: query.includes('max-width'),
        media: query,
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => false,
      }),
    });
    try {
      const { user } = render(<ArtifactPanel artifact={docArtifact} />);
      const sheet = screen.getByRole('dialog', { name: 'Artifact viewer' });
      const focusables = Array.from(
        sheet.querySelectorAll<HTMLElement>(
          'a[href],button:not([disabled]),input,textarea,select,[tabindex]:not([tabindex="-1"])'
        )
      );
      expect(focusables.length).toBeGreaterThan(1);
      const first = focusables[0];
      const last = focusables[focusables.length - 1];

      last.focus();
      await user.tab();
      expect(document.activeElement).toBe(first);

      first.focus();
      await user.tab({ shift: true });
      expect(document.activeElement).toBe(last);
    } finally {
      Object.defineProperty(window, 'matchMedia', {
        writable: true,
        configurable: true,
        value: realMatchMedia,
      });
    }
  });

  it('renders an external artifact as an outbound link card', () => {
    const external: Artifact = {
      kind: 'external',
      id: '2310.08419',
      title: 'PAIR: Jailbreaking in Twenty Queries',
    };
    render(<ArtifactPanel artifact={external} />);

    // Title renders in both the header and the link card.
    expect(
      screen.getAllByText('PAIR: Jailbreaking in Twenty Queries').length
    ).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole('link', { name: /open source/i })).toHaveAttribute(
      'href',
      'https://arxiv.org/abs/2310.08419'
    );
    expect(mockGetDocument).not.toHaveBeenCalled();
  });
});
