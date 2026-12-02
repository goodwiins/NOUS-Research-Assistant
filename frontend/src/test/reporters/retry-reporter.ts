// frontend/src/test/reporters/retry-reporter.ts
import { appendFileSync } from 'node:fs';
import { relative } from 'node:path';
import type { Reporter, TestCase, Vitest } from 'vitest/node';

/**
 * CI-only reporter that flags tests which passed only after a retry
 * (`retry` in vitest.config.mts). Neither the default nor the junit reporter
 * marks a retried pass, so a flaky test would otherwise stay invisible.
 * Mirrors the "Flag reruns" step in .github/workflows/agent-eval.yml: one
 * `::warning::` per retried pass, a count line, and a job-summary section.
 * It only reports; it never changes the exit code.
 */
export default class RetryReporter implements Reporter {
  private readonly retried: string[] = [];

  onInit(vitest: Vitest): void {
    // Vitest runs every reporter's end-of-run hooks in parallel, and the
    // default summary and the junit note print after an `onTestRunEnd`
    // write. Reporting on close keeps the count line last in the output.
    vitest.onClose(() => this.reportRetries());
  }

  onTestCaseResult(testCase: TestCase): void {
    // A test that still failed after its retries is already reported as a
    // failure by Vitest; only retried passes are listed here.
    if (testCase.result().state !== 'passed') return;
    if ((testCase.diagnostic()?.retryCount ?? 0) === 0) return;
    const name = `${relative(process.cwd(), testCase.module.moduleId)} > ${testCase.fullName}`;
    this.retried.push(name);
    process.stdout.write(
      `::warning::Vitest test needed a retry (possible flake): ${name}\n`
    );
  }

  reportRetries(): void {
    process.stdout.write(`${this.retried.length} test(s) retried\n`);
    const summaryPath = process.env.GITHUB_STEP_SUMMARY;
    if (!summaryPath) return;
    const body = this.retried.length
      ? `${this.retried.length} test(s) retried:\n\n${this.retried.map((name) => `- \`${name}\`\n`).join('')}`
      : 'No test was retried.\n';
    appendFileSync(summaryPath, `## Vitest retries\n\n${body}`);
  }
}
