import { createRequire } from 'node:module';
import { afterEach, describe, expect, it } from 'vitest';

const require = createRequire(import.meta.url);
const nextConfigPath = require.resolve('../../../next.config.js');
const originalNodeEnv = process.env.NODE_ENV;

type NextConfigShape = { typescript?: { ignoreBuildErrors?: boolean } };

async function loadNextConfig(nodeEnv: string): Promise<NextConfigShape> {
  (process.env as Record<string, string | undefined>).NODE_ENV = nodeEnv;
  delete require.cache[nextConfigPath];
  const exported = require(nextConfigPath) as
    | NextConfigShape
    | ((
        phase: string,
        ctx: object
      ) => NextConfigShape | Promise<NextConfigShape>);
  return typeof exported === 'function'
    ? await exported('phase-production-build', {})
    : exported;
}

describe('next.config.js', () => {
  afterEach(() => {
    (process.env as Record<string, string | undefined>).NODE_ENV =
      originalNodeEnv;
    delete require.cache[nextConfigPath];
  });

  it.each(['development', 'test', 'production'])(
    'keeps the build type check on when NODE_ENV is %s',
    async (nodeEnv) => {
      const config = await loadNextConfig(nodeEnv);

      expect(config.typescript?.ignoreBuildErrors).not.toBe(true);
    }
  );
});
