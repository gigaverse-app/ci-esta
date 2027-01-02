const {evidenceSearch} = require('../resolve-incremental-pr-base/search.cjs');
const {classifyApiError} = require('./decisions.cjs');
const {execFileSync} = require('node:child_process');
const path = require('node:path');

async function hasContradiction(search, context, sha, event, branch) {
  const {data: current} = await search.run(context.runId);
  const runs = await search.runs({workflow_id: current.workflow_id, head_sha: sha, event, branch});
  return runs.some(run => run.id !== context.runId && run.head_sha === sha &&
    run.status === 'completed' && run.conclusion !== 'success');
}

async function mergedPullRequest({github, context, sha, branch, attempt, core, evidenceCache = new Map(), onReason}) {
  const report = (reasonCode, detail) => {
    onReason?.({ checked: false, reason_code: reasonCode, detail });
    return null;
  };
  if (attempt !== 1) return report('rerun_attempt', `attempt ${attempt} executes fresh`);
  if (!/^[0-9a-f]{40}$/.test(sha || '') || !branch) return report('invalid_push_target', 'missing push commit SHA or branch');
  const shortSha = sha.slice(0, 7);
  try {
    const search = evidenceSearch(github, context, evidenceCache);
    if (await hasContradiction(search, context, sha, 'push', branch)) {
      return report('push_contradiction', `a prior completed push run for ${shortSha} on '${branch}' did not succeed`);
    }
    const listed = await search.pullRequests(sha);
    if (!listed.length) {
      return report('no_merged_pr', `no pull request is associated with commit ${shortSha}`);
    }
    const repository = `${context.repo.owner}/${context.repo.repo}`;
    const candidates = [];
    const mismatchReasons = new Set();
    for (const item of listed) {
      const {data: pr} = await search.pullRequest(item.number);
      if (pr.merged !== true) mismatchReasons.add('unmerged_pr');
      else if (pr.merge_commit_sha !== sha) mismatchReasons.add('different_merge_commit');
      else if (pr.base?.ref !== branch || pr.base.repo?.full_name !== repository) mismatchReasons.add('wrong_base_branch');
      else if (pr.head?.repo?.full_name !== repository) mismatchReasons.add('fork_merged_pr');
      else candidates.push(pr);
    }
    if (candidates.length === 1) return candidates[0];
    if (candidates.length > 1) {
      return report('ambiguous_merged_pr', `${candidates.length} merged pull requests matched commit ${shortSha}`);
    }
    if (mismatchReasons.has('fork_merged_pr')) {
      return report('fork_merged_pr', `associated PR for ${shortSha} originated from a fork repository`);
    }
    if (mismatchReasons.has('wrong_base_branch')) {
      return report('wrong_base_branch', `associated PR for ${shortSha} targeted another base branch or repository`);
    }
    if (mismatchReasons.has('different_merge_commit')) {
      return report('different_merge_commit', `associated PR merge commit did not match pushed commit ${shortSha}`);
    }
    return report('unmerged_pr', `associated PR for ${shortSha} is not merged`);
  } catch (error) {
    const code = classifyApiError(error, 'merged_pr_api_error');
    core.warning(
      code === 'permission_denied'
        ? `Merged PR evidence permission denied (${error.message}); grant 'pull-requests: read' and 'actions: read'. Execute fresh validation.`
        : `Merged PR evidence unavailable: ${error.message}; execute fresh validation.`,
    );
    return report(
      code,
      code === 'permission_denied'
        ? `merged PR lookup permission denied (grant 'pull-requests: read' and 'actions: read'): ${error.message}`
        : `merged PR lookup failed (${error.message})`,
    );
  }
}

async function proofTarget({github, context, core, actionPath, paths, hasScopedInputs, sha, attempt, afterMerge, releaseVersion, evidenceCache = new Map()}) {
  const ordinary = {pr:context.payload.pull_request, sha, releaseOnly:false, prReason:null};
  if (attempt !== 1 || !(hasScopedInputs ?? paths.length > 0)) return ordinary;
  const push = afterMerge && context.eventName === 'push' && context.ref?.startsWith('refs/heads/');
  if (push) {
    ordinary.pr = await mergedPullRequest({
      github, context, core, sha,
      branch: context.ref.slice('refs/heads/'.length), attempt, evidenceCache,
      onReason: (reason) => { ordinary.prReason = reason; },
    });
  }
  const pr = ordinary.pr;
  if (releaseVersion && (context.eventName === 'pull_request' || push) &&
      pr?.head.repo.full_name === `${context.repo.owner}/${context.repo.repo}`) {
    try {
      const base = push ? execFileSync('git',['rev-parse',`${sha}^1`],{encoding:'utf8'}).trim() : pr.base.sha;
      const version = JSON.parse(execFileSync('python3', [path.join(actionPath,'release_version.py'),base,sha], {encoding:'utf8'}));
      if (!version.version_only || (!push && await hasContradiction(evidenceSearch(github,context,evidenceCache),context,pr.head.sha,'pull_request',pr.head.ref))) return ordinary;
      let baseReason = null;
      const source = await mergedPullRequest({
        github, context, core, sha: base, branch: pr.base.ref, attempt, evidenceCache,
        onReason: (reason) => { baseReason = reason; },
      });
      if (!source) return {...ordinary, releaseBaseReason: baseReason};
      return {pr:source, sha:base, releaseOnly:true, prReason:null};
    } catch (error) {
      core.warning(`Release version proof unavailable: ${error.message}; execute fresh validation.`);
    }
  }
  return ordinary;
}

module.exports = {mergedPullRequest, proofTarget};
