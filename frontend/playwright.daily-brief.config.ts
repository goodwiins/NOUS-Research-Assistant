import { defineConfig, devices } from '@playwright/test';

const PORT = Number(process.env.DAILY_BRIEF_NEXT_PORT ?? '3110');
const fixturePort = process.env.DAILY_BRIEF_E2E_PORT ?? '8765';
const baseURL = `http://localhost:${PORT}`;
// The spec spawns the Uvicorn fixture app on this port; Next proxies /api/v1.
const fixtureOrigin = `http://127.0.0.1:${fixturePort}`;
// Keep the hostname aligned with baseURL so both Supabase clients derive the
// same auth cookie key; the separate port still reaches the fixture directly.
const fixtureAuthUrl = `http://localhost:${fixturePort}/api/v1/auth-fixture`;

// Daily Research Brief browser lifecycle against the create_e2e_app fixture
// backend and a disposable PostgreSQL (ORCHESTRATION_TEST_DATABASE_URL).
export default defineConfig({
  testDir: './e2e/research-engine',
  testMatch: 'daily-research-brief.spec.ts',
  outputDir: './test-results/daily-brief',
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [['list']],
  use: {
    ...devices['Desktop Chrome'],
    baseURL,
    trace: 'retain-on-failure',
  },
  projects: [{ name: 'chromium' }],
  webServer: {
    command: [
      'env',
      `BACKEND_URL=${fixtureOrigin}`,
      'NEXT_PUBLIC_API_BASE_URL=/api/v1',
      'NEXT_PUBLIC_API_URL=',
      `NEXT_PUBLIC_SUPABASE_URL=${baseURL}/api/v1/auth-fixture`,
      `SUPABASE_SERVER_URL=${fixtureAuthUrl}`,
      'NEXT_PUBLIC_SUPABASE_ANON_KEY=e2e-anon-key',
      'DAILY_RESEARCH_BRIEF_ENABLED=true',
      `pnpm run dev:offline --port ${PORT}`,
    ].join(' '),
    url: `${baseURL}/login`,
    reuseExistingServer: false,
    timeout: 180_000,
  },
});
