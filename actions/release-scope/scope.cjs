const { execFileSync } = require('node:child_process');
const path = require('node:path');

const VALID_PROFILES = new Set(['python', 'python-module', 'python-workspace', 'simple', 'services']);
const SHA_RE = /^[0-9a-f]{40}$/;
const BRANCH_RE = /^[^\s\x00-\x1f\x7f]+$/;
const SEMVER_RE = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/;
const BUILTIN_OVERRIDE_PREFIX = 'test:';

function parseOverrideEntries(raw, inputName) {
  if (raw === undefined || raw === null || raw === '') {
    return { ok: [] };
  }
  if (typeof raw !== 'string') {
    return { error: `${inputName} must be a newline-separated string` };
  }
  const entries = [];
  for (const line of raw.split(/\r?\n/)) {
    const normalized = line.trim().toLowerCase();
    if (normalized) entries.push(normalized);
  }
  return { ok: entries };
}

function parseOverrideConfig({ overrideLabels, overrideLabelPrefixes } = {}) {
  const exact = parseOverrideEntries(overrideLabels, 'override-labels');
  if (exact.error) return exact;
  const prefixes = parseOverrideEntries(overrideLabelPrefixes, 'override-label-prefixes');
  if (prefixes.error) return prefixes;
  // INVARIANT: test:* is always enforced as a non-optional override prefix regardless of caller inputs.
  const allPrefixes = Array.from(new Set([BUILTIN_OVERRIDE_PREFIX, ...prefixes.ok]));
  return {
    ok: {
      exactLabels: new Set(exact.ok),
      prefixes: allPrefixes,
    },
  };
}

function hasOverrideLabel(labels, rules = parseOverrideConfig().ok) {
  if (!Array.isArray(labels)) return true;
  const { exactLabels, prefixes } = rules;
  for (const label of labels) {
    if (!label || typeof label.name !== 'string') return true;
    const normalized = label.name.trim().toLowerCase();
    // INVARIANT: Any test:* label or configured override exact label/prefix forces normal CI.
    if (!normalized || exactLabels.has(normalized)) return true;
    if (prefixes.some((prefix) => normalized.startsWith(prefix))) return true;
  }
  return false;
}

function isSameRepository(pr, repository) {
  if (!pr?.base?.repo || !pr?.head?.repo) return false;
  if (pr.base.repo.full_name !== repository || pr.head.repo.full_name !== repository) return false;
  if (pr.base.repo.id !== undefined || pr.head.repo.id !== undefined) {
    if (pr.base.repo.id !== pr.head.repo.id) return false;
  }
  return true;
}

function reject(core, reason, warn = false) {
  if (warn) {
    core?.warning?.(`Release scope fell back to normal CI: ${reason}`);
  } else {
    core?.info?.(`Release scope is not release-only: ${reason}`);
  }
  return { releaseOnly: false, version: '', reason };
}

function validateEventPayload({
  context,
  profile,
  branch,
  sha,
  attempt,
  overrideLabels,
  overrideLabelPrefixes,
}) {
  if (typeof profile !== 'string' || !VALID_PROFILES.has(profile)) {
    return { error: `unsupported profile ${JSON.stringify(profile)}` };
  }
  if (typeof branch !== 'string' || !BRANCH_RE.test(branch)) {
    return { error: 'expected branch input must be a non-empty exact branch ref' };
  }
  const overrideConfig = parseOverrideConfig({ overrideLabels, overrideLabelPrefixes });
  if (overrideConfig.error) {
    return { error: overrideConfig.error };
  }
  const overrideRules = overrideConfig.ok;
  // INVARIANT: Only first-attempt pull_request runs are eligible; reruns and non-PR triggers run normal CI.
  if (context?.eventName !== 'pull_request') {
    return { error: `event ${JSON.stringify(context?.eventName)} is not pull_request` };
  }
  if (String(attempt) !== '1') {
    return { error: `run attempt ${JSON.stringify(attempt)} is not first attempt` };
  }

  const owner = context?.repo?.owner;
  const repo = context?.repo?.repo;
  if (typeof owner !== 'string' || !owner || typeof repo !== 'string' || !repo) {
    return { error: 'missing repository context' };
  }
  const repository = `${owner}/${repo}`;
  const payloadPr = context?.payload?.pull_request;
  const prNumber = payloadPr?.number;
  if (!Number.isInteger(prNumber) || prNumber <= 0) {
    return { error: 'missing pull request number' };
  }

  const expectedRef = `refs/pull/${prNumber}/merge`;
  if (context?.ref !== expectedRef) {
    return { error: `workflow ref ${JSON.stringify(context?.ref)} is not ${expectedRef}` };
  }

  const mergeSha = sha || context?.sha;
  const expectedBaseSha = payloadPr?.base?.sha;
  const expectedHeadSha = payloadPr?.head?.sha;
  const payloadDefaultBranch = context?.payload?.repository?.default_branch;
  if (!SHA_RE.test(mergeSha || '') || !SHA_RE.test(expectedBaseSha || '') || !SHA_RE.test(expectedHeadSha || '')) {
    return { error: 'missing or invalid base/merge/head SHA' };
  }
  if (typeof payloadDefaultBranch !== 'string' || !BRANCH_RE.test(payloadDefaultBranch)) {
    return { error: 'missing default branch in repository payload' };
  }

  // INVARIANT: Reject forks, wrong head/base refs, and payload/event override labels before querying GitHub.
  if (!isSameRepository(payloadPr, repository)) {
    return { error: 'pull request is not same-repository' };
  }
  if (payloadPr.base?.ref !== payloadDefaultBranch) {
    return { error: `pull request targets ${payloadPr.base?.ref}, not default branch ${payloadDefaultBranch}` };
  }
  if (payloadPr.head?.ref !== branch) {
    return { error: `pull request head ref ${payloadPr.head?.ref} does not match ${branch}` };
  }
  const hasEventLabel = context?.payload?.label !== undefined && context.payload.label !== null;
  if (
    hasOverrideLabel(payloadPr.labels, overrideRules) ||
    (hasEventLabel && hasOverrideLabel([context.payload.label], overrideRules))
  ) {
    return { error: 'pull request payload carries an override label' };
  }

  return {
    ok: {
      owner,
      repo,
      repository,
      prNumber,
      mergeSha,
      expectedBaseSha,
      expectedHeadSha,
      payloadDefaultBranch,
      overrideRules,
    },
  };
}

async function verifyLivePullRequest({
  github,
  owner,
  repo,
  repository,
  prNumber,
  mergeSha,
  expectedBaseSha,
  expectedHeadSha,
  payloadDefaultBranch,
  branch,
  overrideRules,
}) {
  // INVARIANT: Re-verify live repository, PR, and default-branch tip against exact event SHAs to block stale runs.
  let pull;
  let branchData;
  try {
    const [pullResp, branchResp] = await Promise.all([
      github.rest.pulls.get({ owner, repo, pull_number: prNumber }),
      github.rest.repos.getBranch({ owner, repo, branch: payloadDefaultBranch }),
    ]);
    pull = pullResp?.data;
    branchData = branchResp?.data;
  } catch (error) {
    return { error: `GitHub verification unavailable (${error.message})`, warn: true };
  }

  if (pull?.base?.repo?.default_branch !== payloadDefaultBranch) {
    return { error: 'live default branch does not match event payload' };
  }
  if (pull?.state !== 'open' || pull?.merged !== false) {
    return { error: `live pull request state is ${JSON.stringify(pull?.state)}` };
  }
  if (!isSameRepository(pull, repository)) {
    return { error: 'live pull request is not same-repository' };
  }
  if (pull.base?.ref !== payloadDefaultBranch) {
    return { error: 'live pull request does not target the default branch' };
  }
  if (pull.head?.ref !== branch) {
    return { error: 'live pull request head ref changed' };
  }
  if (pull.head?.sha !== expectedHeadSha) {
    return { error: 'pull request head SHA is stale' };
  }
  if (pull.base?.sha !== expectedBaseSha) {
    return { error: 'pull request base SHA is stale' };
  }
  if (pull.merge_commit_sha !== mergeSha) {
    return { error: 'pull request merge commit SHA is stale or unavailable' };
  }
  if (pull.mergeable !== true) {
    return { error: 'pull request is not cleanly mergeable' };
  }
  if (branchData?.commit?.sha !== expectedBaseSha) {
    return { error: 'default branch advanced past pull request merge base' };
  }
  // INVARIANT: Re-check override labels on live PR state to catch labels added after workflow trigger.
  if (hasOverrideLabel(pull.labels, overrideRules)) {
    return { error: 'live pull request carries an override label' };
  }
  return { ok: true };
}

function runReleaseClassifier({ actionPath, pythonCommand, cwd, baseSha, mergeSha, prHeadSha, profile }) {
  // INVARIANT: Reuse release_version.py for the checked-out merge tree without duplicating classification logic.
  const classifier = path.resolve(actionPath, '../resolve-lane-evidence/release_version.py');
  try {
    const stdout = execFileSync(
      pythonCommand,
      [classifier, baseSha, mergeSha, '--profile', profile, '--pr-head', prHeadSha],
      { encoding: 'utf8', cwd, stdio: ['ignore', 'pipe', 'pipe'] },
    );
    const parsed = JSON.parse(stdout);
    if (parsed?.version_only !== true) {
      return { error: `git diff did not match strict ${profile} release-only rules` };
    }
    // INVARIANT: Emit the classifier-proven canonical version only for a single-version release.
    if (profile !== 'services') {
      if (typeof parsed.version !== 'string' || !SEMVER_RE.test(parsed.version)) {
        return { error: 'release classifier did not return a canonical version', warn: true };
      }
      return { ok: true, version: parsed.version };
    }
    return { ok: true, version: '' };
  } catch (error) {
    return { error: `release classifier failed (${error.message})`, warn: true };
  }
}

async function classifyReleaseScope({
  github,
  context,
  core,
  actionPath = __dirname,
  profile,
  branch,
  sha,
  attempt,
  overrideLabels,
  overrideLabelPrefixes,
  pythonCommand = process.platform === 'win32' ? 'python' : 'python3',
  cwd = process.cwd(),
}) {
  try {
    const checked = validateEventPayload({
      context,
      profile,
      branch,
      sha,
      attempt,
      overrideLabels,
      overrideLabelPrefixes,
    });
    if (checked.error) return reject(core, checked.error);

    const live = await verifyLivePullRequest({ github, ...checked.ok, branch });
    if (live.error) return reject(core, live.error, live.warn);

    const classified = runReleaseClassifier({
      actionPath,
      pythonCommand,
      cwd,
      baseSha: checked.ok.expectedBaseSha,
      mergeSha: checked.ok.mergeSha,
      prHeadSha: checked.ok.expectedHeadSha,
      profile,
    });
    if (classified.error) return reject(core, classified.error, classified.warn);

    core?.info?.(`Verified ${profile} release-only pull request #${checked.ok.prNumber} on ${branch}`);
    return {
      releaseOnly: true,
      version: classified.version,
      reason: `verified ${profile} release-only pull request`,
    };
  } catch (error) {
    return reject(core, `unexpected error (${error.message})`, true);
  }
}

module.exports = { classifyReleaseScope, hasOverrideLabel, isSameRepository, parseOverrideConfig };
