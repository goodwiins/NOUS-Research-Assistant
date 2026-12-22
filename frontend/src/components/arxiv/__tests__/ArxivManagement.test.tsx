import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { Mocked } from 'vitest';
import ArxivManagement from '@/components/arxiv/ArxivManagement';
import { api } from '@/services/api-client';
import { expectNoA11yViolations } from '@/test/a11y';
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';

let mockAuthStoreState = {
  isAuthenticated: true,
  isLoading: false,
};

vi.mock('@/services/api-client', () => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
    postWithLongTimeout: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
    upload: vi.fn(),
  },
}));

vi.mock('@/store/authStore', () => ({
  useAuthStore: (selector: (state: typeof mockAuthStoreState) => unknown) =>
    selector(mockAuthStoreState),
}));

vi.mock('framer-motion', () => {
  const MotionDiv = ({ children, ...props }: any) => {
    const { initial, animate, exit, transition, layoutId, ...domProps } = props;
    void initial;
    void animate;
    void exit;
    void transition;
    void layoutId;
    return <div {...domProps}>{children}</div>;
  };

  const MotionSection = ({ children, ...props }: any) => {
    const { initial, animate, exit, transition, layoutId, ...domProps } = props;
    void initial;
    void animate;
    void exit;
    void transition;
    void layoutId;
    return <section {...domProps}>{children}</section>;
  };

  return {
    motion: { div: MotionDiv, section: MotionSection },
    m: { div: MotionDiv, section: MotionSection },
    AnimatePresence: ({ children }: any) => <>{children}</>,
    // ArxivManagement calls useReducedMotion() to decide whether to animate
    useReducedMotion: () => false,
  };
});

const mockApi = api as Mocked<typeof api>;

const statsResponse = {
  status: 'success',
  timestamp: '2026-01-01T00:00:00Z',
  statistics: {
    total_papers_tracked: 149,
    active_papers: 96,
    deleted_papers: 53,
    categories_tracked: 38,
    top_categories: [
      ['cs.AI', 44],
      ['cs.LG', 41],
    ],
    recent_changes_week: {},
  },
};

describe('ArxivManagement', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockAuthStoreState = {
      isAuthenticated: true,
      isLoading: false,
    };
    mockApi.get.mockResolvedValue(statsResponse as never);
  });

  it('searches, selects, and queues ingestion from the ingest tab', async () => {
    const searchResult = [
      {
        id: '1706.03762',
        title: 'Attention Is All You Need',
        authors: ['Ashish Vaswani'],
        abstract: 'Transformer architecture paper.',
        published: '2017-06-12T00:00:00Z',
        updated: '2017-06-12T00:00:00Z',
        categories: ['cs.CL', 'cs.LG'],
      },
    ];

    mockApi.postWithLongTimeout.mockImplementation(async (url: string) => {
      if (url === '/arxiv/search') {
        return searchResult as never;
      }

      if (url === '/arxiv/ingest') {
        return {
          message: 'ArXiv paper ingestion started',
          paper_count: 1,
          status: 'processing',
        } as never;
      }

      throw new Error(`Unexpected endpoint: ${url}`);
    });

    render(<ArxivManagement />);

    fireEvent.click(screen.getByRole('tab', { name: 'Search & import' }));

    fireEvent.change(screen.getByLabelText('Search query'), {
      target: { value: 'transformer' },
    });

    fireEvent.click(screen.getByRole('button', { name: 'Search Papers' }));

    await waitFor(() => {
      expect(mockApi.postWithLongTimeout).toHaveBeenCalledWith(
        '/arxiv/search',
        expect.objectContaining({
          query: 'transformer',
          max_results: 50,
        })
      );
    });

    const resultTitle = await screen.findByText('Attention Is All You Need');
    fireEvent.click(resultTitle);

    const queueButton = screen.getByRole('button', { name: 'Import selected' });
    expect(queueButton).toBeEnabled();

    fireEvent.click(queueButton);

    await waitFor(() => {
      expect(mockApi.postWithLongTimeout).toHaveBeenCalledWith(
        '/arxiv/ingest',
        expect.objectContaining({
          paper_ids: ['1706.03762'],
          download_pdfs: false,
          extract_content: true,
        })
      );
    });

    const successMessages = await screen.findAllByText(
      '1 papers queued for background ingestion.'
    );
    expect(successMessages.length).toBeGreaterThan(0);
  });

  it('allows searching without category filters', async () => {
    mockApi.postWithLongTimeout.mockResolvedValue([] as never);

    render(<ArxivManagement />);

    fireEvent.click(screen.getByRole('tab', { name: 'Search & import' }));

    fireEvent.click(
      screen.getByRole('switch', { name: /Filter by selected categories/i })
    );

    fireEvent.change(screen.getByLabelText('Search query'), {
      target: { value: 'graph neural networks' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Search Papers' }));

    await waitFor(() => {
      expect(mockApi.postWithLongTimeout).toHaveBeenCalledWith(
        '/arxiv/search',
        expect.objectContaining({
          query: 'graph neural networks',
          categories: null,
        })
      );
    });
  });

  it('defaults guests into public search mode and keeps ingestion locked', async () => {
    const searchResult = [
      {
        id: '1706.03762',
        title: 'Attention Is All You Need',
        authors: ['Ashish Vaswani'],
        abstract: 'Transformer architecture paper.',
        published: '2017-06-12T00:00:00Z',
        updated: '2017-06-12T00:00:00Z',
        categories: ['cs.CL', 'cs.LG'],
      },
    ];

    mockAuthStoreState = {
      isAuthenticated: false,
      isLoading: false,
    };
    mockApi.postWithLongTimeout.mockResolvedValue(searchResult as never);

    render(<ArxivManagement />);

    await waitFor(() => {
      expect(
        screen.getByRole('tab', { name: 'Search & import' })
      ).toHaveAttribute('aria-selected', 'true');
    });

    expect(
      screen.getByText(/public search and statistics are available now/i)
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Search query'), {
      target: { value: 'transformer interpretability' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Search Papers' }));

    expect(
      await screen.findByText('Attention Is All You Need')
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: 'Import selected' })
    ).toBeDisabled();
    expect(
      screen.getByRole('link', { name: /sign in to import papers/i })
    ).toBeInTheDocument();
  });

  it('replaces raw tracking transport errors with retry guidance', async () => {
    mockApi.postWithLongTimeout.mockRejectedValue(
      new Error('Request failed with status code 500')
    );

    render(<ArxivManagement />);

    fireEvent.click(screen.getByRole('tab', { name: 'New papers' }));
    fireEvent.click(
      screen.getByRole('button', { name: 'Check for new papers' })
    );

    const errorMessages = await screen.findAllByText(
      'ArXiv scan failed because the upstream arXiv service is temporarily unavailable or rate limiting requests. Retry in about a minute or scan fewer categories.'
    );

    expect(errorMessages.length).toBeGreaterThan(0);
  });

  it('extracts features from paper IDs in the extract tab', async () => {
    mockApi.postWithLongTimeout.mockImplementation(async (url: string) => {
      if (url === '/arxiv/extraction/extract-features') {
        return {
          status: 'success',
          message: 'Extraction complete',
          processed_count: 2,
          results: [
            {
              paper_id: '1706.03762',
              title: 'Attention Is All You Need',
              extraction_status: 'completed',
              features: {
                topics: ['transformers', 'sequence modeling'],
                keyphrases: ['self-attention', 'encoder-decoder'],
              },
            },
            {
              paper_id: '1810.04805',
              title: 'BERT: Pre-training of Deep Bidirectional Transformers',
              extraction_status: 'completed',
              features: {
                topics: ['language modeling'],
                keyphrases: ['masked language model'],
              },
            },
          ],
        } as never;
      }

      throw new Error(`Unexpected endpoint: ${url}`);
    });

    render(<ArxivManagement />);

    fireEvent.click(screen.getByRole('tab', { name: 'Extract' }));

    fireEvent.change(
      screen.getByLabelText('Paper IDs (one per line or comma-separated)'),
      {
        target: { value: '1706.03762,\n1810.04805' },
      }
    );

    fireEvent.click(screen.getByRole('button', { name: 'Extract Features' }));

    await waitFor(() => {
      expect(mockApi.postWithLongTimeout).toHaveBeenCalledWith(
        '/arxiv/extraction/extract-features',
        expect.objectContaining({
          paper_ids: ['1706.03762', '1810.04805'],
          extract_entities: true,
          extract_topics: true,
          extract_keyphrases: true,
          extract_citations: true,
          extract_summaries: true,
          update_knowledge_graph: true,
        })
      );
    });

    expect(
      await screen.findByText('Attention Is All You Need')
    ).toBeInTheDocument();
    expect(
      await screen.findByText(
        'BERT: Pre-training of Deep Bidirectional Transformers'
      )
    ).toBeInTheDocument();

    // Successful features render their VALUES, not just their names.
    expect(
      await screen.findByText(/transformers, sequence modeling/)
    ).toBeInTheDocument();
  });

  it('surfaces per-feature errors and the partial status for a partial extraction', async () => {
    mockApi.postWithLongTimeout.mockImplementation(async (url: string) => {
      if (url === '/arxiv/extraction/extract-features') {
        return {
          status: 'success',
          message: 'Extraction partially complete',
          processed_count: 1,
          results: [
            {
              paper_id: '1706.03762',
              title: 'Attention Is All You Need',
              extraction_status: 'partial',
              features: {
                topics: ['transformers'],
                citations: { error: 'Citation parsing unavailable' },
              },
            },
          ],
        } as never;
      }

      throw new Error(`Unexpected endpoint: ${url}`);
    });

    render(<ArxivManagement />);

    fireEvent.click(screen.getByRole('tab', { name: 'Extract' }));
    fireEvent.change(
      screen.getByLabelText('Paper IDs (one per line or comma-separated)'),
      { target: { value: '1706.03762' } }
    );
    fireEvent.click(screen.getByRole('button', { name: 'Extract Features' }));

    // The per-paper status badge shows "partial", and the failed feature's
    // error is rendered instead of being silently dropped.
    expect(await screen.findByText('partial')).toBeInTheDocument();
    expect(
      await screen.findByText('Citation parsing unavailable')
    ).toBeInTheDocument();
  });

  it('normalizes extraction IDs from urls and prefixes before request', async () => {
    mockApi.postWithLongTimeout.mockResolvedValue({
      status: 'success',
      message: 'Extraction complete',
      processed_count: 2,
      results: [],
    } as never);

    render(<ArxivManagement />);

    fireEvent.click(screen.getByRole('tab', { name: 'Extract' }));
    fireEvent.change(
      screen.getByLabelText('Paper IDs (one per line or comma-separated)'),
      {
        target: {
          value:
            'https://arxiv.org/abs/1706.03762 arXiv:1706.03762,1810.04805v2',
        },
      }
    );

    fireEvent.click(screen.getByRole('button', { name: 'Extract Features' }));

    await waitFor(() => {
      expect(mockApi.postWithLongTimeout).toHaveBeenCalledWith(
        '/arxiv/extraction/extract-features',
        expect.objectContaining({
          paper_ids: ['1706.03762', '1810.04805v2'],
        })
      );
    });
  });

  it('moves aria-selected with ArrowRight / Home / End keyboard navigation', async () => {
    render(<ArxivManagement />);

    // Default active tab is "Search & import" (index 0)
    const ingestTab = screen.getByRole('tab', { name: 'Search & import' });
    const extractTab = screen.getByRole('tab', { name: 'Extract' });
    const trackingTab = screen.getByRole('tab', { name: 'New papers' });
    const statsTab = screen.getByRole('tab', { name: 'Statistics' });

    // Confirm initial selection
    await waitFor(() => {
      expect(ingestTab).toHaveAttribute('aria-selected', 'true');
    });

    // ArrowRight from index 0 → index 1 (Extract)
    fireEvent.keyDown(ingestTab, { key: 'ArrowRight' });
    expect(extractTab).toHaveAttribute('aria-selected', 'true');
    expect(ingestTab).toHaveAttribute('aria-selected', 'false');

    // Home from any position → index 0 (Search & import)
    fireEvent.keyDown(extractTab, { key: 'Home' });
    expect(ingestTab).toHaveAttribute('aria-selected', 'true');
    expect(extractTab).toHaveAttribute('aria-selected', 'false');
    expect(trackingTab).toHaveAttribute('aria-selected', 'false');
    expect(statsTab).toHaveAttribute('aria-selected', 'false');

    // End → index 3 (Statistics)
    fireEvent.keyDown(ingestTab, { key: 'End' });
    expect(statsTab).toHaveAttribute('aria-selected', 'true');
    expect(ingestTab).toHaveAttribute('aria-selected', 'false');
  });

  it('loads statistics on mount and shows them on the Statistics tab', async () => {
    render(<ArxivManagement />);

    fireEvent.click(screen.getByRole('tab', { name: 'Statistics' }));

    expect(await screen.findByText('149')).toBeInTheDocument();
    expect(mockApi.get).toHaveBeenCalledTimes(1);
    expect(mockApi.get).toHaveBeenCalledWith('/arxiv/tracking/stats');
    expect(screen.getByRole('button', { name: 'Refresh' })).toBeEnabled();
  });

  it('shows the stats error when the mount load fails', async () => {
    const consoleError = vi
      .spyOn(console, 'error')
      .mockImplementation(() => {});
    mockApi.get.mockRejectedValueOnce(new Error('Stats backend down'));

    render(<ArxivManagement />);

    fireEvent.click(screen.getByRole('tab', { name: 'Statistics' }));

    expect(
      await screen.findByText(/Could not refresh statistics\. Stats backend down/)
    ).toBeInTheDocument();
    expect(
      screen.getByText('Statistics are unavailable right now.')
    ).toBeInTheDocument();
    // The mount load gives no status-line feedback.
    expect(
      screen.queryByText('Tracking metrics refreshed.')
    ).not.toBeInTheDocument();
    consoleError.mockRestore();
  });

  it('refreshes statistics and reports success', async () => {
    render(<ArxivManagement />);

    fireEvent.click(screen.getByRole('tab', { name: 'Statistics' }));
    expect(await screen.findByText('149')).toBeInTheDocument();

    mockApi.get.mockResolvedValueOnce({
      ...statsResponse,
      statistics: { ...statsResponse.statistics, total_papers_tracked: 151 },
    } as never);
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));

    expect(await screen.findByText('151')).toBeInTheDocument();
    expect(
      await screen.findByText('Tracking metrics refreshed.')
    ).toBeInTheDocument();
    expect(mockApi.get).toHaveBeenCalledTimes(2);
  });

  it('keeps the last statistics and reports the error when Refresh fails', async () => {
    const consoleError = vi
      .spyOn(console, 'error')
      .mockImplementation(() => {});
    render(<ArxivManagement />);

    fireEvent.click(screen.getByRole('tab', { name: 'Statistics' }));
    expect(await screen.findByText('149')).toBeInTheDocument();

    mockApi.get.mockRejectedValueOnce(new Error('Refresh exploded'));
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));

    expect(
      await screen.findByText(/Could not refresh statistics\. Refresh exploded/)
    ).toBeInTheDocument();
    // The status line shows the same error, without its ERROR: prefix.
    const statusErrors = await screen.findAllByText('Refresh exploded');
    expect(statusErrors.length).toBeGreaterThan(0);
    expect(screen.getByText('149')).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Refresh' })).toBeEnabled();
    });
    consoleError.mockRestore();
  });

  it('has no accessibility violations on initial render', async () => {
    // Known axe issues in this component (TODO: fix upstream):
    // - scrollable-region-focusable: the overflow-x-auto tablist wrapper is not itself
    //   focusable; the tabs inside it are, so this is a false positive in jsdom.
    const { container } = render(<ArxivManagement />);

    // Wait for the async stats fetch to settle so the DOM is stable
    await waitFor(() => {
      expect(mockApi.get).toHaveBeenCalledWith('/arxiv/tracking/stats');
    });

    await expectNoA11yViolations(container, {
      rules: {
        // TODO: the overflow-x-auto wrapper around the tablist triggers
        // scrollable-region-focusable in jsdom; the tabs themselves are
        // keyboard-accessible, so disable until the wrapper gains tabIndex.
        'scrollable-region-focusable': { enabled: false },
      },
    });
  });
});
