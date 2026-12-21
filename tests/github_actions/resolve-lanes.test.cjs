const assert = require('node:assert/strict');
const { test } = require('node:test');
const { resolveLanes } = require('../../actions/resolve-lane-evidence/lanes.cjs');
const { inventoryIdentity } = require('../../actions/resolve-lane-evidence/inputs.cjs');
const { strictGithub } = require('../ci/github_rest_fake.cjs');

test('resolveLanes resolves independent lanes concurrently and preserves lane declaration order', async () => {
  const lanes = { first: 'Job A', second: 'Job B', third: 'Job C' };
  let active = 0;
  let maxActive = 0;
  const delays = { 'Job A': 40, 'Job B': 10, 'Job C': 20 };

  const makeProof = (jobName, id) => ({
    run: { id, run_attempt: 1, head_sha: 'a'.repeat(40) },
    jobs: [{ id: id * 10, name: jobName, started_at: '2026-09-01T10:00:00Z', completed_at: '2026-09-01T10:00:15Z' }],
  });

  const result = await resolveLanes({
    lanes,
    checkPr: true,
    checkTrusted: true,
    nowMs: Date.parse('2026-09-01T11:00:00Z'),
    core: { warning: () => {} },
    resolvePr: async (jobName, onReuse) => {
      active += 1;
      maxActive = Math.max(maxActive, active);
      await new Promise((resolve) => setTimeout(resolve, delays[jobName]));
      active -= 1;
      if (jobName === 'Job A') {
        onReuse(makeProof(jobName, 1));
        return { reused: true };
      }
      return { reused: false };
    },
    resolveTrusted: async (jobName) => {
      if (jobName === 'Job C') return makeProof(jobName, 3);
      return null;
    },
  });

  assert.equal(maxActive, 3, 'all three lanes should be resolved concurrently');
  assert.deepEqual(Object.keys(result.reused), ['first', 'third']);
  assert.deepEqual(result.measuredLanes.map((m) => m.lane), ['first', 'third']);
  assert.equal(result.measuredLanes[0].source_seconds, 15);
  assert.equal(result.measuredLanes[1].source_run_id, 3);
});

test('resolveLanes runs PR proof before trusted fallback per jobName and deduplicates shared jobNames', async () => {
  const order = [];
  let prCalls = 0;
  const warnings = [];
  const result = await resolveLanes({
    lanes: { a: 'Shared Job', b: 'Shared Job', c: 'Failing Trusted' },
    checkPr: true,
    checkTrusted: true,
    nowMs: Date.parse('2026-09-01T11:00:00Z'),
    core: { warning: (msg) => warnings.push(msg) },
    resolvePr: async (jobName) => {
      if (jobName === 'Shared Job') prCalls += 1;
      order.push(`pr:${jobName}`);
      return { reused: false };
    },
    resolveTrusted: async (jobName) => {
      order.push(`trusted:${jobName}`);
      if (jobName === 'Failing Trusted') throw new Error('rate limited');
      return {
        run: { id: 7, run_attempt: 1, head_sha: 'b'.repeat(40) },
        jobs: [{ id: 70, name: jobName, started_at: '2026-09-01T10:00:00Z', completed_at: '2026-09-01T10:00:05Z' }],
      };
    },
  });

  assert.equal(prCalls, 1, 'identical jobName should only be resolved once');
  assert.ok(order.indexOf('pr:Shared Job') < order.indexOf('trusted:Shared Job'));
  assert.deepEqual(result.reused, { a: true, b: true });
  assert.deepEqual(result.measuredLanes.map((m) => m.lane), ['a', 'b']);
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /Failing Trusted.*rate limited/);
});

test('inventoryIdentity fetches independent subtrees concurrently and deduplicates shared parent trees', async () => {
  const treeCalls = [];
  let active = 0;
  let maxActive = 0;
  const trees = {
    root: [
      { path: 'a', mode: '040000', type: 'tree', sha: 'tree-a' },
      { path: 'b', mode: '040000', type: 'tree', sha: 'tree-b' },
      { path: 'c', mode: '040000', type: 'tree', sha: 'tree-c' },
    ],
    'tree-a': [
      { path: 'x.txt', mode: '100644', type: 'blob', sha: 'blob-x' },
      { path: 'y.txt', mode: '100644', type: 'blob', sha: 'blob-y' },
    ],
    'tree-b': [{ path: 'z.txt', mode: '100644', type: 'blob', sha: 'blob-z' }],
    'tree-c': [{ path: 'w.txt', mode: '100644', type: 'blob', sha: 'blob-w' }],
  };

  const github = strictGithub({
    git: {
      getCommit: async () => ({ data: { tree: { sha: 'root' } } }),
      getTree: async ({ tree_sha }) => {
        treeCalls.push(tree_sha);
        if (tree_sha !== 'root') {
          active += 1;
          maxActive = Math.max(maxActive, active);
          await new Promise((resolve) => setTimeout(resolve, 25));
          active -= 1;
        }
        return { data: { truncated: false, tree: trees[tree_sha] } };
      },
    },
  });

  const first = await inventoryIdentity(
    github,
    null,
    { owner: 'o', repo: 'r' },
    'head',
    ['c/w.txt', 'a/y.txt', 'b/z.txt', 'a/x.txt'],
  );
  assert.equal(maxActive, 3, 'subtrees a, b, and c should fetch concurrently');
  assert.deepEqual(treeCalls.sort(), ['root', 'tree-a', 'tree-b', 'tree-c']);
  // Reversed input order must yield the exact same content digest.
  const second = await inventoryIdentity(
    github,
    null,
    { owner: 'o', repo: 'r' },
    'head',
    ['a/x.txt', 'b/z.txt', 'a/y.txt', 'c/w.txt'],
  );
  assert.equal(first, second);
});

test('parseMaxAgeHours enforces bounded (0, 168] range with 24h safe default', () => {
  const { parseMaxAgeHours } = require('../../actions/resolve-lane-evidence/decisions.cjs');
  assert.deepEqual(parseMaxAgeHours(undefined), { ok: true, hours: 24 });
  assert.deepEqual(parseMaxAgeHours('24'), { ok: true, hours: 24 });
  assert.deepEqual(parseMaxAgeHours('168'), { ok: true, hours: 168 });
  assert.deepEqual(parseMaxAgeHours('12.5'), { ok: true, hours: 12.5 });
  for (const invalid of ['', '0', '-5', '169', '999', 'abc', 'Infinity', '0x10', '24h']) {
    const parsed = parseMaxAgeHours(invalid);
    assert.equal(parsed.ok, false, `expected ${JSON.stringify(invalid)} to be rejected`);
  }
});

test('resolveLanes emits per-lane decisions with provenance and non-reuse diagnostics in declaration order', async () => {
  const result = await resolveLanes({
    lanes: { tests: 'Test suite', compat: 'Python compatibility', contracts: 'Runtime contracts' },
    checkPr: true,
    checkTrusted: true,
    maxAgeHours: 168,
    nowMs: Date.parse('2026-12-21T14:00:00Z'),
    prNumber: 362,
    defaultBranch: 'main',
    core: { warning: () => {} },
    resolvePr: async (jobName, onReuse, onDecision) => {
      if (jobName === 'Test suite') {
        onReuse({
          run: { id: 101, run_attempt: 1, head_sha: 'a'.repeat(40), updated_at: '2026-12-20T13:00:00Z' },
          jobs: [{ id: 1010, name: jobName, started_at: '2026-12-20T12:59:00Z', completed_at: '2026-12-20T13:00:00Z' }],
        });
        return { reused: true };
      }
      onDecision({ checked: true, reason_code: 'expired_candidates', detail: 'newest candidate run 99 expired' });
      return { reused: false };
    },
    resolveTrusted: async (jobName, onDecision) => {
      if (jobName === 'Python compatibility') {
        return {
          run: { id: 202, run_attempt: 1, head_sha: 'b'.repeat(40), updated_at: '2026-12-21T10:00:00Z' },
          jobs: [{ id: 2020, name: jobName, started_at: '2026-12-21T09:59:00Z', completed_at: '2026-12-21T10:00:00Z' }],
        };
      }
      onDecision({ checked: true, reason_code: 'inputs_mismatch_local', detail: '5 push runs skipped locally' });
      return null;
    },
  });

  assert.deepEqual(Object.keys(result.decisions), ['tests', 'compat', 'contracts']);
  assert.equal(result.decisions.tests.reason_code, 'reused_pr_proof');
  assert.equal(result.decisions.tests.provenance.age_hours, 25);
  assert.equal(result.decisions.compat.reason_code, 'reused_default_branch_proof');
  assert.equal(result.decisions.compat.provenance.age_hours, 4);
  assert.equal(result.decisions.contracts.decision, 'execute');
  assert.equal(result.decisions.contracts.reason_code, 'expired_candidates');
  assert.equal(result.decisions.contracts.sources.default_branch.reason_code, 'inputs_mismatch_local');
});

test('a late workflow update cannot renew a stale job on a PR or default branch', async () => {
  const nowMs = Date.parse('2026-12-21T14:00:00Z');
  const completed = (offset) => new Date(nowMs + offset).toISOString();
  const proof = {
    run: { id: 7, updated_at: completed(-1000), run_attempt: 1 },
    jobs: [{ completed_at: completed(-86400001) }, { completed_at: completed(-2000) }],
  };
  for (const checkPr of [true, false]) {
    const result = await resolveLanes({
      lanes: { tests: 'suite' }, checkPr, checkTrusted: !checkPr, nowMs,
      resolvePr: async (_, accept) => { accept(proof); return { reused: true }; },
      resolveTrusted: async () => proof,
    });
    assert.deepEqual(result.reused, {});
    assert.equal(result.decisions.tests.reason_code, 'expired_candidates');
    assert.deepEqual(result.measuredLanes, []);
  }
});
