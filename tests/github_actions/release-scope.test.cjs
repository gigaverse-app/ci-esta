const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');
const { strictGithub } = require('../ci/github_rest_fake.cjs');
const {
  classifyReleaseScope,
  hasOverrideLabel,
  isSameRepository,
  parseOverrideConfig,
} = require('../../actions/release-scope/scope.cjs');

const BASE_SHA = '1'.repeat(40);
const HEAD_SHA = '2'.repeat(40);
const MERGE_SHA = '3'.repeat(40);
const BRANCH = 'release-please--branches--main';

function baseContext() {
  return {
    eventName: 'pull_request',
    ref: 'refs/pull/42/merge',
    sha: MERGE_SHA,
    repo: { owner: 'org', repo: 'project' },
    payload: {
      repository: { default_branch: 'main' },
      pull_request: {
        number: 42,
        state: 'open',
        merged: false,
        mergeable: true,
        merge_commit_sha: MERGE_SHA,
        labels: [{ name: 'autorelease: pending' }],
        base: {
          ref: 'main',
          sha: BASE_SHA,
          repo: { id: 1, full_name: 'org/project', default_branch: 'main' },
        },
        head: { ref: BRANCH, sha: HEAD_SHA, repo: { id: 1, full_name: 'org/project' } },
      },
    },
  };
}

test('hasOverrideLabel enforces non-optional test:* and configured exact labels and prefixes', () => {
  assert.equal(hasOverrideLabel([]), false);
  assert.equal(hasOverrideLabel([{ name: 'autorelease: pending' }]), false);
  assert.equal(hasOverrideLabel([{ name: 'run-coverage' }, { name: 'risk:security' }]), false);
  assert.equal(hasOverrideLabel([{ name: 'test:full' }]), true);
  assert.equal(hasOverrideLabel([{ name: '  TEST:affected-deep ' }]), true);
  assert.equal(hasOverrideLabel('not-an-array'), true);
  assert.equal(hasOverrideLabel([{}]), true);

  const configured = {
    overrideLabels: '  Run-Coverage \r\n\n  force-full  \n',
    overrideLabelPrefixes: '\n  RISK: \r\n  ',
  };
  assert.equal(hasOverrideLabel([{ name: 'run-coverage' }], configured), true);
  assert.equal(hasOverrideLabel([{ name: '  RUN-COVERAGE  ' }], configured), true);
  assert.equal(hasOverrideLabel([{ name: 'run-coverage-extra' }], configured), false);
  assert.equal(hasOverrideLabel([{ name: 'risk:security' }], configured), true);
  assert.equal(hasOverrideLabel([{ name: '  Risk:High ' }], configured), true);
  assert.equal(hasOverrideLabel([{ name: 'low-risk:security' }], configured), false);
  assert.equal(hasOverrideLabel([{ name: 'test:smoke' }], configured), true);

  // Blank lines never act as an empty-string prefix; pre-parsed rules normalize and cannot strip test:*.
  assert.equal(
    hasOverrideLabel([{ name: 'autorelease: pending' }], {
      overrideLabels: '  \n\r\n ',
      overrideLabelPrefixes: ' \n\t\n ',
    }),
    false,
  );
  assert.equal(hasOverrideLabel([{ name: 'test:full' }], { exactLabels: new Set(), prefixes: [] }), true);
  assert.equal(
    hasOverrideLabel([{ name: 'run-coverage' }], { exactLabels: new Set([' Run-Coverage ']), prefixes: [] }),
    true,
  );

  // Invalid or unrecognized override configuration fails closed.
  assert.equal(hasOverrideLabel([{ name: 'autorelease: pending' }], { overrideLabels: 123 }), true);
  assert.equal(hasOverrideLabel([{ name: 'autorelease: pending' }], { overrideLabelPrefixes: ['risk:'] }), true);
  assert.equal(hasOverrideLabel([{ name: 'autorelease: pending' }], { override_labels: 'run-coverage' }), true);
  assert.equal(hasOverrideLabel([{ name: 'autorelease: pending' }], ['run-coverage']), true);
  assert.equal(hasOverrideLabel([{ name: 'autorelease: pending' }], { exactLabels: new Set(['   ']), prefixes: [] }), true);
  assert.equal(hasOverrideLabel([{ name: 'autorelease: pending' }], 'bad-config'), true);
});

test('parseOverrideConfig normalizes newline-separated entries and preserves test:* prefix', () => {
  const parsed = parseOverrideConfig({
    overrideLabels: ' Run-Coverage \r\n\n run-coverage \n',
    overrideLabelPrefixes: ' RISK: \n test: \n\n',
  });
  assert.equal(parsed.error, undefined);
  assert.deepEqual([...parsed.ok.exactLabels], ['run-coverage']);
  assert.deepEqual(parsed.ok.prefixes, ['test:', 'risk:']);
});

test('isSameRepository enforces matching full_name and repository id', () => {
  assert.equal(
    isSameRepository(
      { base: { repo: { id: 1, full_name: 'o/r' } }, head: { repo: { id: 1, full_name: 'o/r' } } },
      'o/r',
    ),
    true,
  );
  assert.equal(
    isSameRepository(
      { base: { repo: { id: 1, full_name: 'o/r' } }, head: { repo: { id: 2, full_name: 'o/r' } } },
      'o/r',
    ),
    false,
  );
  assert.equal(
    isSameRepository({ base: { repo: { full_name: 'o/r' } }, head: { repo: null } }, 'o/r'),
    false,
  );
});

test('pre-API rejection avoids GitHub calls and emits empty version on retries, forks, wrong ref, and overrides', async () => {
  let called = false;
  const github = strictGithub({
    repos: {
      get: async () => { called = true; return { data: { default_branch: 'main' } }; },
      getBranch: async () => { called = true; return { data: { commit: { sha: BASE_SHA } } }; },
    },
    pulls: {
      get: async () => { called = true; return { data: {} }; },
    },
  });
  const core = { info: () => {}, warning: () => {} };

  const retry = await classifyReleaseScope({
    github, context: baseContext(), core, profile: 'python', branch: BRANCH, sha: MERGE_SHA, attempt: '2',
  });
  assert.equal(retry.releaseOnly, false);
  assert.equal(retry.version, '');

  const wrongRefCtx = baseContext();
  wrongRefCtx.ref = `refs/heads/${BRANCH}`;
  const wrongRef = await classifyReleaseScope({
    github, context: wrongRefCtx, core, profile: 'python', branch: BRANCH, sha: MERGE_SHA, attempt: '1',
  });
  assert.equal(wrongRef.releaseOnly, false);
  assert.equal(wrongRef.version, '');

  const forkCtx = baseContext();
  forkCtx.payload.pull_request.head.repo.full_name = 'other/project';
  const fork = await classifyReleaseScope({
    github, context: forkCtx, core, profile: 'python', branch: BRANCH, sha: MERGE_SHA, attempt: '1',
  });
  assert.equal(fork.releaseOnly, false);
  assert.equal(fork.version, '');

  const fullCtx = baseContext();
  fullCtx.payload.pull_request.labels.push({ name: 'test:full' });
  const full = await classifyReleaseScope({
    github, context: fullCtx, core, profile: 'python', branch: BRANCH, sha: MERGE_SHA, attempt: '1',
  });
  assert.equal(full.releaseOnly, false);
  assert.equal(full.version, '');

  const payloadOverrideCtx = baseContext();
  payloadOverrideCtx.payload.pull_request.labels.push({ name: 'Run-Coverage' });
  const payloadOverride = await classifyReleaseScope({
    github,
    context: payloadOverrideCtx,
    core,
    profile: 'python',
    branch: BRANCH,
    sha: MERGE_SHA,
    attempt: '1',
    overrideLabels: 'run-coverage',
  });
  assert.equal(payloadOverride.releaseOnly, false);
  assert.equal(payloadOverride.version, '');

  const eventPrefixCtx = baseContext();
  eventPrefixCtx.payload.action = 'labeled';
  eventPrefixCtx.payload.label = { name: 'Risk:Security' };
  const eventPrefix = await classifyReleaseScope({
    github,
    context: eventPrefixCtx,
    core,
    profile: 'python',
    branch: BRANCH,
    sha: MERGE_SHA,
    attempt: '1',
    overrideLabelPrefixes: 'risk:',
  });
  assert.equal(eventPrefix.releaseOnly, false);
  assert.equal(eventPrefix.version, '');

  const badOverrideType = await classifyReleaseScope({
    github,
    context: baseContext(),
    core,
    profile: 'python',
    branch: BRANCH,
    sha: MERGE_SHA,
    attempt: '1',
    overrideLabels: 42,
  });
  assert.equal(badOverrideType.releaseOnly, false);
  assert.equal(badOverrideType.version, '');

  const malformedEventLabelCtx = baseContext();
  malformedEventLabelCtx.payload.label = '';
  const malformedEventLabel = await classifyReleaseScope({
    github,
    context: malformedEventLabelCtx,
    core,
    profile: 'services',
    branch: BRANCH,
    sha: MERGE_SHA,
    attempt: '1',
  });
  assert.equal(malformedEventLabel.releaseOnly, false);
  assert.equal(malformedEventLabel.version, '');

  assert.equal(called, false);
});

test('live verification preserves two-call API budget and blocks labels added after trigger', async () => {
  let pullsCalls = 0;
  let branchCalls = 0;
  const ctx = baseContext();
  const livePull = structuredClone(ctx.payload.pull_request);
  livePull.labels.push({ name: 'risk:security' });

  const github = strictGithub({
    repos: {
      getBranch: async () => {
        branchCalls += 1;
        return { data: { commit: { sha: BASE_SHA } } };
      },
    },
    pulls: {
      get: async () => {
        pullsCalls += 1;
        return { data: livePull };
      },
    },
  });
  const core = { info: () => {}, warning: () => {} };

  const blocked = await classifyReleaseScope({
    github,
    context: ctx,
    core,
    profile: 'python',
    branch: BRANCH,
    sha: MERGE_SHA,
    attempt: '1',
    overrideLabelPrefixes: 'risk:',
  });
  assert.equal(blocked.releaseOnly, false);
  assert.equal(blocked.version, '');
  assert.equal(pullsCalls, 1);
  assert.equal(branchCalls, 1);
});

test('python profile fails closed when classifier omits or returns non-canonical version', async () => {
  const ctx = baseContext();
  const github = strictGithub({
    repos: {
      getBranch: async () => ({ data: { commit: { sha: BASE_SHA } } }),
    },
    pulls: {
      get: async () => ({ data: structuredClone(ctx.payload.pull_request) }),
    },
  });

  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'release-scope-test-'));
  try {
    const actionDir = path.join(tmpRoot, 'release-scope');
    const classifierDir = path.join(tmpRoot, 'resolve-lane-evidence');
    fs.mkdirSync(actionDir, { recursive: true });
    fs.mkdirSync(classifierDir, { recursive: true });

    for (const payload of ['{"version_only": true}', '{"version_only": true, "version": "1.2.3-rc1"}']) {
      fs.writeFileSync(
        path.join(classifierDir, 'release_version.py'),
        `console.log(${JSON.stringify(payload)});\n`,
        'utf8',
      );
      const warnings = [];
      const core = { info: () => {}, warning: (msg) => warnings.push(msg) };
      const result = await classifyReleaseScope({
        github,
        context: ctx,
        core,
        profile: 'python',
        branch: BRANCH,
        sha: MERGE_SHA,
        attempt: '1',
        pythonCommand: process.execPath,
        actionPath: actionDir,
      });
      assert.equal(result.releaseOnly, false);
      assert.equal(result.version, '');
      assert.equal(warnings.length, 1);
      assert.match(warnings[0], /canonical version/);
    }
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
});
