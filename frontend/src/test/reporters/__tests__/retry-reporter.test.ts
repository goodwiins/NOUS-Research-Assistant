// @vitest-environment node
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { TestCase, Vitest } from 'vitest/node';

import RetryReporter from '../retry-reporter';

function fakeTestCase(
  fullName: string,
  state: 'passed' | 'failed',
  retryCount: number
): TestCase {
  return {
    fullName,
    module: { moduleId: join(process.cwd(), 'src/example.test.ts') },
    result: () => ({ state }),
    diagnostic: () => ({ retryCount }),
  } as unknown as TestCase;
}

function startReporter(): { reporter: RetryReporter; close: () => void } {
  const reporter = new RetryReporter();
  let close: () => void = () => {};
  reporter.onInit({
    onClose: (fn: () => void) => {
      close = fn;
    },
  } as unknown as Vitest);
  return { reporter, close: () => close() };
}

describe('RetryReporter', () => {
  let dir: string;
  let summaryPath: string;
  let output: string[];

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'retry-reporter-'));
    summaryPath = join(dir, 'summary.md');
    writeFileSync(summaryPath, '');
    vi.stubEnv('GITHUB_STEP_SUMMARY', summaryPath);
    output = [];
    vi.spyOn(process.stdout, 'write').mockImplementation(
      (chunk: string | Uint8Array) => {
        output.push(String(chunk));
        return true;
      }
    );
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    rmSync(dir, { recursive: true, force: true });
  });

  it('reports zero retries without a warning', () => {
    const { reporter, close } = startReporter();
    reporter.onTestCaseResult(fakeTestCase('suite > passes', 'passed', 0));
    close();

    expect(output).toEqual(['0 test(s) retried\n']);
    const summary = readFileSync(summaryPath, 'utf8');
    expect(summary).toContain('## Vitest retries');
    expect(summary).toContain('No test was retried.');
  });

  it('warns once for a test that passed after a retry and lists it in the summary', () => {
    const { reporter, close } = startReporter();
    reporter.onTestCaseResult(fakeTestCase('suite > flaky', 'passed', 1));
    close();

    const warnings = output.filter((line) => line.startsWith('::warning::'));
    expect(warnings).toEqual([
      '::warning::Vitest test needed a retry (possible flake): src/example.test.ts > suite > flaky\n',
    ]);
    expect(output.at(-1)).toBe('1 test(s) retried\n');
    expect(readFileSync(summaryPath, 'utf8')).toContain(
      '- `src/example.test.ts > suite > flaky`'
    );
  });

  it('does not list a test that failed after its retries', () => {
    const { reporter, close } = startReporter();
    reporter.onTestCaseResult(fakeTestCase('suite > broken', 'failed', 2));
    close();

    expect(output).toEqual(['0 test(s) retried\n']);
    expect(readFileSync(summaryPath, 'utf8')).not.toContain('broken');
  });

  it('skips the summary file when GITHUB_STEP_SUMMARY is unset', () => {
    vi.stubEnv('GITHUB_STEP_SUMMARY', undefined);
    const { reporter, close } = startReporter();
    reporter.onTestCaseResult(fakeTestCase('suite > flaky', 'passed', 1));
    close();

    expect(output.at(-1)).toBe('1 test(s) retried\n');
    expect(readFileSync(summaryPath, 'utf8')).toBe('');
  });

  it('warns and still prints the count when the summary file cannot be written', () => {
    vi.stubEnv('GITHUB_STEP_SUMMARY', join(dir, 'missing-dir', 'summary.md'));
    const { reporter, close } = startReporter();
    reporter.onTestCaseResult(fakeTestCase('suite > flaky', 'passed', 1));

    expect(() => close()).not.toThrow();
    expect(
      output.some((line) =>
        line.startsWith('::warning::Could not write the Vitest retry summary:')
      )
    ).toBe(true);
    expect(output.at(-1)).toBe('1 test(s) retried\n');
  });

  it('starts the section on its own line after existing summary text', () => {
    writeFileSync(summaryPath, 'Existing step output');
    const { close } = startReporter();
    close();

    expect(readFileSync(summaryPath, 'utf8')).toContain(
      'Existing step output\n## Vitest retries\n'
    );
  });
});
