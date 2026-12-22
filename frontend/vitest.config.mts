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
    {
      // Vitest 3 asks Vite to transform uncovered routes using URL-encoded
      // brackets. Without decoding, the AST parser receives raw TSX and
      // drops dynamic routes such as app/(dashboard)/chat/[id].
      name: 'coverage-dynamic-routes',
      enforce: 'pre',
      resolveId(id) {
        if (id.startsWith(`${__dirname}/app/`) && id.includes('%5B')) {
          return id.replaceAll('%5B', '[').replaceAll('%5D', ']');
        }
      },
    },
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
      // Count real functions and branches even in unloaded files (GOO-757).
      // Recheck the remapping flag and route workaround on Vitest upgrades.
      experimentalAstAwareRemapping: true,
      include: [
        'src/components/**/*.{ts,tsx}',
        'src/hooks/**/*.{ts,tsx}',
        'src/services/**/*.{ts,tsx}',
        'src/store/**/*.{ts,tsx}',
        'src/utils/**/*.{ts,tsx}',
        'app/**/*.{ts,tsx}',
        'src/stores/**/*.{ts,tsx}',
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
