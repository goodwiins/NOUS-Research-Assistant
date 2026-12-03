/**
 * Contract tests for scripts/ci/check_frontend_quality.mjs.
 *
 * The comparator consumes an ESLint JSON report plus the committed
 * baseline (frontend/quality-baseline.json) and enforces:
 *  - no errors in changed files (touching a file means fixing its errors);
 *  - warnings in a changed file may not exceed that file's baselined
 *    count (removing one buys headroom, net growth fails);
 *  - global error/warning totals may never exceed the baseline;
 *  - the global noExplicitAny, asUnknownAs and eslintDisable counts may
 *    never exceed their caps in the baseline's `rules` object.
 *
 * Unchanged files with pre-existing findings are only constrained by the
 * global caps — the ratchet rejects new debt without demanding a
 * whole-tree cleanup.
 */
import { describe, expect, it } from 'vitest';

// @ts-expect-error — plain .mjs module outside the frontend package root
import { buildBaseline, compareEslint } from '../../../../../scripts/ci/check_frontend_quality.mjs';

interface LintFileResult {
  filePath: string;
  errorCount: number;
  warningCount: number;
  messages?: Array<{ ruleId: string | null; severity: number; fatal?: boolean }>;
  source?: string;
}

const ROOT = '/repo/frontend';

function result(
  relPath: string,
  errors: number,
  warnings: number,
): LintFileResult {
  return {
    filePath: `${ROOT}/${relPath}`,
    errorCount: errors,
    warningCount: warnings,
  };
}

type RuleCounter = 'noExplicitAny' | 'asUnknownAs' | 'eslintDisable';

interface EslintBaseline {
  errors: number;
  warnings: number;
  rules?: Partial<Record<RuleCounter, number>>;
  byFile: Record<string, { errors: number; warnings: number }>;
}

function baseline(
  errors: number,
  warnings: number,
  byFile: Record<string, { errors: number; warnings: number }> = {},
): EslintBaseline {
  return { errors, warnings, byFile };
}

describe('compareEslint', () => {
  it('passes when nothing changed and totals equal the baseline', () => {
    const violations = compareEslint({
      results: [result('src/a.ts', 1, 2)],
      baseline: baseline(1, 2, { 'src/a.ts': { errors: 1, warnings: 2 } }),
      changedFiles: [],
      frontendRoot: ROOT,
    });
    expect(violations).toEqual([]);
  });

  it('fails on any error in a changed file, even a pre-existing one', () => {
    const violations = compareEslint({
      results: [result('src/a.ts', 1, 0)],
      baseline: baseline(1, 0, { 'src/a.ts': { errors: 1, warnings: 0 } }),
      changedFiles: ['frontend/src/a.ts'],
      frontendRoot: ROOT,
    });
    expect(violations).toHaveLength(1);
    expect(violations[0]).toContain('src/a.ts');
    expect(violations[0].toLowerCase()).toContain('error');
  });

  it('fails when warnings grow in a changed file', () => {
    const violations = compareEslint({
      results: [result('src/a.ts', 0, 3)],
      baseline: baseline(0, 3, { 'src/a.ts': { errors: 0, warnings: 2 } }),
      changedFiles: ['frontend/src/a.ts'],
      frontendRoot: ROOT,
    });
    expect(violations).toHaveLength(1);
    expect(violations[0]).toContain('src/a.ts');
  });

  it('allows a changed file to keep warnings at or below its baseline', () => {
    const violations = compareEslint({
      results: [result('src/a.ts', 0, 2)],
      baseline: baseline(0, 2, { 'src/a.ts': { errors: 0, warnings: 2 } }),
      changedFiles: ['frontend/src/a.ts'],
      frontendRoot: ROOT,
    });
    expect(violations).toEqual([]);
  });

  it('treats a changed file absent from the baseline as zero-budget', () => {
    const violations = compareEslint({
      results: [result('src/new.ts', 0, 1)],
      baseline: baseline(0, 1, {}),
      changedFiles: ['frontend/src/new.ts'],
      frontendRoot: ROOT,
    });
    expect(violations).toHaveLength(1);
    expect(violations[0]).toContain('src/new.ts');
  });

  it('ignores pre-existing findings in unchanged files', () => {
    const violations = compareEslint({
      results: [result('src/old.ts', 5, 9)],
      baseline: baseline(5, 9, { 'src/old.ts': { errors: 5, warnings: 9 } }),
      changedFiles: ['frontend/src/other.ts'],
      frontendRoot: ROOT,
    });
    expect(violations).toEqual([]);
  });

  it('fails when the global error total exceeds the baseline', () => {
    const violations = compareEslint({
      results: [result('src/a.ts', 2, 0), result('src/b.ts', 1, 0)],
      baseline: baseline(2, 0, {}),
      changedFiles: [],
      frontendRoot: ROOT,
    });
    expect(violations).toHaveLength(1);
    expect(violations[0]).toMatch(/global/i);
    expect(violations[0]).toContain('3');
    expect(violations[0]).toContain('2');
  });

  it('fails when the global warning total exceeds the baseline', () => {
    const violations = compareEslint({
      results: [result('src/a.ts', 0, 4)],
      baseline: baseline(0, 3, {}),
      changedFiles: [],
      frontendRoot: ROOT,
    });
    expect(violations).toHaveLength(1);
    expect(violations[0]).toMatch(/global/i);
  });

  it('passes when totals shrink below the baseline', () => {
    const violations = compareEslint({
      results: [result('src/a.ts', 0, 1)],
      baseline: baseline(4, 10, { 'src/a.ts': { errors: 0, warnings: 5 } }),
      changedFiles: ['frontend/src/a.ts'],
      frontendRoot: ROOT,
    });
    expect(violations).toEqual([]);
  });
});

const NO_EXPLICIT_ANY = '@typescript-eslint/no-explicit-any';

/** One file with `count` uses of the given counter and no other findings. */
function ruleResult(counter: RuleCounter, count: number): LintFileResult {
  const file = result('src/rules.ts', 0, counter === 'noExplicitAny' ? count : 0);
  if (counter === 'noExplicitAny') {
    file.messages = Array.from({ length: count }, () => ({
      ruleId: NO_EXPLICIT_ANY,
      severity: 1,
    }));
  } else if (counter === 'asUnknownAs') {
    file.source = 'const x = y as unknown as Z;\n'.repeat(count);
  } else {
    file.source = '// eslint-disable-next-line no-console\n'.repeat(count);
  }
  return file;
}

describe('compareEslint rule counters', () => {
  const counters: RuleCounter[] = ['noExplicitAny', 'asUnknownAs', 'eslintDisable'];

  function check(
    counter: RuleCounter,
    count: number,
    rules?: EslintBaseline['rules'],
  ): string[] {
    const file = ruleResult(counter, count);
    return compareEslint({
      results: [file],
      baseline: { ...baseline(0, file.warningCount), rules },
      changedFiles: [],
      frontendRoot: ROOT,
    });
  }

  it.each(counters)('passes when %s is at its cap', (counter) => {
    expect(check(counter, 2, { [counter]: 2 })).toEqual([]);
  });

  it.each(counters)('fails when %s is one over its cap', (counter) => {
    const violations = check(counter, 3, { [counter]: 2 });
    expect(violations).toEqual([`GLOBAL-RULE: ${counter} is 3, baseline allows 2.`]);
  });

  it.each(counters)('does not check %s without rules in the baseline', (counter) => {
    expect(check(counter, 3)).toEqual([]);
  });

  it.each(counters)('does not check %s when its key is missing from rules', (counter) => {
    const others = Object.fromEntries(
      counters.filter((other) => other !== counter).map((other) => [other, 0]),
    );
    expect(check(counter, 3, others)).toEqual([]);
  });

  it('counts nothing from the file text when a result has no source', () => {
    const violations = compareEslint({
      results: [result('src/a.ts', 0, 0)],
      baseline: { ...baseline(0, 0), rules: { asUnknownAs: 0, eslintDisable: 0 } },
      changedFiles: [],
      frontendRoot: ROOT,
    });
    expect(violations).toEqual([]);
  });

  it('reports every counter over its cap from one file', () => {
    const file: LintFileResult = {
      ...result('src/a.ts', 0, 1),
      messages: [{ ruleId: NO_EXPLICIT_ANY, severity: 1 }],
      source: 'const x = y as unknown as Z; // eslint-disable-line\n',
    };
    const violations = compareEslint({
      results: [file],
      baseline: {
        ...baseline(0, 1, { 'src/a.ts': { errors: 0, warnings: 1 } }),
        rules: { noExplicitAny: 0, asUnknownAs: 0, eslintDisable: 0 },
      },
      changedFiles: [],
      frontendRoot: ROOT,
    });
    expect(violations).toEqual([
      'GLOBAL-RULE: noExplicitAny is 1, baseline allows 0.',
      'GLOBAL-RULE: asUnknownAs is 1, baseline allows 0.',
      'GLOBAL-RULE: eslintDisable is 1, baseline allows 0.',
    ]);
  });

  it('counts code casts and directive comments, not text in strings or prose', () => {
    const file: LintFileResult = {
      ...result('src/a.tsx', 0, 0),
      source: [
        "const s = 'y as unknown as Z // eslint-disable-line';",
        'const t = `as unknown as ${u as unknown as V}`;',
        '// a note: this used to be `x as unknown as Y`, see eslint-disable docs',
        '/* eslint @typescript-eslint/no-explicit-any: "off" */',
        'const el = <p>as unknown as {/* eslint-disable-next-line */}</p>;',
      ].join('\n'),
    };
    expect(buildBaseline([file], ROOT).rules).toEqual({
      noExplicitAny: 0,
      asUnknownAs: 1,
      eslintDisable: 2,
    });
  });

  it('counts only nested casts to unknown and complete directive names', () => {
    const file: LintFileResult = {
      ...result('src/a.ts', 0, 0),
      source: [
        'export const as = (): void => {};',
        'export const value = 1 as unknown',
        'as();',
        'const w = (x as unknown) as Y;',
        'const v = (x as string) as Y;',
        '// eslint-disable-checks are described in the docs',
        '// eslint-disable no-console',
        '/* eslint-disable-line -- reason */',
        '// eslint-disable-next-line',
      ].join('\n'),
    };
    expect(buildBaseline([file], ROOT).rules).toEqual({
      noExplicitAny: 0,
      asUnknownAs: 1,
      eslintDisable: 2,
    });
  });

  it('parses a file that starts with a BOM and a shebang, as ESLint does', () => {
    const file: LintFileResult = {
      ...result('src/a.ts', 0, 0),
      source: '\uFEFF#!/usr/bin/env node\nconst x = y as unknown as Z;\n',
    };
    expect(buildBaseline([file], ROOT).rules.asUnknownAs).toBe(1);
  });

  it('skips a file ESLint could not parse and still reports its error', () => {
    const file: LintFileResult = {
      ...result('src/broken.ts', 1, 0),
      messages: [{ ruleId: null, severity: 2, fatal: true }],
      source: 'export const broken = (;\n',
    };
    const violations = compareEslint({
      results: [file],
      baseline: { ...baseline(1, 0), rules: { asUnknownAs: 0, eslintDisable: 0 } },
      changedFiles: ['frontend/src/broken.ts'],
      frontendRoot: ROOT,
    });
    expect(violations).toHaveLength(1);
    expect(violations[0]).toContain('CHANGED-FILE-ERRORS: src/broken.ts');
  });

  it('reports a file the counter cannot parse, next to the other violations', () => {
    const file: LintFileResult = {
      ...result('src/odd.ts', 0, 1),
      source: 'export const broken = (;\n',
    };
    const violations = compareEslint({
      results: [file],
      baseline: baseline(0, 0),
      changedFiles: [],
      frontendRoot: ROOT,
    });
    expect(violations).toHaveLength(2);
    expect(violations[0]).toContain('GLOBAL-WARNINGS');
    expect(violations[1]).toContain('GLOBAL-RULE: cannot count rules in src/odd.ts');
    expect(() => buildBaseline([file], ROOT)).toThrow('/repo/frontend/src/odd.ts');
  });
});

describe('buildBaseline', () => {
  it('emits rules measured from messages and source', () => {
    const results: LintFileResult[] = [
      {
        ...result('src/a.ts', 0, 2),
        messages: [
          { ruleId: NO_EXPLICIT_ANY, severity: 1 },
          { ruleId: NO_EXPLICIT_ANY, severity: 1 },
        ],
        source: [
          'const a = b as unknown as C;',
          'const d = e as\n  unknown  as F;',
          'const g = h as unknown;',
          '// eslint-disable-next-line @typescript-eslint/no-explicit-any',
        ].join('\n'),
      },
      {
        ...result('src/b.ts', 1, 0),
        messages: [{ ruleId: 'no-undef', severity: 2 }],
        source: '/* eslint-disable */\nfoo(); // eslint-disable-line\n',
      },
      result('src/clean.ts', 0, 0),
    ];
    expect(buildBaseline(results, ROOT)).toEqual({
      errors: 1,
      warnings: 2,
      rules: { noExplicitAny: 2, asUnknownAs: 2, eslintDisable: 3 },
      byFile: {
        'src/a.ts': { errors: 0, warnings: 2 },
        'src/b.ts': { errors: 1, warnings: 0 },
      },
    });
  });
});
