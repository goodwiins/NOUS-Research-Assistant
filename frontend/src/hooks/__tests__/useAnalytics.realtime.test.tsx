import { act, renderHook, waitFor } from '@testing-library/react';
import type { RenderHookResult } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Mock } from 'vitest';

import analyticsService from '@/services/analyticsService';
import { useAnalyticsStore } from '@/stores/analyticsStore';
import type { RAGTriadMetrics } from '@/types';
import { useRealTimeMetrics } from '../useAnalytics';

vi.mock('@/services/analyticsService', () => ({
  __esModule: true,
  default: {
    getRealTimeMetrics: vi.fn(),
  },
}));

vi.mock('@/utils/publicEndpoints', () => ({
  getPublicWebSocketOrigin: (): string => 'ws://analytics.test',
}));

const score = (value: number): RAGTriadMetrics['groundedness'] => ({
  score: value,
  confidence: 0.9,
  samples: 10,
});

const fetchedMetrics: RAGTriadMetrics = {
  context_relevance: score(0.8),
  answer_relevance: score(0.7),
  groundedness: score(0.9),
  overall_score: 0.8,
  timestamp: '2026-12-01T00:00:00Z',
};

const pushedMetrics: RAGTriadMetrics = {
  ...fetchedMetrics,
  overall_score: 0.6,
  timestamp: '2026-12-01T00:00:30Z',
};

/** Keys the analytics store held before Query became the only metrics cache. */
const REMOVED_STORE_KEYS = [
  'realTimeMetrics',
  'isRealTimeConnected',
  'performanceData',
  'setRealTimeMetrics',
  'setRealTimeConnection',
  'setPerformanceData',
];

/** Records every socket the hook opens so a test can drive it. */
class FakeWebSocket {
  static instances: FakeWebSocket[] = [];

  url: string;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  close = vi.fn();

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }
}

const expectNoRemovedStoreKeys = (): void => {
  const state = useAnalyticsStore.getState();
  for (const key of REMOVED_STORE_KEYS) {
    expect(state).not.toHaveProperty(key);
  }
};

const renderRealTimeMetrics = (
  queryClient: QueryClient
): RenderHookResult<ReturnType<typeof useRealTimeMetrics>, unknown> =>
  renderHook(() => useRealTimeMetrics(), {
    wrapper: ({ children }: { children: React.ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });

describe('useRealTimeMetrics', () => {
  let queryClient: QueryClient;

  beforeEach(() => {
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    (analyticsService.getRealTimeMetrics as Mock).mockResolvedValue({
      metrics: fetchedMetrics,
    });
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
  });

  afterEach(() => {
    queryClient.clear();
    vi.unstubAllGlobals();
  });

  it('returns the query result with the fetched metrics', async () => {
    const { result } = renderRealTimeMetrics(queryClient);

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(fetchedMetrics);
  });

  it('writes socket messages to the query cache and never to the store', async () => {
    const { result } = renderRealTimeMetrics(queryClient);
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(fetchedMetrics);
    expectNoRemovedStoreKeys();

    const [socket] = FakeWebSocket.instances;
    expect(socket.url).toBe('ws://analytics.test/analytics/metrics');

    act(() => {
      socket.onopen?.(new Event('open'));
      socket.onmessage?.(
        new MessageEvent('message', { data: JSON.stringify(pushedMetrics) })
      );
    });

    expect(queryClient.getQueryData(['real-time-metrics'])).toEqual({
      metrics: pushedMetrics,
    });
    await waitFor(() => expect(result.current.data).toEqual(pushedMetrics));
    expectNoRemovedStoreKeys();
  });

  it('pauses polling while the socket is open and resumes it on close', async () => {
    vi.useFakeTimers();
    try {
      renderRealTimeMetrics(queryClient);
      const fetchCount = (): number =>
        (analyticsService.getRealTimeMetrics as Mock).mock.calls.length;
      const advance = async (ms: number): Promise<void> => {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(ms);
        });
      };

      await advance(0);
      expect(fetchCount()).toBe(1);

      const [socket] = FakeWebSocket.instances;
      act(() => {
        socket.onopen?.(new Event('open'));
      });
      await advance(60_000);
      expect(fetchCount()).toBe(1);

      act(() => {
        socket.onclose?.(new CloseEvent('close'));
      });
      await advance(30_000);
      expect(fetchCount()).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('closes the socket on unmount', async () => {
    const { result, unmount } = renderRealTimeMetrics(queryClient);
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const [socket] = FakeWebSocket.instances;
    unmount();

    expect(socket.close).toHaveBeenCalledTimes(1);
  });
});
