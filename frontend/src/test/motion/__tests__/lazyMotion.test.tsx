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

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import {
  domAnimation,
  LazyMotion,
  m,
  MotionGlobalConfig,
  type FeatureBundle,
} from 'framer-motion';
import { Inbox } from 'lucide-react';
import React, { useState } from 'react';
import ts from 'typescript';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { EmptyState } from '@/components/ui/EmptyState';
import { AnimatePresence } from '@/lib/motion-fallback';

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
 * Runtime named imports from framer-motion in `source`, by their original
 * export name (`motion as x` counts as `motion`). Parsed with the TypeScript
 * compiler, so comments and type-only imports are ignored.
 */
function framerImports(source: string): string[] {
  const file = ts.createSourceFile(
    'scan.tsx',
    source,
    ts.ScriptTarget.Latest,
    false,
    ts.ScriptKind.TSX
  );
  return file.statements.flatMap((statement) => {
    if (
      !ts.isImportDeclaration(statement) ||
      !ts.isStringLiteral(statement.moduleSpecifier) ||
      statement.moduleSpecifier.text !== 'framer-motion'
    ) {
      return [];
    }
    const clause = statement.importClause;
    if (!clause || clause.isTypeOnly) return [];
    const bindings = clause.namedBindings;
    if (!bindings || !ts.isNamedImports(bindings)) return [];
    return bindings.elements
      .filter((element) => !element.isTypeOnly)
      .map((element) => (element.propertyName ?? element.name).text);
  });
}

/** True when `source` imports the full `motion` component. */
export function importsMotion(source: string): boolean {
  return framerImports(source).includes('motion');
}

const productionFiles = (): string[] =>
  [...walk('src'), ...walk('app')].filter((path) => !isTestFile(path));

afterEach(() => {
  vi.restoreAllMocks();
});

describe('framer-motion loads through LazyMotion', () => {
  it('no production file imports the full `motion` component', () => {
    const offenders = productionFiles().filter((path) =>
      importsMotion(readFileSync(resolve(FRONTEND_ROOT, path), 'utf8'))
    );
    expect(offenders).toEqual([]);
  });

  it('takes AnimatePresence from @/lib/motion-fallback unless the file loads domMax itself', () => {
    // framer-motion's own AnimatePresence would start its children at
    // `initial` when the app-wide features never load. Files that render
    // their own static `<LazyMotion features={domMax}>` always have features.
    const offenders = productionFiles().filter((path) => {
      if (path === 'src/lib/motion-fallback.tsx') return false;
      const names = framerImports(
        readFileSync(resolve(FRONTEND_ROOT, path), 'utf8')
      );
      return names.includes('AnimatePresence') && !names.includes('domMax');
    });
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
  const failingLoad = (): (() => Promise<FeatureBundle>) =>
    vi
      .fn<() => Promise<FeatureBundle>>()
      .mockRejectedValue(new Error('ChunkLoadError'));

  const opacities = (): string[] =>
    Array.from(document.body.querySelectorAll<HTMLElement>('[style]')).map(
      (element) => element.style.opacity
    );

  /** Mirrors the app's overlays: an `m.*` element that mounts on demand. */
  function Drawer(): React.JSX.Element {
    const [open, setOpen] = useState(false);
    return (
      <>
        <button type="button" onClick={() => setOpen(true)}>
          Open
        </button>
        <AnimatePresence>
          {open && (
            <m.aside
              key="drawer"
              initial={{ opacity: 0, x: '-100%' }}
              animate={{ opacity: 1, x: 0 }}
            >
              Drawer
            </m.aside>
          )}
        </AnimatePresence>
      </>
    );
  }

  it('shows content at its final state when the feature chunk never loads', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    const loadFeatures = failingLoad();
    render(
      <MotionProvider loadFeatures={loadFeatures}>
        <EmptyState icon={Inbox} title="Nothing here" description="Fixture" />
        <AnimatePresence>
          <m.p
            key="nested"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
          >
            Nested
          </m.p>
        </AnimatePresence>
      </MotionProvider>
    );

    // Before the load settles, the entry animations' `initial` styles apply.
    expect(screen.getByText('Nested').style.opacity).toBe('0');

    // Then every animated element, nested presence included, is visible.
    await waitFor(() =>
      expect(screen.getByText('Nested').style.opacity).toBe('1')
    );
    expect(opacities()).toEqual(opacities().map(() => '1'));
    expect(loadFeatures).toHaveBeenCalledTimes(3);
    expect(error).toHaveBeenCalledWith(
      expect.stringContaining('Animation features failed to load'),
      expect.any(Error)
    );
  });

  it('shows an overlay that opens after the load failed', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const loadFeatures = failingLoad();
    render(
      <MotionProvider loadFeatures={loadFeatures}>
        <Drawer />
      </MotionProvider>
    );
    await waitFor(() => expect(loadFeatures).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(console.error).toHaveBeenCalled());

    fireEvent.click(screen.getByRole('button', { name: 'Open' }));

    const drawer = screen.getByText('Drawer');
    expect(drawer.style.opacity).toBe('1');
    expect(drawer.style.transform).toBe('none');
  });

  it('retries a failed load and runs the entry animation', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    const loadFeatures = vi
      .fn<() => Promise<FeatureBundle>>()
      .mockRejectedValueOnce(new Error('ChunkLoadError'))
      .mockResolvedValue(domAnimation);
    MotionGlobalConfig.instantAnimations = true;
    try {
      render(
        <MotionProvider loadFeatures={loadFeatures}>
          <m.p initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
            Animated
          </m.p>
        </MotionProvider>
      );
      expect(screen.getByText('Animated').style.opacity).toBe('0');

      // Only the loaded features can move it off its `initial` style.
      await waitFor(() =>
        expect(screen.getByText('Animated').style.opacity).toBe('1')
      );
    } finally {
      MotionGlobalConfig.instantAnimations = false;
    }
    expect(loadFeatures).toHaveBeenCalledTimes(2);
    expect(error).not.toHaveBeenCalled();
  });
});
