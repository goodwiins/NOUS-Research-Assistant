/**
 * GOO-510, GOO-605: the root `vercel.json` is the only Vercel config (the
 * Vercel project Root Directory is the repo root). It installs from the
 * committed lockfile, so a deploy resolves the same dependency versions CI
 * tested. The root `pnpm-lock.yaml` is the only JS lockfile
 * (docs/engineering/frontend.md).
 */
import { existsSync, readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { describe, expect, it } from 'vitest';

const HERE = dirname(fileURLToPath(import.meta.url));
// frontend/src/test/architecture/__tests__ -> repo root (5 levels up)
const REPO_ROOT = resolve(HERE, '../../../../..');

describe('vercel.json', () => {
  const config = JSON.parse(
    readFileSync(resolve(REPO_ROOT, 'vercel.json'), 'utf-8')
  ) as { installCommand?: string };

  it('installs with a frozen lockfile', () => {
    expect(config.installCommand).toMatch(/pnpm install --frozen-lockfile\b/);
    expect(config.installCommand).not.toContain('--no-frozen-lockfile');
  });

  it('is the only Vercel config', () => {
    expect(existsSync(resolve(REPO_ROOT, 'frontend/vercel.json'))).toBe(false);
  });
});
