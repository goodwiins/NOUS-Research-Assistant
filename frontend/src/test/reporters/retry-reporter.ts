// frontend/src/test/reporters/retry-reporter.ts
import { appendFileSync } from 'node:fs';
import { relative } from 'node:path';
import type { Reporter, TestCase, Vitest } from 'vitest/node';

/** The parts of a Vitest test case this reporter reads. */
export type RetryTestCase = Pick<TestCase, 'fullName'> & {
  module: Pick<TestCase['module'], 'moduleId'>;
  result(): { state: string };
  diagnostic():
    | Pick<NonNullable<ReturnType<TestCase['diagnostic']>>, 'retryCount'>
    | undefined;
};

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

  onInit(vitest: Pick<Vitest, 'onClose'>): void {
    // Vitest runs every reporter's end-of-run hooks in parallel, and the
    // default summary and the junit note print after an `onTestRunEnd`
    // write. Reporting on close keeps the count line last in the output.
    vitest.onClose(() => this.reportRetries());
  }

  onTestCaseResult(testCase: RetryTestCase): void {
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
    const summaryPath = process.env.GITHUB_STEP_SUMMARY;
    if (summaryPath) {
      const body = this.retried.length
        ? `${this.retried.length} test(s) retried:\n\n${this.retried.map((name) => `- \`${name}\`\n`).join('')}`
        : 'No test was retried.\n';
      // The report must never fail the run: a summary file that cannot be
      // written becomes a warning instead of an error from the close hook.
      try {
        // Leading blank line: earlier steps may leave the summary without a
        // trailing newline, which would turn the heading into paragraph text.
        appendFileSync(summaryPath, `\n## Vitest retries\n\n${body}`);
      } catch (error) {
        const reason = error instanceof Error ? error.message : String(error);
        process.stdout.write(
          `::warning::Could not write the Vitest retry summary: ${reason}\n`
        );
      }
    }
    // Printed last so the count line ends the run output.
    process.stdout.write(`${this.retried.length} test(s) retried\n`);
  }
}
