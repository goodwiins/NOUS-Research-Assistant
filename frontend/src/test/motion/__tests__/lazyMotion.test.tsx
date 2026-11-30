/**
 * framer-motion loads through <LazyMotion strict> in app/providers.tsx, so
 * components must render `m.*`. A full `motion.*` component pulls every
 * animation feature into its route's chunk, and `strict` makes it throw.
 *
 * This scans every production source file under `src/` and `app/` for an
 * import of the `motion` named export, renders a real (unmocked) `m`
 * component inside `LazyMotion strict`, and checks that content stays
 * visible when the feature chunk fails to load.
 */
import { readFileSync, readdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { render, screen, waitFor } from '@testing-library/react';
import { domAnimation, LazyMotion, type FeatureBundle } from 'framer-motion';
import { Inbox } from 'lucide-react';
import ts from 'typescript';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { EmptyState } from '@/components/ui/EmptyState';

import { MotionProvider } from '../../../../app/providers';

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

/**
 * True when `source` has a runtime import of the `motion` named export from
 * framer-motion (`import { motion }` or `import { motion as x }`). Parsed
 * with the TypeScript compiler, so comments and type-only imports are ignored.
 */
export function importsMotion(source: string): boolean {
  const file = ts.createSourceFile(
    'scan.tsx',
    source,
    ts.ScriptTarget.Latest,
    false,
    ts.ScriptKind.TSX
  );
  return file.statements.some((statement) => {
    if (
      !ts.isImportDeclaration(statement) ||
      !ts.isStringLiteral(statement.moduleSpecifier) ||
      statement.moduleSpecifier.text !== 'framer-motion'
    ) {
      return false;
    }
    const clause = statement.importClause;
    if (!clause || clause.isTypeOnly) return false;
    const bindings = clause.namedBindings;
    if (!bindings || !ts.isNamedImports(bindings)) return false;
    return bindings.elements.some(
      (element) =>
        !element.isTypeOnly &&
        (element.propertyName ?? element.name).text === 'motion'
    );
  });
}

afterEach(() => {
  vi.restoreAllMocks();
});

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

  it('flags a `motion` import but not `m`, type-only or commented imports', () => {
    expect(importsMotion("import { motion } from 'framer-motion';")).toBe(true);
    expect(
      importsMotion(
        "import {\n  AnimatePresence,\n  motion,\n} from 'framer-motion';"
      )
    ).toBe(true);
    expect(
      importsMotion("import { motion /* card */ } from 'framer-motion';")
    ).toBe(true);
    expect(
      importsMotion("import { motion as Motion } from 'framer-motion';")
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
    expect(importsMotion("// import { motion } from 'framer-motion';")).toBe(
      false
    );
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

describe('MotionProvider', () => {
  const renderEmptyState = (
    loadFeatures: () => Promise<FeatureBundle>
  ): HTMLElement => {
    render(
      <MotionProvider loadFeatures={loadFeatures}>
        <EmptyState icon={Inbox} title="Nothing here" description="Fixture" />
      </MotionProvider>
    );
    return screen.getByText('Nothing here').closest('div[style]') as HTMLElement;
  };

  it('shows content at its final state when the feature chunk never loads', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    const loadFeatures = vi
      .fn<() => Promise<FeatureBundle>>()
      .mockRejectedValue(new Error('ChunkLoadError'));

    // Before the load settles, the entry animation's `initial` style applies.
    expect(renderEmptyState(loadFeatures).style.opacity).toBe('0');

    await waitFor(() => {
      const container = screen
        .getByText('Nothing here')
        .closest('div[style]') as HTMLElement;
      expect(container.style.opacity).toBe('1');
    });
    // Every animated descendant renders at its `animate` state, not hidden.
    const animated = Array.from(
      document.body.querySelectorAll<HTMLElement>('[style]')
    );
    expect(animated.map((element) => element.style.opacity)).toEqual(
      animated.map(() => '1')
    );
    expect(loadFeatures).toHaveBeenCalledTimes(3);
    expect(error).toHaveBeenCalledWith(
      expect.stringContaining('Animation features failed to load'),
      expect.any(Error)
    );
  });

  it('retries a failed load and keeps the entry animation', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    const loadFeatures = vi
      .fn<() => Promise<FeatureBundle>>()
      .mockRejectedValueOnce(new Error('ChunkLoadError'))
      .mockResolvedValue(domAnimation);

    renderEmptyState(loadFeatures);

    await waitFor(() => expect(loadFeatures).toHaveBeenCalledTimes(2));
    expect(error).not.toHaveBeenCalled();
    expect(screen.getByText('Nothing here')).toBeInTheDocument();
  });
});
