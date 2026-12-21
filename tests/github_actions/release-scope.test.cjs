const assert = require('node:assert/strict');
const { test } = require('node:test');
const { strictGithub } = require('../ci/github_rest_fake.cjs');
const { classifyReleaseScope, hasOverrideLabel, isSameRepository } = require('../../actions/release-scope/scope.cjs');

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
        base: { ref: 'main', sha: BASE_SHA, repo: { id: 1, full_name: 'org/project' } },
        head: { ref: BRANCH, sha: HEAD_SHA, repo: { id: 1, full_name: 'org/project' } },
      },
    },
  };
}

test('hasOverrideLabel detects test:* labels and rejects malformed labels', () => {
  assert.equal(hasOverrideLabel([]), false);
  assert.equal(hasOverrideLabel([{ name: 'autorelease: pending' }]), false);
  assert.equal(hasOverrideLabel([{ name: 'test:full' }]), true);
  assert.equal(hasOverrideLabel([{ name: 'TEST:affected-deep' }]), true);
  assert.equal(hasOverrideLabel('not-an-array'), true);
  assert.equal(hasOverrideLabel([{}]), true);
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

test('pre-API rejection avoids GitHub calls on retries, forks, wrong ref, and overrides', async () => {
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

  const wrongRefCtx = baseContext();
  wrongRefCtx.ref = `refs/heads/${BRANCH}`;
  const wrongRef = await classifyReleaseScope({
    github, context: wrongRefCtx, core, profile: 'python', branch: BRANCH, sha: MERGE_SHA, attempt: '1',
  });
  assert.equal(wrongRef.releaseOnly, false);

  const forkCtx = baseContext();
  forkCtx.payload.pull_request.head.repo.full_name = 'other/project';
  const fork = await classifyReleaseScope({
    github, context: forkCtx, core, profile: 'python', branch: BRANCH, sha: MERGE_SHA, attempt: '1',
  });
  assert.equal(fork.releaseOnly, false);

  const fullCtx = baseContext();
  fullCtx.payload.pull_request.labels.push({ name: 'test:full' });
  const full = await classifyReleaseScope({
    github, context: fullCtx, core, profile: 'python', branch: BRANCH, sha: MERGE_SHA, attempt: '1',
  });
  assert.equal(full.releaseOnly, false);

  assert.equal(called, false);
});
