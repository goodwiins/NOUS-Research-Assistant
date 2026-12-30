/**
 * Contract tests for scripts/ci/check_frontend_bundle.mjs.
 *
 * The script gzips a production build's client JS and CSS and fails when a
 * size exceeds the ceiling committed in frontend/quality-baseline.json. A
 * build it cannot measure must never pass.
 */
import { randomBytes } from 'node:crypto';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { gzipSync } from 'node:zlib';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  ceilingsFor,
  compareBundle,
  measureBundle,
  run,
  // @ts-expect-error — plain .mjs module outside the frontend package root
} from '../../../../../scripts/ci/check_frontend_bundle.mjs';

const CEILINGS = { totalJsGzip: 1000, totalCssGzip: 200, largestJsGzip: 400 };
const METRICS = ['totalJsGzip', 'totalCssGzip', 'largestJsGzip'] as const;

const gzipSize = (content: Buffer): number =>
  gzipSync(content, { level: 9 }).length;

describe('compareBundle', () => {
  it('passes when every size is under its ceiling', () => {
    const current = { totalJsGzip: 999, totalCssGzip: 199, largestJsGzip: 399 };
    expect(compareBundle(current, CEILINGS)).toEqual([]);
  });

  it('passes when every size equals its ceiling', () => {
    expect(compareBundle({ ...CEILINGS }, CEILINGS)).toEqual([]);
  });

  it.each(METRICS)('fails %s one byte over its ceiling', (metric) => {
    const current = { ...CEILINGS, [metric]: CEILINGS[metric] + 1 };
    const violations = compareBundle(current, CEILINGS);
    expect(violations).toHaveLength(1);
    expect(violations[0]).toContain(metric);
    expect(violations[0]).toContain(`${CEILINGS[metric] + 1} bytes`);
    expect(violations[0]).toContain(`${CEILINGS[metric]} bytes`);
  });

  it.each(METRICS)('fails when %s is missing or not a number', (metric) => {
    const missing = { ...CEILINGS, [metric]: undefined };
    const text = { ...CEILINGS, [metric]: '1000' };
    expect(compareBundle(missing, CEILINGS)).toHaveLength(1);
    expect(compareBundle(CEILINGS, missing)).toHaveLength(1);
    expect(compareBundle(CEILINGS, text)).toHaveLength(1);
  });
});

describe('ceilingsFor', () => {
  it('adds 2% and rounds up to a whole KiB', () => {
    expect(
      ceilingsFor({
        totalJsGzip: 100 * 1024,
        totalCssGzip: 1,
        largestJsGzip: 100 * 1024 + 1,
      })
    ).toEqual({
      totalJsGzip: 102 * 1024,
      totalCssGzip: 1024,
      largestJsGzip: 103 * 1024,
    });
  });
});

describe('measuring a build', () => {
  let root: string;
  let staticDir: string;
  let output: string[];

  const write = (relativePath: string, content: Buffer): void => {
    const file = join(staticDir, relativePath);
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, content);
  };
  const baselineFile = (content: object): string => {
    const file = join(root, 'quality-baseline.json');
    writeFileSync(file, JSON.stringify(content));
    return file;
  };

  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), 'bundle-budget-'));
    staticDir = join(root, 'static');
    mkdirSync(staticDir);
    output = [];
    const record = (line: string): void => void output.push(line);
    vi.spyOn(console, 'log').mockImplementation(record);
    vi.spyOn(console, 'error').mockImplementation(record);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    rmSync(root, { recursive: true, force: true });
  });

  it('counts nested chunks and ignores source maps and other files', () => {
    const small = randomBytes(500);
    const large = randomBytes(2000);
    const css = randomBytes(300);
    write('chunks/main.js', small);
    write('chunks/app/chat/page.js', large);
    write('css/app.css', css);
    write('chunks/main.js.map', randomBytes(9000));
    write('css/app.css.map', randomBytes(9000));
    write('media/font.woff2', randomBytes(9000));

    expect(measureBundle(staticDir)).toEqual({
      totalJsGzip: gzipSize(small) + gzipSize(large),
      totalCssGzip: gzipSize(css),
      largestJsGzip: gzipSize(large),
      jsFiles: [
        {
          file: join('chunks', 'app', 'chat', 'page.js'),
          gzip: gzipSize(large),
        },
        { file: join('chunks', 'main.js'), gzip: gzipSize(small) },
      ],
    });
  });

  it('exits 0 within budget', () => {
    write('main.js', randomBytes(500));
    const baseline = baselineFile({
      bundle: ceilingsFor(measureBundle(staticDir)),
    });
    expect(run([staticDir], baseline)).toBe(0);
  });

  it('exits 1 over budget and names the five largest chunks', () => {
    for (let i = 1; i <= 6; i += 1) {
      write(`chunk-${i}.js`, randomBytes(i * 500));
    }
    const bundle = { ...ceilingsFor(measureBundle(staticDir)), totalJsGzip: 1 };
    expect(run([staticDir], baselineFile({ bundle }))).toBe(1);
    const text = output.join('\n');
    expect(text).toContain('totalJsGzip');
    expect(text).toContain('chunk-6.js');
    expect(text).toContain('chunk-2.js');
    expect(text).not.toContain('chunk-1.js');
  });

  it('exits 2 for a missing directory', () => {
    const baseline = baselineFile({ bundle: CEILINGS });
    expect(run([join(root, 'absent')], baseline)).toBe(2);
  });

  it('exits 2 when there is no JavaScript to measure', () => {
    write('app.css', randomBytes(10));
    const baseline = baselineFile({ bundle: CEILINGS });
    expect(run([staticDir], baseline)).toBe(2);
    expect(run([staticDir, '--emit-baseline'], baseline)).toBe(2);
  });

  it('prints the sizes, then exits 2, when the baseline has no bundle key', () => {
    const js = randomBytes(500);
    write('main.js', js);
    expect(run([staticDir], baselineFile({ coverage: {} }))).toBe(2);
    expect(output.join('\n')).toContain(`totalJsGzip: ${gzipSize(js)} bytes`);
  });

  it('emits only the ceilings as JSON with --emit-baseline', () => {
    write('main.js', randomBytes(500));
    expect(run([staticDir, '--emit-baseline'])).toBe(0);
    expect(JSON.parse(output.join('\n'))).toEqual({
      totalJsGzip: 1024,
      totalCssGzip: 0,
      largestJsGzip: 1024,
    });
  });
});
