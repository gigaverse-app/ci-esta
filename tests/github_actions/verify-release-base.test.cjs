'use strict';

const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');
const { strictGithub } = require('../ci/github_rest_fake.cjs');
const { verifyReleaseBase } = require('../../actions/verify-release-base/verify.cjs');

const BASE_SHA = '1'.repeat(40);
const HEAD_SHA = '2'.repeat(40);
const MERGE_SHA = '3'.repeat(40);
const BRANCH = 'release-please--branches--main';

function baseContext() {
  return {
    eventName: 'pull_request',
    ref: 'refs/pull/42/merge',
    sha: MERGE_SHA,
    runId: 900,
    repo: { owner: 'org', repo: 'project' },
    payload: {
      repository: { default_branch: 'main' },
      pull_request: {
        number: 42,
        base: { ref: 'main', sha: BASE_SHA, repo: { id: 1, full_name: 'org/project' } },
        head: { ref: BRANCH, sha: HEAD_SHA, repo: { id: 1, full_name: 'org/project' } },
      },
    },
  };
}

function makeTempReleaseRepo() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'verify-release-base-'));
  const env = {
    ...process.env,
    GIT_AUTHOR_NAME: 'Test',
    GIT_AUTHOR_EMAIL: 'test@example.com',
    GIT_COMMITTER_NAME: 'Test',
    GIT_COMMITTER_EMAIL: 'test@example.com',
    GIT_AUTHOR_DATE: '2026-12-20T15:00:00Z',
    GIT_COMMITTER_DATE: '2026-12-20T15:00:00Z',
  };
  const git = (...args) =>
    execFileSync('git', ['-C', dir, '-c', 'core.hooksPath=', ...args], { env, encoding: 'utf8' }).trim();
  git('init', '-q', '-b', 'main');
  fs.writeFileSync(path.join(dir, 'file.txt'), 'v0\n');
  git('add', '-A');
  git('commit', '-q', '-m', 'parent');
  const parentSha = git('rev-parse', 'HEAD');

  fs.writeFileSync(path.join(dir, 'file.txt'), 'v1\n');
  git('add', '-A');
  git('commit', '-q', '-m', 'base');
  const baseSha = git('rev-parse', 'HEAD');
  const baseTree = git('rev-parse', `${baseSha}^{tree}`);

  git('checkout', '-q', '-b', BRANCH, baseSha);
  fs.writeFileSync(path.join(dir, 'CHANGELOG.md'), '## 1.0.1\n');
  git('add', '-A');
  git('commit', '-q', '-m', 'release');
  const prHeadSha = git('rev-parse', 'HEAD');

  git('checkout', '-q', 'main');
  git('merge', '--no-ff', '-q', '-m', 'Merge release', prHeadSha);
  const mergeSha = git('rev-parse', 'HEAD');
  return { dir, parentSha, baseSha, baseTree, prHeadSha, mergeSha };
}

test('pre-API rejections make zero GitHub calls', async () => {
  let calls = 0;
  const github = strictGithub({
    actions: {
      getWorkflowRun: async () => {
        calls += 1;
        return { data: { workflow_id: 10 } };
      },
      listWorkflowRuns: async () => {
        calls += 1;
        return { data: { total_count: 0, workflow_runs: [] }, headers: {} };
      },
    },
  });
  const core = { info: () => {}, warning: () => {} };

  const retry = await verifyReleaseBase({
    github,
    context: baseContext(),
    core,
    gateJob: 'Gate',
    planJob: 'Plan',
    releaseBranch: BRANCH,
    sha: MERGE_SHA,
    attempt: '2',
  });
  assert.equal(retry.proven, false);

  const forkCtx = baseContext();
  forkCtx.payload.pull_request.head.repo.full_name = 'fork/project';
  const fork = await verifyReleaseBase({
    github,
    context: forkCtx,
    core,
    gateJob: 'Gate',
    planJob: 'Plan',
    releaseBranch: BRANCH,
    sha: MERGE_SHA,
    attempt: '1',
  });
  assert.equal(fork.proven, false);

  const badAge = await verifyReleaseBase({
    github,
    context: baseContext(),
    core,
    gateJob: 'Gate',
    planJob: 'Plan',
    releaseBranch: BRANCH,
    maxAgeHours: '999',
    sha: MERGE_SHA,
    attempt: '1',
  });
  assert.equal(badAge.proven, false);

  const wildcard = await verifyReleaseBase({
    github,
    context: baseContext(),
    core,
    gateJob: 'Gate*',
    planJob: 'Plan',
    releaseBranch: BRANCH,
    sha: MERGE_SHA,
    attempt: '1',
  });
  assert.equal(wildcard.proven, false);

  assert.equal(calls, 0);
});

test('shared EvidenceSearch caches getWorkflowRun across mergedPullRequest and stops early on stale base', async () => {
  const repo = makeTempReleaseRepo();
  try {
    const counts = { run: 0, runs: 0, pulls: 0, pr: 0, gitCommit: 0, jobs: 0 };
    const github = strictGithub({
      actions: {
        getWorkflowRun: async () => {
          counts.run += 1;
          return { data: { id: 900, workflow_id: 77 } };
        },
        listWorkflowRuns: async () => {
          counts.runs += 1;
          return { data: { total_count: 0, workflow_runs: [] }, headers: {} };
        },
        listJobsForWorkflowRun: async () => {
          counts.jobs += 1;
          return { data: { total_count: 0, jobs: [] }, headers: {} };
        },
      },
      repos: {
        listPullRequestsAssociatedWithCommit: async () => {
          counts.pulls += 1;
          return { data: [{ id: 10, number: 10 }], headers: {} };
        },
      },
      pulls: {
        get: async () => {
          counts.pr += 1;
          return {
            data: {
              number: 10,
              merged: true,
              merge_commit_sha: repo.baseSha,
              base: { ref: 'main', sha: '0'.repeat(40), repo: { id: 1, full_name: 'org/project' } },
              head: { ref: 'feat/stale', sha: 'e'.repeat(40), repo: { id: 1, full_name: 'org/project' } },
            },
          };
        },
      },
      git: {
        getCommit: async () => {
          counts.gitCommit += 1;
          return { data: { tree: { sha: repo.baseTree } } };
        },
      },
    });
    const ctx = baseContext();
    ctx.sha = repo.mergeSha;
    ctx.payload.pull_request.base.sha = repo.baseSha;
    ctx.payload.pull_request.head.sha = repo.prHeadSha;

    const result = await verifyReleaseBase({
      github,
      context: ctx,
      core: { info: () => {}, warning: () => {} },
      gateJob: 'Gate',
      planJob: 'Plan',
      releaseBranch: BRANCH,
      sha: repo.mergeSha,
      attempt: '1',
      cwd: repo.dir,
      nowMs: Date.parse('2026-12-20T16:00:00Z'),
    });
    assert.equal(result.proven, false);
    assert.equal(counts.run, 1, 'getWorkflowRun must be cached across verifyReleaseBase and mergedPullRequest');
    assert.equal(counts.gitCommit, 0, 'stale-base mismatch must stop before git.getCommit');
    assert.equal(counts.jobs, 0, 'stale-base mismatch must stop before jobs lookup');
  } finally {
    fs.rmSync(repo.dir, { recursive: true, force: true });
  }
});

test('429 rate limit stops further discovery immediately and fails closed', async () => {
  const repo = makeTempReleaseRepo();
  try {
    let callsAfterThrottle = 0;
    const github = strictGithub({
      actions: {
        getWorkflowRun: async () => ({ data: { id: 900, workflow_id: 77 } }),
        listWorkflowRuns: async () => {
          const err = new Error('secondary rate limit');
          err.status = 429;
          throw err;
        },
      },
      repos: {
        listPullRequestsAssociatedWithCommit: async () => {
          callsAfterThrottle += 1;
          return { data: [], headers: {} };
        },
      },
    });
    const ctx = baseContext();
    ctx.sha = repo.mergeSha;
    ctx.payload.pull_request.base.sha = repo.baseSha;
    ctx.payload.pull_request.head.sha = repo.prHeadSha;

    const result = await verifyReleaseBase({
      github,
      context: ctx,
      core: { info: () => {}, warning: () => {} },
      gateJob: 'Gate',
      planJob: 'Plan',
      releaseBranch: BRANCH,
      sha: repo.mergeSha,
      attempt: '1',
      cwd: repo.dir,
      nowMs: Date.parse('2026-12-20T16:00:00Z'),
    });
    assert.equal(result.proven, false);
    assert.equal(callsAfterThrottle, 0);
  } finally {
    fs.rmSync(repo.dir, { recursive: true, force: true });
  }
});
