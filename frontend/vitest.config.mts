// frontend/vitest.config.mts
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
import tsconfigPaths from 'vite-tsconfig-paths';

// `import.meta.url`-based __dirname replacement (ESM has no __dirname).
const __dirname = dirname(fileURLToPath(import.meta.url));

export default defineConfig({
  // `loose: true` makes vite-tsconfig-paths resolve aliases for ALL files,
  // not just those matched by tsconfig.json's `include`. The base tsconfig.json
  // excludes test files (e.g. `**/*.test.ts`), so without `loose` the `@/*`
  // aliases would not resolve inside Vitest tests.
  plugins: [
    react(),
    tsconfigPaths({ loose: true }),
  ],
  // Backstop alias: tsconfig has `@/*` mapping to multiple targets
  // (`./src/*` and `./app/*`), which vite-tsconfig-paths does not always
  // handle reliably. Pin `@` → `./src` here so test imports like
  // `@/types/schemas` resolve deterministically. The narrow alias for
  // `@/nous` must come *first* — Vite matches longest prefix wins, but
  // listing it first is defensive and matches what tsconfig's specific
  // entry says (`./app/components/nous`).
  resolve: {
    alias: [
      {
        find: '@/nous',
        replacement: resolve(__dirname, './app/components/nous'),
      },
      { find: /^@\//, replacement: resolve(__dirname, './src') + '/' },
    ],
  },
  test: {
    projects: [
      {
        extends: true,
        test: {
          name: 'unit',
          environment: 'jsdom',
          include: [
            'src/**/__tests__/**/*.test.{ts,tsx}',
            'src/__tests__/sanity.test.ts',
          ],
          exclude: ['src/integration/**', 'node_modules/**', 'e2e/**'],
        },
      },
      {
        extends: true,
        test: {
          name: 'integration',
          environment: 'jsdom',
          include: ['src/integration/**/__tests__/**/*.test.{ts,tsx}'],
          exclude: ['node_modules/**', 'e2e/**'],
        },
      },
      {
        extends: true,
        test: {
          name: 'cli',
          environment: 'node',
          include: ['cli/__tests__/**/*.test.{ts,tsx}'],
          exclude: ['node_modules/**'],
        },
      },
    ],
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    globals: false,
    css: { modules: { classNameStrategy: 'non-scoped' } },
    testTimeout: 15_000,
    // Retry flaky tests in CI only. The suite has timing/async-sensitive tests
    // (perf wall-clock bounds, waitFor-based async UI) that flake on slower,
    // load-variable CI runners — a different one most runs. Two retries kills
    // the whack-a-mole without masking a real regression (a true failure fails
    // all 3 attempts). Local runs keep retry=0 for fast, honest feedback.
    retry: process.env.CI ? 2 : 0,
    clearMocks: true,
    restoreMocks: true,
    coverage: {
      provider: 'v8',
      reporter: ['text', 'html', 'lcov', 'json-summary'],
      reportsDirectory: './coverage',
      // Keep unloaded files in coverage. Vitest 4 uses AST remapping by default.
      include: [
        'src/components/**/*.{ts,tsx}',
        'src/hooks/**/*.{ts,tsx}',
        'src/services/**/*.{ts,tsx}',
        'src/store/**/*.{ts,tsx}',
        'src/utils/**/*.{ts,tsx}',
        'app/**/*.{ts,tsx}',
        'src/lib/**/*.{ts,tsx}',
        'src/contexts/**/*.{ts,tsx}',
        'src/page-components/**/*.{ts,tsx}',
      ],
      exclude: [
        'src/**/*.d.ts',
        'src/**/*.stories.{ts,tsx}',
        'src/**/index.{ts,tsx}',
        'src/components/ui/**',
        'app/**/*.d.ts',
        'app/**/*.stories.{ts,tsx}',
        'app/**/index.{ts,tsx}',
        '**/*.test.{ts,tsx}',
        '**/__tests__/**',
      ],
      // No thresholds here: the single source of truth for coverage floors
      // is frontend/quality-baseline.json, enforced by
      // scripts/ci/check_frontend_coverage.mjs against json-summary output.
    },
    reporters: process.env.CI
      ? [
          'default',
          ['junit', { outputFile: 'coverage/junit-vitest.xml' }],
          './src/test/reporters/retry-reporter.ts',
        ]
      : ['default'],
    typecheck: {
      tsconfig: './tsconfig.vitest.json',
    },
  },
});
