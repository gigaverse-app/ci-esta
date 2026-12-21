const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { strictGithub } = require('../ci/github_rest_fake.cjs');
const {
  DEFAULT_STATUS_CONTEXT,
  MAX_DESCRIPTION_LENGTH,
  RELEASE_ONLY_SKIP_DESCRIPTION,
  buildPytestEvidenceStatus,
  formatReusableDescription,
  parseReusableDescription,
  parseReusablePytestStatus,
} = require('../../actions/publish-pytest-evidence/status.cjs');
const {
  isRetryableError,
  publishPytestEvidence,
  resolveTrustedTarget,
} = require('../../actions/publish-pytest-evidence/publish.cjs');

const BASE_SHA = '1'.repeat(40);
const OTHER_BASE_SHA = '2'.repeat(40);
const HEAD_SHA = 'a'.repeat(40);
const PUSH_SHA = 'b'.repeat(40);
const RUN_URL = 'https://github.com/org/project/actions/runs/77';

function prContext({
  headSha = HEAD_SHA,
  baseSha = BASE_SHA,
  headRepo = 'org/project',
  baseRepo = 'org/project',
  headRepoId = 10,
  baseRepoId = 10,
  runId = 77,
} = {}) {
  return {
    eventName: 'pull_request',
    sha: 'c'.repeat(40),
    serverUrl: 'https://github.com',
    runId,
    repo: { owner: 'org', repo: 'project' },
    payload: {
      pull_request: {
        head: { sha: headSha, repo: { id: headRepoId, full_name: headRepo } },
        base: { sha: baseSha, repo: { id: baseRepoId, full_name: baseRepo } },
      },
    },
  };
}

function pushContext({ sha = PUSH_SHA, runId = 88 } = {}) {
  return {
    eventName: 'push',
    sha,
    serverUrl: 'https://github.com',
    runId,
    repo: { owner: 'org', repo: 'project' },
    payload: {},
  };
}

test('normal passing PR validation emits reusable base-bound status', () => {
  for (const [testResult, shardCount] of [['success', '4'], ['skipped', '0']]) {
    const verdict = buildPytestEvidenceStatus({
      eventName: 'pull_request',
      runAttempt: '1',
      prBaseSha: BASE_SHA,
      sameRepo: true,
      planResult: 'success',
      testResult,
      gateStatus: 'success',
      shardCount,
      releaseOnly: false,
    });
    assert.deepEqual(verdict, {
      state: 'success',
      description: formatReusableDescription(BASE_SHA),
      reusable: true,
    });
    const parsed = parseReusablePytestStatus(
      { context: DEFAULT_STATUS_CONTEXT, state: verdict.state, description: verdict.description, target_url: RUN_URL },
      { contextName: DEFAULT_STATUS_CONTEXT, runUrl: RUN_URL, expectedBaseSha: BASE_SHA },
    );
    assert.deepEqual(parsed, { reusable: true, baseSha: BASE_SHA });
  }
});

test('verified release-only skip is green and never reusable', () => {
  const verdict = buildPytestEvidenceStatus({
    eventName: 'pull_request',
    runAttempt: '1',
    prBaseSha: BASE_SHA,
    sameRepo: true,
    planResult: 'skipped',
    testResult: 'skipped',
    gateStatus: 'success',
    shardCount: '',
    releaseOnly: true,
  });
  assert.deepEqual(verdict, {
    state: 'success',
    description: RELEASE_ONLY_SKIP_DESCRIPTION,
    reusable: false,
  });
  assert.deepEqual(parseReusableDescription(verdict.description), { reusable: false, baseSha: null });
});

test('unknown proof, failed gate, or inconsistent skip always fails closed and is never reusable', () => {
  const failingCases = [
    { planResult: 'success', testResult: 'success', gateStatus: 'success', releaseOnly: true },
    { planResult: 'success', testResult: 'skipped', gateStatus: 'success', shardCount: '0', releaseOnly: true },
    { planResult: 'success', testResult: 'success', gateStatus: 'success', releaseOnly: 'unknown' },
    { planResult: 'skipped', testResult: 'skipped', gateStatus: 'success', releaseOnly: false },
    { planResult: 'skipped', testResult: 'failure', gateStatus: 'success', releaseOnly: true },
    { planResult: 'skipped', testResult: 'success', gateStatus: 'success', releaseOnly: true },
    { planResult: 'failure', testResult: 'skipped', gateStatus: 'success', releaseOnly: true },
    { planResult: 'skipped', testResult: 'skipped', gateStatus: 'failure', releaseOnly: true },
    { planResult: 'success', testResult: 'skipped', gateStatus: 'success', shardCount: '' },
    { planResult: 'success', testResult: 'skipped', gateStatus: 'success', shardCount: 'unknown' },
    { planResult: 'success', testResult: 'failure', gateStatus: 'success', shardCount: '0' },
    { planResult: 'success', testResult: 'cancelled', gateStatus: 'success', shardCount: '0' },
    { planResult: 'success', testResult: 'success', gateStatus: 'failure', shardCount: '2' },
    { planResult: 'success', testResult: 'success', gateStatus: '', shardCount: '2' },
    { planResult: '', testResult: 'success', gateStatus: 'success', shardCount: '2' },
    { planResult: 'success', testResult: '', gateStatus: 'success', shardCount: '2' },
    { planResult: 'success', testResult: 'success', gateStatus: 'success', prBaseSha: '' },
    { planResult: 'success', testResult: 'success', gateStatus: 'success', prBaseSha: 'not-a-sha' },
  ];
  for (const overrides of failingCases) {
    const verdict = buildPytestEvidenceStatus({
      eventName: 'pull_request',
      runAttempt: '1',
      prBaseSha: BASE_SHA,
      sameRepo: true,
      shardCount: '2',
      releaseOnly: false,
      ...overrides,
    });
    assert.equal(verdict.state, 'failure', JSON.stringify(overrides));
    assert.equal(verdict.reusable, false, JSON.stringify(overrides));
    assert.equal(parseReusableDescription(verdict.description).reusable, false, JSON.stringify(overrides));
  }
});

test('reruns, forks, and non-PR passes stay green without minting reusable PR proof', () => {
  const cases = [
    { eventName: 'pull_request', runAttempt: '2', sameRepo: true, expectedFragment: 'rerun attempt 2' },
    { eventName: 'pull_request', runAttempt: '', sameRepo: true, expectedFragment: 'unverified attempt' },
    { eventName: 'pull_request', runAttempt: '1', sameRepo: false, expectedFragment: 'fork pull request' },
    { eventName: 'push', runAttempt: '1', sameRepo: false, expectedFragment: 'Python test matrix: success' },
    { eventName: 'schedule', runAttempt: '1', sameRepo: false, shardCount: '0', testResult: 'skipped', expectedFragment: 'No default tests selected' },
  ];
  for (const item of cases) {
    const verdict = buildPytestEvidenceStatus({
      prBaseSha: BASE_SHA,
      planResult: 'success',
      testResult: item.testResult ?? 'success',
      gateStatus: 'success',
      shardCount: item.shardCount ?? '2',
      releaseOnly: false,
      ...item,
    });
    assert.equal(verdict.state, 'success', JSON.stringify(item));
    assert.equal(verdict.reusable, false, JSON.stringify(item));
    assert.match(verdict.description, new RegExp(item.expectedFragment));
    assert.equal(parseReusableDescription(verdict.description).reusable, false);
  }
});

test('failureReason is sanitized, bounded to 140 chars, cannot spoof reusable prefix, and is ignored on success', () => {
  const spoof = buildPytestEvidenceStatus({
    eventName: 'pull_request',
    runAttempt: '1',
    prBaseSha: BASE_SHA,
    sameRepo: true,
    planResult: 'success',
    testResult: 'failure',
    gateStatus: 'failure',
    failureReason: `${formatReusableDescription(BASE_SHA)}\nextra`,
  });
  assert.equal(spoof.state, 'failure');
  assert.equal(spoof.reusable, false);
  assert.ok(spoof.description.startsWith('Gate failed: '));
  assert.equal(parseReusableDescription(spoof.description).reusable, false);

  const longFailure = buildPytestEvidenceStatus({
    eventName: 'pull_request',
    runAttempt: '1',
    prBaseSha: BASE_SHA,
    sameRepo: true,
    planResult: 'success',
    testResult: 'failure',
    gateStatus: 'failure',
    failureReason: 'x'.repeat(200),
  });
  assert.equal(longFailure.description.length, MAX_DESCRIPTION_LENGTH);
  assert.ok(longFailure.description.endsWith('...'));

  const ignoredOnSuccess = buildPytestEvidenceStatus({
    eventName: 'pull_request',
    runAttempt: '1',
    prBaseSha: BASE_SHA,
    sameRepo: true,
    planResult: 'success',
    testResult: 'success',
    gateStatus: 'success',
    failureReason: 'should not appear',
  });
  assert.equal(ignoredOnSuccess.description, formatReusableDescription(BASE_SHA));
});

test('parseReusablePytestStatus enforces state, context, run URL, format, and expectedBaseSha', () => {
  const valid = {
    context: DEFAULT_STATUS_CONTEXT,
    state: 'success',
    target_url: RUN_URL,
    description: formatReusableDescription(BASE_SHA),
  };
  assert.deepEqual(
    parseReusablePytestStatus(valid, { contextName: DEFAULT_STATUS_CONTEXT, runUrl: RUN_URL, expectedBaseSha: BASE_SHA }),
    { reusable: true, baseSha: BASE_SHA },
  );
  assert.equal(
    parseReusablePytestStatus(valid, { contextName: DEFAULT_STATUS_CONTEXT, runUrl: RUN_URL, expectedBaseSha: OTHER_BASE_SHA }).reusable,
    false,
  );
  assert.equal(parseReusablePytestStatus({ ...valid, state: 'failure' }, { contextName: DEFAULT_STATUS_CONTEXT, runUrl: RUN_URL }).reusable, false);
  assert.equal(parseReusablePytestStatus({ ...valid, context: 'other' }, { contextName: DEFAULT_STATUS_CONTEXT, runUrl: RUN_URL }).reusable, false);
  assert.equal(parseReusablePytestStatus({ ...valid, target_url: `${RUN_URL}9` }, { contextName: DEFAULT_STATUS_CONTEXT, runUrl: RUN_URL }).reusable, false);
  assert.equal(parseReusablePytestStatus({ ...valid, description: `${valid.description} trailing` }, { contextName: DEFAULT_STATUS_CONTEXT, runUrl: RUN_URL }).reusable, false);
  assert.equal(parseReusablePytestStatus({ ...valid, description: `Default gate passed; base=${'A'.repeat(40)}` }).reusable, false);
});

test('publishPytestEvidence retries transient errors and fails fast on permanent 4xx errors', async () => {
  const sleeps = [];
  const warnings = [];
  let calls = 0;
  const github = strictGithub({
    repos: {
      createCommitStatus: async (payload) => {
        calls += 1;
        if (calls === 1) throw Object.assign(new Error('secondary rate limit'), { status: 403 });
        if (calls === 2) throw Object.assign(new Error('bad gateway'), { status: 502 });
        return { data: payload };
      },
    },
  });

  const published = await publishPytestEvidence({
    github,
    context: prContext(),
    core: { warning: (msg) => warnings.push(msg) },
    planResult: 'success',
    testResult: 'success',
    gateStatus: 'success',
    shardCount: '4',
    runAttempt: '1',
    sleep: async (ms) => { sleeps.push(ms); },
  });
  assert.equal(published.attempts, 3);
  assert.equal(published.sha, HEAD_SHA);
  assert.equal(published.reusable, true);
  assert.deepEqual(sleeps, [2000, 4000]);
  assert.equal(warnings.length, 2);

  // Permanent 422 error fails immediately without sleeping or retrying.
  let permanentCalls = 0;
  const permanentSleeps = [];
  const failingGithub = strictGithub({
    repos: {
      createCommitStatus: async () => {
        permanentCalls += 1;
        throw Object.assign(new Error('Validation Failed'), { status: 422 });
      },
    },
  });
  await assert.rejects(
    publishPytestEvidence({
      github: failingGithub,
      context: prContext(),
      core: { warning: () => {} },
      planResult: 'success',
      testResult: 'success',
      gateStatus: 'success',
      runAttempt: '1',
      sleep: async (ms) => { permanentSleeps.push(ms); },
    }),
    /Validation Failed/,
  );
  assert.equal(permanentCalls, 1);
  assert.deepEqual(permanentSleeps, []);
  assert.equal(isRetryableError({ status: 429 }), true);
  assert.equal(isRetryableError({ status: 503 }), true);
  assert.equal(isRetryableError(new Error('ECONNRESET')), true);
  assert.equal(isRetryableError({ status: 400 }), false);
  assert.equal(isRetryableError({ status: 401 }), false);
  assert.equal(isRetryableError({ status: 404 }), false);
  assert.equal(isRetryableError({ status: 422 }), false);
});

test('target SHA and URL are derived solely from trusted context and action exposes no SHA override input', () => {
  const actionPath = path.resolve(__dirname, '../../actions/publish-pytest-evidence/action.yml');
  const actionText = fs.readFileSync(actionPath, 'utf8');
  assert.match(actionText, /uses:\s+actions\/github-script@v9\.0\.0/);
  assert.doesNotMatch(actionText, /^\s{2}(?:sha|base-sha|target-url|owner|repo):/m);

  assert.equal(resolveTrustedTarget(prContext()).sha, HEAD_SHA);
  assert.equal(resolveTrustedTarget({ ...prContext(), serverUrl: 'https://github.com/' }).targetUrl, RUN_URL);
  assert.equal(resolveTrustedTarget(pushContext()).sha, PUSH_SHA);
  assert.throws(() => resolveTrustedTarget(prContext({ headSha: 'not-a-sha' })), /pull_request\.head\.sha/);
  assert.throws(() => resolveTrustedTarget(pushContext({ sha: 'bad' })), /commit sha/);
});

test('real action.yml script publishes through strictGithub and sets outputs', async () => {
  const actionDir = path.resolve(__dirname, '../../actions/publish-pytest-evidence');
  const actionText = fs.readFileSync(path.join(actionDir, 'action.yml'), 'utf8');
  const scriptMatch = actionText.match(/script: \|\n([\s\S]+)$/);
  assert.ok(scriptMatch, 'action.yml must contain an inline github-script block');
  const script = scriptMatch[1].replace(/^ {10}/gm, '');

  const created = [];
  const outputs = {};
  const github = strictGithub({
    repos: {
      createCommitStatus: async (payload) => {
        created.push(payload);
        return { data: payload };
      },
    },
  });
  const core = {
    setOutput: (name, value) => { outputs[name] = value; },
    warning: () => {},
  };

  const previousEnv = { ...process.env };
  try {
    Object.assign(process.env, {
      GITHUB_ACTION_PATH: actionDir,
      GITHUB_RUN_ATTEMPT: '1',
      PLAN_RESULT: 'success',
      TEST_RESULT: 'skipped',
      GATE_STATUS: 'success',
      SHARD_COUNT: '0',
      RELEASE_ONLY: 'false',
      STATUS_CONTEXT: DEFAULT_STATUS_CONTEXT,
      FAILURE_REASON: '',
    });
    const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
    await new AsyncFunction('github', 'context', 'core', 'require', script)(github, prContext(), core, require);
  } finally {
    for (const key of Object.keys(process.env)) {
      if (!(key in previousEnv)) delete process.env[key];
    }
    Object.assign(process.env, previousEnv);
  }

  assert.equal(created.length, 1);
  assert.deepEqual(created[0], {
    owner: 'org',
    repo: 'project',
    sha: HEAD_SHA,
    state: 'success',
    context: DEFAULT_STATUS_CONTEXT,
    description: formatReusableDescription(BASE_SHA),
    target_url: RUN_URL,
  });
  assert.deepEqual(outputs, {
    state: 'success',
    description: formatReusableDescription(BASE_SHA),
    reusable: 'true',
  });
});
