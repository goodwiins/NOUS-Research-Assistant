/**
 * framer-motion loads through <LazyMotion strict> in app/providers.tsx, so
 * components must render `m.*`. A full `motion.*` component pulls every
 * animation feature into its route's chunk, and `strict` makes it throw.
 *
 * This scans every production source file under `src/` and `app/` for an
 * import of the `motion` named export, and renders a real (unmocked) `m`
 * component inside `LazyMotion strict`.
 */
import { readFileSync, readdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { render, screen } from '@testing-library/react';
import { domAnimation, LazyMotion } from 'framer-motion';
import { Inbox } from 'lucide-react';
import { describe, expect, it } from 'vitest';

import { EmptyState } from '@/components/ui/EmptyState';

const HERE = dirname(fileURLToPath(import.meta.url));
// frontend/src/test/motion/__tests__ -> frontend (4 levels up)
const FRONTEND_ROOT = resolve(HERE, '../../../..');

const isTestFile = (path: string): boolean =>
  /(^|\/)(__tests__|__mocks__|test|mocks)\//.test(path) ||
  /\.(test|spec|stories)\.tsx?$/.test(path);

function walk(relDir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(resolve(FRONTEND_ROOT, relDir), {
    withFileTypes: true,
  })) {
    const rel = `${relDir}/${entry.name}`;
    if (entry.isDirectory()) {
      out.push(...walk(rel));
    } else if (/\.tsx?$/.test(entry.name) && !entry.name.endsWith('.d.ts')) {
      out.push(rel);
    }
  }
  return out;
}

/** True when `source` imports the `motion` named export from framer-motion. */
export function importsMotion(source: string): boolean {
  const imports = source.matchAll(
    /import\s*(?:type\s*)?\{([^}]*)\}\s*from\s*['"]framer-motion['"]/g
  );
  for (const [statement, names] of imports) {
    if (statement.startsWith('import type')) continue;
    const imported = names
      .split(',')
      .map((name) => name.trim().split(/\s+as\s+/)[0].trim())
      .filter((name) => !name.startsWith('type '));
    if (imported.includes('motion')) return true;
  }
  return false;
}

describe('framer-motion loads through LazyMotion', () => {
  it('no production file imports the full `motion` component', () => {
    const files = [...walk('src'), ...walk('app')].filter(
      (path) => !isTestFile(path)
    );
    const offenders = files.filter((path) =>
      importsMotion(readFileSync(resolve(FRONTEND_ROOT, path), 'utf8'))
    );
    expect(offenders).toEqual([]);
  });

  it('flags a `motion` import but not `m` or type-only imports', () => {
    expect(importsMotion("import { motion } from 'framer-motion';")).toBe(true);
    expect(
      importsMotion(
        "import {\n  AnimatePresence,\n  motion,\n} from 'framer-motion';"
      )
    ).toBe(true);
    expect(
      importsMotion("import { m, AnimatePresence } from 'framer-motion';")
    ).toBe(false);
    expect(importsMotion("import type { Variants } from 'framer-motion';")).toBe(
      false
    );
    expect(
      importsMotion("import { m, type MotionProps } from 'framer-motion';")
    ).toBe(false);
  });

  it('renders EmptyState inside LazyMotion strict without an error', () => {
    expect(() =>
      render(
        <LazyMotion features={domAnimation} strict>
          <EmptyState
            icon={Inbox}
            title="Nothing here"
            description="Fixture"
          />
        </LazyMotion>
      )
    ).not.toThrow();
    expect(screen.getByText('Nothing here')).toBeInTheDocument();
  });
});
