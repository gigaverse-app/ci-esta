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
