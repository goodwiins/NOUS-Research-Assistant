import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

type TestGlobal = typeof globalThis & { __TEST_BROWSER_ORIGIN__?: string };

const originalOrigin = (globalThis as TestGlobal).__TEST_BROWSER_ORIGIN__;

describe('default API callers use public endpoint policy', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    vi.stubEnv('NEXT_PUBLIC_API_BASE_URL', 'http://localhost:8000/api/v1');
    vi.stubEnv('NEXT_PUBLIC_WS_URL', 'ws://localhost:8000');
    vi.stubEnv('NEXT_PUBLIC_WEBSOCKET_URL', '');
    (globalThis as TestGlobal).__TEST_BROWSER_ORIGIN__ =
      'https://dev-app.example';
    vi.doMock('@/lib/supabase/client', () => ({
      createClient: () => ({
        auth: {
          getSession: vi.fn().mockResolvedValue({
            data: { session: { access_token: 'test-session' } },
          }),
        },
      }),
    }));
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.doUnmock('@/lib/supabase/client');
    vi.useRealTimers();
    (globalThis as TestGlobal).__TEST_BROWSER_ORIGIN__ = originalOrigin;
  });

  it('routes authenticated profile requests to the deployed API despite baked local config', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({ id: 'test-user' }),
    });
    vi.stubGlobal('fetch', fetchMock);
    const { APIClient } = await import('../api-client');

    await new APIClient().get('/auth/me');

    expect(fetchMock).toHaveBeenCalledWith(
      'https://dev-api.example/api/v1/auth/me',
      expect.objectContaining({
        headers: expect.objectContaining({
          Authorization: 'Bearer test-session',
        }),
      })
    );
  });

  it('routes the real analytics service through the same configured API', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({ success: true, data: [] }),
    });
    vi.stubGlobal('fetch', fetchMock);
    const { MetricsApiService } = await import('../analytics/analyticsApi');

    expect(await new MetricsApiService().getMetrics()).toEqual([]);
    expect(fetchMock).toHaveBeenCalledWith(
      'https://dev-api.example/api/v1/analytics/metrics',
      expect.objectContaining({
        headers: expect.objectContaining({
          Authorization: 'Bearer test-session',
        }),
      })
    );
  });

  it('makes the analytics factory exports available as actual local bindings', async () => {
    const { analyticsServiceFactory, getServiceStatus } =
      await import('../analytics');
    expect(analyticsServiceFactory.getMetricsApi()).toBeDefined();
    expect(getServiceStatus().api.baseUrl).toBe('https://dev-api.example');
  });

  it('reports service status without reading a localStorage auth token', async () => {
    // GOO-569: nothing writes `authToken` (auth is the Supabase cookie
    // session), so the old `authenticated` flag was always false.
    const { getServiceStatus } = await import('../analytics');
    const getItem = vi.spyOn(Storage.prototype, 'getItem');
    const status = getServiceStatus();
    expect(status.api).not.toHaveProperty('authenticated');
    expect(getItem).not.toHaveBeenCalledWith('authToken');
  });

  it('initializes every analytics service without persisting the supplied token', async () => {
    const services = await import('../analytics');
    localStorage.removeItem('authToken');
    const initialized = services.initializeAnalyticsServices({
      authToken: 'never-persist-this-token',
    });
    expect(initialized).toEqual({
      metrics: services.metricsApi,
      graph: services.graphApi,
      dashboard: services.dashboardApi,
      reports: services.reportApi,
      alerts: services.alertApi,
      export: services.exportApi,
    });
    expect(services.initializeAnalyticsServices()).toEqual(initialized);
    expect(localStorage.getItem('authToken')).toBeNull();
    services.analyticsServiceFactory.reset();
    expect(services.analyticsServiceFactory.getMetricsApi()).toBe(
      services.metricsApi
    );
  });

  const reads: Array<{
    name: string;
    path: string;
    query?: Record<string, string>;
    request: (services: typeof import('../analytics')) => Promise<unknown>;
  }> = [
    {
      name: 'metric detail',
      path: '/metrics/metric-1',
      request: (s) => s.metricsApi.getMetric('metric-1'),
    },
    {
      name: 'metric time series',
      path: '/metrics/metric-1/timeseries',
      query: {
        granularity: 'hour',
        timeRange: JSON.stringify({ start: '2026-10-01', end: '2026-10-16' }),
      },
      request: (s) =>
        s.metricsApi.getTimeSeriesData(
          'metric-1',
          { start: '2026-10-01', end: '2026-10-16' },
          'hour'
        ),
    },
    {
      name: 'metric aggregation',
      path: '/metrics/aggregate',
      query: {
        metricIds: JSON.stringify(['one', 'two']),
        aggregation: 'average',
      },
      request: (s) =>
        s.metricsApi.getAggregatedMetrics(['one', 'two'], 'average'),
    },
    {
      name: 'filtered graph',
      path: '/graph',
      query: {
        nodeTypes: JSON.stringify(['paper']),
        searchQuery: 'clinical RAG',
      },
      request: (s) =>
        s.graphApi.getGraphData({
          nodeTypes: ['paper'],
          searchQuery: 'clinical RAG',
        }),
    },
    {
      name: 'graph node',
      path: '/graph/nodes/node-1',
      request: (s) => s.graphApi.getNode('node-1'),
    },
    {
      name: 'graph neighbors',
      path: '/graph/nodes/node-1/neighbors',
      query: { depth: '2' },
      request: (s) => s.graphApi.getNodeNeighbors('node-1', 2),
    },
    {
      name: 'graph path',
      path: '/graph/shortest-path',
      query: { source: 'one', target: 'two' },
      request: (s) => s.graphApi.findShortestPath('one', 'two'),
    },
    {
      name: 'dashboards',
      path: '/dashboards',
      request: (s) => s.dashboardApi.getDashboards(),
    },
    {
      name: 'dashboard detail',
      path: '/dashboards/dashboard-1',
      request: (s) => s.dashboardApi.getDashboard('dashboard-1'),
    },
    {
      name: 'reports',
      path: '/reports',
      request: (s) => s.reportApi.getReports(),
    },
    {
      name: 'report detail',
      path: '/reports/report-1',
      request: (s) => s.reportApi.getReport('report-1'),
    },
    {
      name: 'alert rules',
      path: '/alerts/rules',
      request: (s) => s.alertApi.getAlertRules(),
    },
    {
      name: 'bounded active alerts',
      path: '/alerts',
      query: { limit: '5' },
      request: (s) => s.alertApi.getActiveAlerts(5),
    },
    {
      name: 'export status',
      path: '/export/export-1/status',
      request: (s) => s.exportApi.getExportStatus('export-1'),
    },
  ];

  it.each(reads)(
    'routes authenticated $name reads through the shared API',
    async ({ path, query, request }) => {
      const data = { receipt: 'from-the-configured-api' };
      const fetchMock = vi.fn().mockResolvedValue({
        ok: true,
        headers: new Headers({ 'content-type': 'application/json' }),
        json: async () => ({ success: true, data }),
      });
      vi.stubGlobal('fetch', fetchMock);
      expect(await request(await import('../analytics'))).toEqual(data);
      expect(fetchMock).toHaveBeenCalledTimes(1);
      const [target, options] = fetchMock.mock.calls[0];
      const url = new URL(target);
      expect(url.origin).toBe('https://dev-api.example');
      expect(url.pathname).toBe(`/api/v1/analytics${path}`);
      expect(Object.fromEntries(url.searchParams)).toEqual(query ?? {});
      expect(options.headers.Authorization).toBe('Bearer test-session');
    }
  );

  it.each([true, false])(
    'reports API health from the response success flag (%s)',
    async (success) => {
      vi.stubGlobal(
        'fetch',
        vi.fn().mockResolvedValue({
          ok: true,
          headers: new Headers({ 'content-type': 'application/json' }),
          json: async () => ({
            success,
            data: [],
            message: 'Analytics unavailable',
          }),
        })
      );
      const { performHealthCheck } = await import('../analytics');
      const result = await performHealthCheck();
      expect(result.healthy).toBe(success);
      expect(result.services.api.status).toBe(
        success ? 'healthy' : 'unhealthy'
      );
      if (!success)
        expect(result.services.api).toMatchObject({
          error: 'Analytics unavailable',
        });
    }
  );

  it.each([
    ['http://localhost:3000', 'http://localhost:8000/api/v1'],
    ['https://staging-app.example', 'https://staging-api.example/api/v1'],
    ['https://app.example', 'https://api.example/api/v1'],
  ])('uses shared routing for %s', async (origin, expected) => {
    (globalThis as TestGlobal).__TEST_BROWSER_ORIGIN__ = origin;
    const { API_CONFIG } = await import('@/types/api');
    expect(API_CONFIG.BASE_URL).toBe(expected);
  });
});
