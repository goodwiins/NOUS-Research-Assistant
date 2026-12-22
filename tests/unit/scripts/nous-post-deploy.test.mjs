import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { assertProjectTranscript, registry, stoppedTextMatches } from '../../e2e/qa/scenarios.mjs';
import { QASession } from '../../e2e/qa/session.mjs';
import { runCampaign } from '../../e2e/qa/runner.mjs';
import { capabilityProbe } from '../../e2e/qa/release.mjs';
import { featuresForChangedPaths, loadFeatureMap, scenariosForFeatures } from '../../e2e/qa/feature-map.mjs';

const selected = await readFile(new URL('../../e2e/qa/post-deploy.sh', import.meta.url), 'utf8');
const ids = Array.from(selected.matchAll(/--scenario ([\w.-]+)/g), (m) => m[1]);

test('the release allowlist selects known scenarios without publication or transport faults', () => {
  assert.equal(ids.length, 22);
  assert.equal(new Set(ids).size, ids.length);
  for (const id of ids) {
    const item = registry.find((s) => s.id === id);
    assert.ok(item, id);
    if (item.callsModel || item.createsFixtures) {
      assert.ok(item.prerequisites.includes('writes') && item.prerequisites.includes('auth'), id);
    }
    if (item.suite === 'adversarial') assert.equal(item.id, 'adversarial.mobile-keyboard-controls');
  }
  assert.ok(!ids.includes('workflow.artifact-version-sharing'));
  assert.match(selected, /--expected-backend-sha "\$expected" --max-turns 9/);
});

test('agent follow-up paths select both recall and isolation, and PDF paths select page QA', async () => {
  const map = await loadFeatureMap(new URL('../../../docs/engineering/feature-map.yaml', import.meta.url));
  for (const path of ['_nodes_classify', '_nodes_llm', 'identity_ledger', 'planner', 'runtime_context', 'state', 'subgraphs/research_agent']) {
    const features = featuresForChangedPaths(map, ['backend/src/services/agent/' + path + '.py']);
    const cases = scenariosForFeatures(map, features);
    for (const id of ['workflow.q-and-a-memory', 'workflow.q-and-a-thread-isolation']) {
      assert.ok(ids.includes(id) && cases.includes(id), path);
    }
  }
  const features = featuresForChangedPaths(map, ['backend/src/services/agent/pdf_identifier.py']);
  assert.ok(scenariosForFeatures(map, features).includes('workflow.pdf-chat-selection-stream-reload'));
});

test('a campaign submits credentials once and rejects expired protected access', async () => {
  const baseUrl = 'https://qa.example.test';
  const session = new QASession({
    runId: 'campaign-login', baseUrl, apiUrl: 'https://api.example.test/api/v1', timeoutMs: 100,
    credentials: { email: 'qa@example.test', password: 'sentinel' },
  });
  let location;
  let expired = false;
  let submits = 0;
  let checks = 0;
  session.page = {
    url: () => location,
    goto: async (url) => {
      assert.equal(url, baseUrl + '/login');
      location = url;
      return { status: () => 200 };
    },
    request: {
      get: async (url, options) => {
        assert.equal(url, baseUrl + '/dashboard');
        assert.equal(options.maxRedirects, 0);
        return { status: () => expired ? 307 : 200, dispose: async () => { checks++; } };
      },
    },
    locator: (selector) => selector === 'form'
      ? { getByRole: () => ({ click: async () => { submits++; location = baseUrl + '/dashboard'; } }) }
      : { fill: async () => {} },
    waitForURL: async (predicate) => assert.ok(predicate(new URL(location))),
    waitForLoadState: async () => {},
  };
  await session.login();
  await session.login();
  expired = true;
  await assert.rejects(session.login(), /protected route/);
  assert.equal(submits, 1);
  assert.equal(checks, 2);
});

test('Stop compares the entire rendered answer, allowing only whitespace and inline code markup', () => {
  const message = 'The tide is at `Pier-17` right now.';
  assert.ok(stoppedTextMatches(message, 'The tide is at Pier-17\nright now.'));
  assert.ok(stoppedTextMatches('Ocean', 'Ocean'));
  assert.ok(!stoppedTextMatches(message, 'The tide is at Pier-18 right now.'));
  assert.ok(!stoppedTextMatches(message, 'The tide is at Pier-17'));
  assert.ok(!stoppedTextMatches('A'.repeat(120) + 'X', 'A'.repeat(120) + 'Y'));
  assert.ok(!stoppedTextMatches('  ', ''));
});

test('an error on an owned project thread fails even after approval or cancellation', async () => {
  let alerts = 1;
  const page = {
    locator(selector) {
      assert.equal(selector, '[data-role="assistant"] [role="alert"]:visible');
      return { count: async () => alerts };
    },
  };
  await assert.rejects(assertProjectTranscript(page), /assistant error/);
  alerts = 0;
  await assertProjectTranscript(page);
});

test('disabled capabilities are valid and missing flags fail discovery', async () => {
  const flags = { editing_enabled: false, preview_enabled: false, sharing_enabled: false };
  const session = {
    async login() {},
    async request(path) {
      return { status: 200, data: path.includes('artifacts') ? flags : { draftClaims: true, draftRelease: false } };
    },
  };
  const result = await capabilityProbe(session);
  assert.deepEqual(result.evidence[1], flags);
  delete flags.sharing_enabled;
  await assert.rejects(capabilityProbe(session), /Missing capability flags/);
});

test('a low quota delays the campaign and a different deployment then blocks writes', async () => {
  const sha = 'a'.repeat(40);
  const config = {
    baseUrl: 'https://qa.example.test', apiUrl: 'https://api.example.test/api/v1',
    suite: 'workflow', allowWrites: true, expectedBackendSha: sha,
    credentials: { email: 'qa@example.test', password: 'sentinel' },
  };
  for (const budget of [599, 120, 'rate-limited', 'rate-limited-with-fixtures']) {
    const calls = [];
    const session = {
      async login() {},
      async request(path) {
        if (path === '/health') {
          calls.push('health');
          return { data: { git_sha: calls.includes('wait') ? 'b'.repeat(40) : sha } };
        }
        if (typeof budget !== 'number') throw Object.assign(new Error('rate limit'), { status: 429 });
        return {
          status: 200, headers: new Headers({ 'x-ratelimit-remaining': String(budget) }),
          data: { draftClaims: true, draftRelease: true, editing_enabled: true, preview_enabled: false, sharing_enabled: false },
        };
      },
      ledger: { list: () => budget === 'rate-limited-with-fixtures' ? [{}] : [] },
      async cleanup() { calls.push('cleanup'); return { status: 'complete' }; },
    };
    const report = await runCampaign(config, {
      sessionFactory: () => session,
      sleep: async (ms) => { assert.equal(ms, 301_000); calls.push('wait'); },
      registry: [
        registry.find((s) => s.id === 'workflow.capability-discovery'),
        { id: 'workflow.owned', suite: 'workflow', createsFixtures: true, prerequisites: ['writes'],
          async run() { calls.push('write'); } },
      ],
    });
    assert.equal(report.cases[1].status, budget === 599 ? 'PASS' : 'BLOCKED');
    if (budget === 599) assert.deepEqual(calls, ['health', 'write', 'cleanup']);
    if (budget === 120) assert.deepEqual(calls, ['health', 'wait', 'health', 'cleanup']);
    if (budget === 'rate-limited') assert.deepEqual(calls, ['health', 'cleanup']);
    if (budget === 'rate-limited-with-fixtures') assert.deepEqual(calls, ['health', 'wait', 'cleanup']);
  }
});

test('the recall prompt omits the answer and rejects an unrelated reply', async () => {
  const scenario = registry.find((s) => s.id === 'workflow.q-and-a-memory');
  let label;
  const messages = [];
  const fixture = '10000000-0000-4000-8000-000000000001';
  const session = {
    async login() {},
    registerFixture() {},
    async request(path, options) {
      if (options.method === 'POST') return { data: { id: fixture } };
      return { data: { messages } };
    },
    async streamAgent({ messages: current, thread_id, use_rag }) {
      assert.equal(thread_id, fixture);
      assert.equal(use_rag, false);
      assert.equal(current.length, 1);
      const question = current[0].content;
      if (!label) label = question.match(/Linden[0-9a-f]{8}/)?.[0];
      else assert.ok(!question.includes(label));
      assert.ok(label);
      const answer = messages.length ? 'unrelated' : 'Ready';
      messages.push(current[0], { role: 'assistant', content: answer });
      return { terminal: true, events: [{ event: 'token', data: { content: answer } }, { event: 'done' }] };
    },
  };
  await assert.rejects(scenario.run(session, { fixturePrefix: 'QA', consumeModelTurn() {} }), /did not exactly equal/);
  assert.equal(messages.length, 4);
});
