/**
 * framer-motion loads through <LazyMotion strict> in app/providers.tsx, so
 * components must render `m.*`. A full `motion.*` component pulls every
 * animation feature into its route's chunk, and `strict` makes it throw.
 *
 * This scans every production source file under `src/` and `app/` for an
 * import of the `motion` named export or of a feature bundle, renders a real
 * (unmocked) `m` component inside `LazyMotion strict`, and checks the feature
 * loader: it loads once, retries, and when the chunk never loads it shows
 * content in place, without remounting, and keeps it following its props.
 */
import { readFileSync, readdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import {
  AnimatePresence,
  domAnimation,
  LazyMotion,
  m,
  MotionGlobalConfig,
  domMax,
  type FeatureBundle,
  type Variants,
} from 'framer-motion';
import { Inbox } from 'lucide-react';
import React, { memo, useEffect, useState } from 'react';
import ts from 'typescript';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ProgressBar } from '@/components/arxiv/ArxivControls';
import { EmptyState } from '@/components/ui/EmptyState';
import { staticFeatures } from '@/lib/motion-fallback';
import {
  createFeatureLoader,
  loadMaxMotionFeatures,
  loadMotionFeatures,
  preloadFeatures,
} from '@/lib/motion-loader';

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

  it('loads feature bundles only through the lazy feature modules', () => {
    // A static `domAnimation`/`domMax`/`domMin` import puts the features back
    // into the importing route's chunk.
    const lazyModules = [
      'src/lib/motion-features.ts',
      'src/lib/motion-features-max.ts',
    ];
    const offenders = productionFiles().filter(
      (path) =>
        !lazyModules.includes(path) &&
        framerImports(readFileSync(resolve(FRONTEND_ROOT, path), 'utf8')).some(
          (name) => ['domAnimation', 'domMax', 'domMin'].includes(name)
        )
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

describe('app feature loaders', () => {
  it('load domAnimation for the app and domMax for layout subtrees', async () => {
    await expect(loadMotionFeatures()).resolves.toBe(domAnimation);
    await expect(loadMaxMotionFeatures()).resolves.toBe(domMax);
  });
});

describe('createFeatureLoader', () => {
  const chunkError = (): Error => new Error('ChunkLoadError');
  const failingLoader = (): {
    load: ReturnType<typeof vi.fn<() => Promise<FeatureBundle>>>;
    loader: () => Promise<FeatureBundle>;
  } => {
    const load = vi.fn<() => Promise<FeatureBundle>>().mockImplementation(
      () => Promise.reject(chunkError())
    );
    return { load, loader: createFeatureLoader(load, { retryDelaysMs: [0, 0] }) };
  };

  /** Waits until LazyMotion has rendered with the static fallback. */
  const settled = async (loader: () => Promise<FeatureBundle>): Promise<void> => {
    await act(async () => {
      expect(await loader()).toBe(staticFeatures);
    });
  };

  it('starts the load once and shares it between calls', async () => {
    const load = vi
      .fn<() => Promise<FeatureBundle>>()
      .mockResolvedValue(domAnimation);
    const loader = createFeatureLoader(load);

    preloadFeatures(loader);
    expect(load).toHaveBeenCalledTimes(1);
    await expect(loader()).resolves.toBe(domAnimation);
    await expect(loader()).resolves.toBe(domAnimation);
    expect(load).toHaveBeenCalledTimes(1);
  });

  it('retries after each delay, then resolves with the fallback', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    const load = vi
      .fn<() => Promise<FeatureBundle>>()
      .mockRejectedValue(chunkError());
    const fallback = vi
      .fn<() => Promise<FeatureBundle>>()
      .mockResolvedValue(domAnimation);
    const loader = createFeatureLoader(load, {
      fallback,
      retryDelaysMs: [0, 0],
    });

    await expect(loader()).resolves.toBe(domAnimation);
    expect(load).toHaveBeenCalledTimes(3);
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(error).toHaveBeenCalledWith(
      expect.stringContaining('Animation features failed to load'),
      expect.any(Error)
    );
  });

  it('retries a failed load and runs the entry animation', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    const load = vi
      .fn<() => Promise<FeatureBundle>>()
      .mockRejectedValueOnce(chunkError())
      .mockResolvedValue(domAnimation);
    const loader = createFeatureLoader(load, { retryDelaysMs: [0] });
    MotionGlobalConfig.instantAnimations = true;
    try {
      render(
        <LazyMotion features={loader} strict>
          <m.p initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
            Animated
          </m.p>
        </LazyMotion>
      );
      expect(screen.getByText('Animated').style.opacity).toBe('0');

      // Only the loaded features can move it off its `initial` style.
      await waitFor(() =>
        expect(screen.getByText('Animated').style.opacity).toBe('1')
      );
    } finally {
      MotionGlobalConfig.instantAnimations = false;
    }
    expect(load).toHaveBeenCalledTimes(2);
    expect(error).not.toHaveBeenCalled();
  });

  it('resolves with the fallback at the deadline and ignores a late chunk', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.useFakeTimers();
    try {
      // The chunk request stalls: it settles only after the deadline.
      const load = vi
        .fn<() => Promise<FeatureBundle>>()
        .mockImplementation(
          () =>
            new Promise((resolve) => setTimeout(() => resolve(domAnimation), 9000))
        );
      const loader = createFeatureLoader(load, { deadlineMs: 5000 });
      let features: FeatureBundle | undefined;
      void loader().then((result) => {
        features = result;
      });

      await vi.advanceTimersByTimeAsync(4999);
      expect(features).toBeUndefined();
      await vi.advanceTimersByTimeAsync(1);
      expect(features).toBe(staticFeatures);
      expect(error).toHaveBeenCalledWith(
        expect.stringContaining('did not load within 5000 ms')
      );

      await vi.advanceTimersByTimeAsync(4000);
      await expect(loader()).resolves.toBe(staticFeatures);
      expect(load).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows content in place when the chunk request never settles', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const loader = createFeatureLoader(() => new Promise(() => {}), {
      deadlineMs: 10,
    });
    render(
      <LazyMotion features={loader} strict>
        <m.p initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
          Stalled
        </m.p>
      </LazyMotion>
    );
    const text = screen.getByText('Stalled');
    expect(text.style.opacity).toBe('0');

    await settled(loader);
    expect(screen.getByText('Stalled')).toBe(text);
    expect(text.style.opacity).toBe('1');
  });

  describe('when the feature chunk never loads', () => {
    let mounts = 0;

    /** A form with an entry animation, and a nested presence. */
    function Page(): React.JSX.Element {
      const [draft, setDraft] = useState('');
      useEffect(() => {
        mounts += 1;
      }, []);
      return (
        <m.section initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }}>
          <label>
            Draft
            <input value={draft} onChange={(e) => setDraft(e.target.value)} />
          </label>
          <AnimatePresence>
            <m.p key="nested" initial={{ opacity: 0 }} animate={{ opacity: 1 }}>
              Nested
            </m.p>
          </AnimatePresence>
        </m.section>
      );
    }

    /** Mirrors the app's overlays: an `m.*` element that mounts on demand. */
    function Drawer(): React.JSX.Element {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setOpen((value) => !value)}>
            Toggle
          </button>
          <AnimatePresence>
            {open && (
              <m.aside
                key="drawer"
                initial={{ opacity: 0, x: '-100%' }}
                animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, x: '-100%' }}
              >
                Drawer
              </m.aside>
            )}
          </AnimatePresence>
        </>
      );
    }

    afterEach(() => {
      mounts = 0;
    });

    it('shows mounted content in place and keeps its state', async () => {
      vi.spyOn(console, 'error').mockImplementation(() => {});
      const { load, loader } = failingLoader();
      render(
        <LazyMotion features={loader} strict>
          <Page />
        </LazyMotion>
      );
      const section = screen.getByText('Nested').closest('section');
      expect(section?.style.opacity).toBe('0');
      fireEvent.change(screen.getByLabelText('Draft'), {
        target: { value: 'unsent draft' },
      });

      await settled(loader);
      expect(section?.style.opacity).toBe('1');
      expect(section?.style.transform).toBe('none');
      expect(screen.getByText('Nested').style.opacity).toBe('1');
      // Same element, same state, mounted once: nothing was remounted.
      expect(screen.getByText('Nested').closest('section')).toBe(section);
      expect(screen.getByLabelText('Draft')).toHaveValue('unsent draft');
      expect(mounts).toBe(1);
      expect(load).toHaveBeenCalledTimes(3);
    });

    it('shows an overlay that opens after the load failed, and removes it on exit', async () => {
      vi.spyOn(console, 'error').mockImplementation(() => {});
      const { loader } = failingLoader();
      render(
        <LazyMotion features={loader} strict>
          <Drawer />
        </LazyMotion>
      );
      await settled(loader);

      fireEvent.click(screen.getByRole('button', { name: 'Toggle' }));
      const drawer = screen.getByText('Drawer');
      expect(drawer.style.opacity).toBe('1');
      expect(drawer.style.transform).toBe('none');

      fireEvent.click(screen.getByRole('button', { name: 'Toggle' }));
      await waitFor(() => expect(screen.queryByText('Drawer')).toBeNull());
    });

    it('keeps a progress bar following its value', async () => {
      vi.spyOn(console, 'error').mockImplementation(() => {});
      const { loader } = failingLoader();
      const { rerender } = render(
        <LazyMotion features={loader} strict>
          <ProgressBar value={0} label="Harvest" />
        </LazyMotion>
      );
      await settled(loader);
      const bar = (): HTMLElement =>
        screen.getByRole('progressbar').firstElementChild as HTMLElement;
      expect(bar().style.transform).toBe('scaleX(0)');

      rerender(
        <LazyMotion features={loader} strict>
          <ProgressBar value={65} label="Harvest" />
        </LazyMotion>
      );
      expect(screen.getByRole('progressbar')).toHaveAttribute(
        'aria-valuenow',
        '65'
      );
      expect(bar().style.transform).toBe('scaleX(0.65)');
    });

    it('moves variant children that do not re-render with their parent', async () => {
      vi.spyOn(console, 'error').mockImplementation(() => {});
      const { loader } = failingLoader();
      const variants: Variants = {
        closed: { opacity: 0 },
        open: { opacity: 1 },
      };
      const Item = memo(function Item() {
        return <m.li variants={variants}>Item</m.li>;
      });
      function List({ open }: { open: boolean }): React.JSX.Element {
        return (
          <m.ul initial="closed" animate={open ? 'open' : 'closed'}>
            <Item />
          </m.ul>
        );
      }
      const { rerender } = render(
        <LazyMotion features={loader} strict>
          <List open={false} />
        </LazyMotion>
      );
      await settled(loader);
      expect(screen.getByText('Item').style.opacity).toBe('0');

      rerender(
        <LazyMotion features={loader} strict>
          <List open />
        </LazyMotion>
      );
      expect(screen.getByText('Item').style.opacity).toBe('1');
    });
  });
});
