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

test('classifyApiError distinguishes HTTP 403 permission denial from rate limiting and 429', () => {
  const { classifyApiError } = require('../../actions/resolve-lane-evidence/decisions.cjs');

  // Non-rate-limit 403 -> permission_denied (NOT rate_limited)
  assert.equal(
    classifyApiError(Object.assign(new Error('Resource not accessible by integration'), { status: 403 }), 'default_branch_api_error'),
    'permission_denied',
  );
  assert.equal(
    classifyApiError(
      Object.assign(new Error('Resource not accessible by integration'), {
        status: 403,
        response: { headers: { 'x-ratelimit-remaining': '4999' } },
      }),
      'default_branch_api_error',
    ),
    'permission_denied',
  );

  // Actual rate-limit 403 via headers or message -> rate_limited
  assert.equal(
    classifyApiError(
      Object.assign(new Error('Forbidden'), {
        status: 403,
        response: { headers: { 'x-ratelimit-remaining': '0' } },
      }),
      'default_branch_api_error',
    ),
    'rate_limited',
  );
  assert.equal(
    classifyApiError(
      Object.assign(new Error('Forbidden'), {
        status: 403,
        response: { headers: { 'X-RateLimit-Remaining': '0' } },
      }),
      'default_branch_api_error',
    ),
    'rate_limited',
  );
  assert.equal(
    classifyApiError(
      Object.assign(new Error('Forbidden'), {
        status: 403,
        response: { headers: { 'retry-after': '60' } },
      }),
      'default_branch_api_error',
    ),
    'rate_limited',
  );
  assert.equal(
    classifyApiError(Object.assign(new Error('API rate limit exceeded for installation'), { status: 403 }), 'default_branch_api_error'),
    'rate_limited',
  );
  assert.equal(
    classifyApiError(Object.assign(new Error('You have exceeded a secondary rate limit'), { status: 403 }), 'default_branch_api_error'),
    'rate_limited',
  );
  assert.equal(
    classifyApiError(Object.assign(new Error('Triggered an abuse detection mechanism'), { status: 403 }), 'default_branch_api_error'),
    'rate_limited',
  );

  // HTTP 429 -> rate_limited
  assert.equal(
    classifyApiError(Object.assign(new Error('Too Many Requests'), { status: 429 }), 'default_branch_api_error'),
    'rate_limited',
  );

  // Non-403/429 -> defaultCode or api_limit_exceeded
  assert.equal(
    classifyApiError(Object.assign(new Error('Internal Server Error'), { status: 500 }), 'default_branch_api_error'),
    'default_branch_api_error',
  );
  assert.equal(
    classifyApiError(new Error("Workflow search exceeds GitHub's 1,000-result completeness limit"), 'default_branch_api_error'),
    'api_limit_exceeded',
  );

  // Wrapped response.status and top-level headers fallback when response.headers is empty
  assert.equal(
    classifyApiError(
      Object.assign(new Error('Forbidden'), {
        response: { status: 403, headers: {} },
        headers: { 'x-ratelimit-remaining': '0' },
      }),
      'default_branch_api_error',
    ),
    'rate_limited',
  );
  assert.equal(
    classifyApiError(
      Object.assign(new Error('Resource not accessible by integration'), {
        response: { status: 403, headers: {} },
      }),
      'default_branch_api_error',
    ),
    'permission_denied',
  );
});

test('trustedPushProof classifies search.stopped 403 integration error as permission_denied rather than rate_limited', async () => {
  const { evidenceSearch } = require('../../actions/resolve-incremental-pr-base/search.cjs');
  const { trustedPushProof } = require('../../actions/resolve-lane-evidence/trusted.cjs');

  const baseSha = 'a'.repeat(40);
  const headSha = 'b'.repeat(40);
  const receipt = `Validated inputs ${'c'.repeat(64)}`;
  const context = {
    runId: 999,
    repo: { owner: 'o', repo: 'r' },
    payload: { repository: { default_branch: 'main' } },
  };
  let pushReads = 0;
  const github = strictGithub({
    actions: {
      getWorkflowRun: async () => ({ data: { id: 999, workflow_id: 55 } }),
      listWorkflowRuns: async () => {
        pushReads += 1;
        return { data: { total_count: 0, workflow_runs: [] } };
      },
    },
    checks: {
      listForRef: async () => {
        throw Object.assign(new Error('Resource not accessible by integration'), { status: 403 });
      },
    },
  });

  const cache = new Map();
  const search = evidenceSearch(github, context, cache);
  await assert.rejects(() => search.checks(headSha), /Resource not accessible by integration/);
  assert.ok(search.stopped, '403 should stop further optional discovery');

  const diagnostics = [];
  const proof = await trustedPushProof({
    github,
    context,
    core: { info: () => {}, warning: () => {} },
    jobName: 'Test suite',
    receipt,
    cache,
    onDecision: (diag) => diagnostics.push(diag),
  });
  assert.equal(proof, null);
  assert.equal(pushReads, 0, 'stopped search must not perform further default-branch reads');
  assert.equal(diagnostics.length, 1);
  assert.equal(diagnostics[0].reason_code, 'permission_denied');
  assert.match(diagnostics[0].detail, /permission error.*Resource not accessible by integration/);

  // Control: 403 with x-ratelimit-remaining: '0' still reports rate_limited.
  const rateLimitCache = new Map();
  const rateLimitGithub = strictGithub({
    checks: {
      listForRef: async () => {
        throw Object.assign(new Error('API rate limit exceeded'), {
          status: 403,
          response: { headers: { 'x-ratelimit-remaining': '0' } },
        });
      },
    },
  });
  const rlSearch = evidenceSearch(rateLimitGithub, context, rateLimitCache);
  await assert.rejects(() => rlSearch.checks(baseSha), /API rate limit exceeded/);
  const rlDiagnostics = [];
  await trustedPushProof({
    github: rateLimitGithub,
    context,
    core: { info: () => {}, warning: () => {} },
    jobName: 'Test suite',
    receipt,
    cache: rateLimitCache,
    onDecision: (diag) => rlDiagnostics.push(diag),
  });
  assert.equal(rlDiagnostics[0].reason_code, 'rate_limited');
});

test('checks.listForRef 403 fails closed with permission_denied mentioning checks: read', async () => {
  const { resolveIncrementalPrBase } = require('../../actions/resolve-incremental-pr-base/resolve.cjs');
  const { trustedPushProof } = require('../../actions/resolve-lane-evidence/trusted.cjs');

  const baseSha = 'a'.repeat(40);
  const headSha = 'b'.repeat(40);
  const receipt = `Validated inputs ${'d'.repeat(64)}`;
  const nowMs = Date.parse('2026-12-21T14:00:00Z');
  const cache = new Map();
  const warnings = [];
  const context = {
    runId: 999,
    repo: { owner: 'o', repo: 'r' },
    payload: { repository: { default_branch: 'main' } },
  };
  let pushReads = 0;
  const github = strictGithub({
    actions: {
      getWorkflowRun: async () => ({ data: { id: 999, workflow_id: 55 } }),
      listWorkflowRuns: async (args) => {
        if (args.event === 'push') {
          pushReads += 1;
          return {
            data: {
              total_count: 1,
              workflow_runs: [{
                id: 300,
                workflow_id: 55,
                head_sha: headSha,
                head_branch: 'main',
                event: 'push',
                status: 'completed',
                conclusion: 'success',
                run_attempt: 1,
                created_at: '2026-12-21T13:00:00Z',
                updated_at: '2026-12-21T13:00:00Z',
              }],
            },
          };
        }
        return { data: { total_count: 0, workflow_runs: [] } };
      },
      listJobsForWorkflowRun: async () => ({
        data: {
          jobs: [{
            id: 3001,
            name: 'Test suite',
            conclusion: 'success',
            completed_at: '2026-12-21T13:00:00Z',
            steps: [{ name: receipt, conclusion: 'success' }],
          }],
        },
      }),
    },
    checks: {
      listForRef: async () => {
        throw Object.assign(new Error('Resource not accessible by integration'), { status: 403 });
      },
    },
  });

  const core = { info: () => {}, warning: (msg) => warnings.push(msg) };
  const result = await resolveLanes({
    lanes: { tests: 'Test suite' },
    checkPr: true,
    checkTrusted: true,
    core,
    nowMs,
    prNumber: 42,
    defaultBranch: 'main',
    resolvePr: (jobName, onReuse, onDecision) => resolveIncrementalPrBase({
      github,
      context,
      core,
      evidenceCache: cache,
      fallbackBaseSha: baseSha,
      headSha,
      headRef: 'feat/test',
      pullRequestNumber: 42,
      pullRequestCreatedAt: '2026-12-21T10:00:00Z',
      evidenceJobName: jobName,
      evidenceStepName: receipt,
      sameHeadOnly: true,
      maxAgeHours: 24,
      nowMs,
      onReuse,
      onDecision,
    }),
    resolveTrusted: (jobName, onDecision) => trustedPushProof({
      github,
      context,
      core,
      jobName,
      receipt,
      nowMs,
      cache,
      onDecision,
    }),
  });

  // Fail-closed invariant: never skip contradiction check and never fall through to default-branch reuse.
  assert.deepEqual(result.reused, {});
  assert.equal(pushReads, 0);
  assert.equal(result.decisions.tests.reason_code, 'permission_denied');
  assert.equal(result.decisions.tests.sources.pull_request.reason_code, 'permission_denied');
  assert.equal(result.decisions.tests.sources.default_branch.reason_code, 'permission_denied');
  assert.match(result.decisions.tests.reason, /checks: read/);
  assert.ok(warnings.some((line) => /checks: read/.test(line)));
});

test('sameHeadFromCheckRuns recoverOwner 403 reports permission_denied rather than unverified_pr_ownership', async () => {
  const { resolveIncrementalPrBase } = require('../../actions/resolve-incremental-pr-base/resolve.cjs');
  const baseSha = 'a'.repeat(40);
  const headSha = 'b'.repeat(40);
  const receipt = `Validated inputs ${'e'.repeat(64)}`;
  const nowMs = Date.parse('2026-12-21T14:00:00Z');
  const github = strictGithub({
    actions: {
      getWorkflowRun: async ({ run_id }) => (run_id === 999
        ? { data: { id: 999, workflow_id: 55 } }
        : {
            data: {
              id: run_id,
              workflow_id: 55,
              status: 'completed',
              conclusion: 'success',
              event: 'pull_request',
              head_branch: 'feat/test',
              head_sha: headSha,
              run_attempt: 1,
              pull_requests: [],
              updated_at: '2026-12-21T13:00:00Z',
            },
          }),
      listWorkflowRuns: async () => ({ data: { total_count: 0, workflow_runs: [] } }),
      listJobsForWorkflowRun: async () => {
        throw Object.assign(new Error('Resource not accessible by integration'), { status: 403 });
      },
    },
    checks: {
      listForRef: async () => ({
        data: {
          check_runs: [{
            id: 1,
            name: 'Test suite',
            details_url: 'https://github.com/o/r/actions/runs/500/job/1',
          }],
        },
      }),
    },
  });
  const decisions = [];
  const res = await resolveIncrementalPrBase({
    github,
    context: { runId: 999, repo: { owner: 'o', repo: 'r' }, payload: {} },
    core: { info: () => {}, warning: () => {} },
    fallbackBaseSha: baseSha,
    headSha,
    headRef: 'feat/test',
    pullRequestNumber: 42,
    pullRequestCreatedAt: '2026-12-21T10:00:00Z',
    evidenceJobName: 'Test suite',
    evidenceStepName: receipt,
    sameHeadOnly: true,
    maxAgeHours: 24,
    nowMs,
    onDecision: (diag) => decisions.push(diag),
  });
  assert.equal(res.reused, false);
  assert.equal(decisions.length, 1);
  assert.equal(decisions[0].reason_code, 'permission_denied');
});

test('resolveLanes default-branch direct 403 emits permission_denied mentioning actions: read', async () => {
  const warnings = [];
  const result = await resolveLanes({
    lanes: { tests: 'Test suite' },
    checkPr: false,
    checkTrusted: true,
    core: { warning: (msg) => warnings.push(msg) },
    resolveTrusted: async () => {
      throw Object.assign(new Error('Resource not accessible by integration'), { status: 403 });
    },
  });
  assert.deepEqual(result.reused, {});
  assert.equal(result.decisions.tests.reason_code, 'permission_denied');
  assert.match(result.decisions.tests.reason, /actions: read/);
  assert.ok(warnings.some((line) => /actions: read/.test(line)));
});

test('boundExecutionContext preserves values up to 4000 chars and deterministically bounds longer contexts', () => {
  const crypto = require('node:crypto');
  const { boundExecutionContext, MAX_EXECUTION_CONTEXT_LENGTH } = require('../../actions/resolve-lane-evidence/record.cjs');

  assert.equal(MAX_EXECUTION_CONTEXT_LENGTH, 4000);
  assert.equal(boundExecutionContext(''), '');
  const exact = 'x'.repeat(4000);
  assert.equal(boundExecutionContext(exact), exact);

  const selectedFiles = Array.from({ length: 111 }, (_, i) => `tests/suite_${String(i).padStart(3, '0')}/test_module_${i}.py`);
  const oversized = `scoped ${JSON.stringify(selectedFiles)}`;
  assert.ok(oversized.length > 4000, `expected > 4000 chars, got ${oversized.length}`);

  const bounded = boundExecutionContext(oversized);
  const expectedHash = crypto.createHash('sha256').update(oversized, 'utf8').digest('hex').slice(0, 16);
  const expectedSuffix = ` ... [truncated; len=${oversized.length}, sha256=${expectedHash}]`;
  assert.equal(bounded.length, 4000);
  assert.ok(bounded.endsWith(expectedSuffix));
  assert.equal(bounded, `${oversized.slice(0, 4000 - expectedSuffix.length)}${expectedSuffix}`);
  assert.equal(boundExecutionContext(oversized), bounded);

  // Surrogate pair right at the truncation boundary must not leave a lone high surrogate.
  const emoji = '🚀'; // 2 UTF-16 code units
  const probeMarker = ` ... [truncated; len=4005, sha256=${'0'.repeat(16)}]`;
  const boundaryIdx = 4000 - probeMarker.length - 1;
  const withEmojiAtCut = `${'a'.repeat(boundaryIdx)}${emoji}${'b'.repeat(4005 - boundaryIdx - 2)}`;
  assert.equal(withEmojiAtCut.length, 4005);
  const boundedEmoji = boundExecutionContext(withEmojiAtCut);
  assert.ok(boundedEmoji.length <= 4000);
  const prefixBeforeMarker = boundedEmoji.slice(0, boundedEmoji.indexOf(' ... [truncated;'));
  const lastCode = prefixBeforeMarker.charCodeAt(prefixBeforeMarker.length - 1);
  assert.equal(lastCode >= 0xD800 && lastCode <= 0xDBFF, false);
});

test('writeRecord disambiguates lane-decision artifact names per lane map using the shared suffix', () => {
  const fs = require('node:fs');
  const os = require('node:os');
  const path = require('node:path');
  const { writeRecord, lanesSuffix } = require('../../actions/resolve-lane-evidence/record.cjs');

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ci-esta-record-test-'));
  const savedEnv = {
    GITHUB_RUN_ATTEMPT: process.env.GITHUB_RUN_ATTEMPT,
    GITHUB_WORKFLOW: process.env.GITHUB_WORKFLOW,
    GITHUB_JOB: process.env.GITHUB_JOB,
    PLANNER_JOB: process.env.PLANNER_JOB,
    RUNNER_TEMP: process.env.RUNNER_TEMP,
    EVIDENCE_LANES: process.env.EVIDENCE_LANES,
  };
  try {
    process.env.GITHUB_RUN_ATTEMPT = '1';
    process.env.GITHUB_WORKFLOW = 'CI Workflow';
    process.env.GITHUB_JOB = 'plan';
    process.env.PLANNER_JOB = 'Evidence plan';
    process.env.RUNNER_TEMP = tmpDir;

    const context = {
      repo: { owner: 'o', repo: 'r' },
      runId: 500,
      sha: 'a'.repeat(40),
      payload: {},
    };

    const callWrite = (lanesObj, decisions) => {
      const lanesJson = JSON.stringify(lanesObj);
      process.env.EVIDENCE_LANES = lanesJson;
      const outputs = {};
      writeRecord(context, { setOutput: (k, v) => { outputs[k] = v; } }, decisions, [], new Map());
      return { outputs, suffix: lanesSuffix(lanesJson) };
    };

    const first = callWrite(
      { tests: 'Test suite' },
      { tests: { job: 'Test suite', decision: 'execute', reason_code: 'no_pr_runs' } },
    );
    const second = callWrite(
      { contracts: 'Runtime contracts' },
      { contracts: { job: 'Runtime contracts', decision: 'execute', reason_code: 'no_pr_runs' } },
    );

    assert.equal(first.outputs['lanes-name'], `ci-esta-lanes-CI-Workflow-${first.suffix}-1`);
    assert.equal(second.outputs['lanes-name'], `ci-esta-lanes-CI-Workflow-${second.suffix}-1`);
    assert.notEqual(first.outputs['lanes-name'], second.outputs['lanes-name']);
    assert.match(first.suffix, /^[0-9a-f]{12}$/);
    assert.match(second.suffix, /^[0-9a-f]{12}$/);
  } finally {
    for (const [k, v] of Object.entries(savedEnv)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
