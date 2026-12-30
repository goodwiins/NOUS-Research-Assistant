#!/usr/bin/env node
/**
 * Frontend bundle budget.
 *
 * Gzips the client JavaScript and CSS of a production build and fails when
 * a size exceeds the ceiling committed in frontend/quality-baseline.json
 * under "bundle". The comparator never rewrites that JSON. Unlike the other
 * ratchets, a ceiling may be raised, by a reviewed edit in the PR that needs
 * it with the reason in the PR description.
 *
 * Usage:
 *   node scripts/ci/check_frontend_bundle.mjs frontend/.next/static
 *   node scripts/ci/check_frontend_bundle.mjs <static-dir> --emit-baseline
 *
 * Exit codes: 0 within budget, 1 over budget, 2 nothing could be checked.
 */

import { readdirSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(SCRIPT_DIR, '..', '..');
const DEFAULT_BASELINE_PATH = path.join(
  REPO_ROOT,
  'frontend',
  'quality-baseline.json',
);
const METRICS = ['totalJsGzip', 'totalCssGzip', 'largestJsGzip'];
const KIB = 1024;
const HEADROOM_PERCENT = 2;

const formatSize = (bytes) => `${bytes} bytes (${(bytes / KIB).toFixed(1)} KiB)`;

function listFiles(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const entryPath = path.join(dir, entry.name);
    return entry.isDirectory() ? listFiles(entryPath) : [entryPath];
  });
}

/**
 * Gzipped sizes in bytes; `jsFiles` is sorted largest first.
 *
 * @param {string} staticDir a build's .next/static directory
 */
export function measureBundle(staticDir) {
  const jsFiles = [];
  let totalCssGzip = 0;
  for (const file of listFiles(staticDir)) {
    const extension = path.extname(file);
    if (extension !== '.js' && extension !== '.css') continue;
    const gzip = gzipSync(readFileSync(file), { level: 9 }).length;
    if (extension === '.css') totalCssGzip += gzip;
    else jsFiles.push({ file: path.relative(staticDir, file), gzip });
  }
  jsFiles.sort((a, b) => b.gzip - a.gzip);
  return {
    totalJsGzip: jsFiles.reduce((sum, { gzip }) => sum + gzip, 0),
    totalCssGzip,
    largestJsGzip: jsFiles[0]?.gzip ?? 0,
    jsFiles,
  };
}

/**
 * Pure comparison: returns violation strings (empty = pass).
 *
 * @param {Record<string, number>} current measured gzip bytes
 * @param {Record<string, number>} baseline committed ceilings in bytes
 */
export function compareBundle(current, baseline) {
  const violations = [];
  for (const metric of METRICS) {
    const size = current[metric];
    const ceiling = baseline[metric];
    if (!Number.isFinite(size) || !Number.isFinite(ceiling)) {
      violations.push(
        `BUNDLE-METRIC-MISSING: ${metric} absent from measurement or baseline.`,
      );
      continue;
    }
    if (size > ceiling) {
      violations.push(
        `BUNDLE-OVER-BUDGET: ${metric} is ${formatSize(size)}, over the ` +
          `ceiling of ${formatSize(ceiling)} by ${formatSize(size - ceiling)}. ` +
          'Load the new code lazily or drop the dependency; if the growth is ' +
          'intended, raise the ceiling in frontend/quality-baseline.json in ' +
          'this PR and give the reason in its description.',
      );
    }
  }
  return violations;
}

/** Measured sizes plus headroom, rounded up to a whole KiB. */
export function ceilingsFor(current) {
  return Object.fromEntries(
    METRICS.map((metric) => [
      metric,
      Math.ceil((current[metric] * (100 + HEADROOM_PERCENT)) / (100 * KIB)) *
        KIB,
    ]),
  );
}

/** Runs the CLI and returns its exit code. */
export function run(args, baselinePath = DEFAULT_BASELINE_PATH) {
  const staticDir = args.find((a) => !a.startsWith('--'));
  if (!staticDir) {
    console.error(
      'Usage: check_frontend_bundle.mjs <static-dir> [--emit-baseline]',
    );
    return 2;
  }
  if (!statSync(staticDir, { throwIfNoEntry: false })?.isDirectory()) {
    console.error(`ERROR: ${staticDir} is not a directory.`);
    return 2;
  }

  const current = measureBundle(staticDir);
  if (current.jsFiles.length === 0) {
    console.error(`ERROR: no .js files under ${staticDir}.`);
    return 2;
  }

  if (args.includes('--emit-baseline')) {
    console.log(JSON.stringify(ceilingsFor(current), null, 2));
    return 0;
  }

  // Printed before the baseline is read, so a run without one still
  // reports the numbers needed to set it.
  console.log('Measured gzip sizes:');
  for (const metric of METRICS) {
    console.log(`  ${metric}: ${formatSize(current[metric])}`);
  }

  const baseline = JSON.parse(readFileSync(baselinePath, 'utf8')).bundle;
  if (!baseline) {
    console.error(`ERROR: ${baselinePath} has no "bundle" key.`);
    return 2;
  }

  const violations = compareBundle(current, baseline);
  if (violations.length > 0) {
    console.log(`\n${violations.length} bundle violation(s):\n`);
    for (const violation of violations) console.log(`  ${violation}`);
    console.log('\nLargest JS chunks:');
    for (const { file, gzip } of current.jsFiles.slice(0, 5)) {
      console.log(`  ${file}: ${formatSize(gzip)}`);
    }
    return 1;
  }

  console.log('\nOK: bundle within the committed ceilings:');
  for (const metric of METRICS) {
    console.log(`  ${metric}: ${formatSize(baseline[metric])}`);
  }
  return 0;
}

if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  process.exitCode = run(process.argv.slice(2));
}
