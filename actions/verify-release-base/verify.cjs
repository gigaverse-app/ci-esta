'use strict';

const { execFileSync } = require('node:child_process');
const { evidenceSearch, matchesJobPattern, newestFirst } = require('../resolve-incremental-pr-base/search.cjs');
const { mergedPullRequest } = require('../resolve-lane-evidence/merged.cjs');
const { parseMaxAgeHours, MAX_BOUNDED_AGE_HOURS } = require('../resolve-lane-evidence/decisions.cjs');

const SHA_RE = /^[0-9a-f]{40}$/;
const BRANCH_RE = /^[^\s\x00-\x1f\x7f]+$/;
const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;
const ISO_TZ_RE = /(?:Z|[+-]\d{2}:\d{2})$/;
const HOUR_MS = 3600 * 1000;
// Each commit costs several API reads, so a long unproven stretch runs normal CI instead.
const MAX_RECHECK_COMMITS = 5;
const IGNORED_CONCLUSIONS = new Set(['cancelled', 'skipped']);
const DIRECT_BASE_EVENTS = new Set(['push', 'schedule', 'workflow_dispatch']);
const HARDENED_GIT_ENV = {
  GIT_NO_LAZY_FETCH: '1',
  GIT_ALLOW_PROTOCOL: '',
  GIT_TERMINAL_PROMPT: '0',
};

function sanitizeReason(reason) {
  return String(reason || 'base validation not proven').replace(/[\r\n]+/g, ' ').trim();
}

function failClosed(core, reason, warn = false) {
  const clean = sanitizeReason(reason);
  if (warn) {
    core?.warning?.(`Release base validation fell back to normal CI: ${clean}`);
  } else {
    core?.info?.(`Release base validation not proven: ${clean}`);
  }
  return { proven: false, proofRunId: '', reason: clean };
}

function shortSha(sha) {
  return typeof sha === 'string' && sha ? sha.slice(0, 10) : 'unknown';
}

function parseIsoTimestampMs(value) {
  if (typeof value !== 'string' || !ISO_TZ_RE.test(value.trim())) return null;
  const ms = Date.parse(value.trim());
  return Number.isFinite(ms) ? ms : null;
}

function runGit(cwd, args) {
  return execFileSync('git', ['--no-replace-objects', ...args], {
    cwd,
    encoding: 'utf8',
    env: { ...process.env, ...HARDENED_GIT_ENV },
    stdio: ['ignore', 'pipe', 'pipe'],
    timeout: 30000,
    windowsHide: true,
  }).trim();
}

function isSameRepository(pr, repository) {
  if (!pr?.base?.repo || !pr?.head?.repo) return false;
  if (pr.base.repo.full_name !== repository || pr.head.repo.full_name !== repository) return false;
  if (pr.base.repo.id !== undefined || pr.head.repo.id !== undefined) {
    if (pr.base.repo.id !== pr.head.repo.id) return false;
  }
  return true;
}

function validateJobName(name, label) {
  if (typeof name !== 'string' || !name.trim() || CONTROL_CHAR_RE.test(name) || name.includes('*')) {
    return `${label} must be a non-empty exact job name without wildcards`;
  }
  return null;
}

function validateInputsAndContext({ context, gateJob, planJob, baseBranch, releaseBranch, maxAgeHours, sha, attempt }) {
  const gateError = validateJobName(gateJob, 'gate-job');
  if (gateError) return { error: gateError };
  const planError = validateJobName(planJob, 'plan-job');
  if (planError) return { error: planError };
  if (gateJob.trim() === planJob.trim()) return { error: 'gate-job and plan-job must be distinct' };

  const normalizedMaxAge = maxAgeHours === undefined || maxAgeHours === '' ? MAX_BOUNDED_AGE_HOURS : maxAgeHours;
  const freshness = parseMaxAgeHours(normalizedMaxAge);
  if (!freshness.ok) return { error: freshness.reason };

  if (baseBranch && (typeof baseBranch !== 'string' || !BRANCH_RE.test(baseBranch))) {
    return { error: 'base-branch must be a valid branch ref' };
  }
  if (releaseBranch && (typeof releaseBranch !== 'string' || !BRANCH_RE.test(releaseBranch))) {
    return { error: 'release-branch must be a valid branch ref' };
  }

  // ENFORCEMENT (I1): Only first-attempt same-repository pull_request merge runs may skip validation.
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
  if (!Number.isInteger(context?.runId) || context.runId <= 0) {
    return { error: 'missing valid current workflow run id' };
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
  if (!isSameRepository(payloadPr, repository)) {
    return { error: 'pull request is not same-repository' };
  }

  const payloadDefaultBranch = context?.payload?.repository?.default_branch;
  if (baseBranch && payloadDefaultBranch && baseBranch !== payloadDefaultBranch) {
    return { error: `base-branch '${baseBranch}' does not match repository default branch '${payloadDefaultBranch}'` };
  }
  const expectedBaseBranch = baseBranch || payloadDefaultBranch;
  if (typeof expectedBaseBranch !== 'string' || !BRANCH_RE.test(expectedBaseBranch)) {
    return { error: 'missing default branch in repository context' };
  }
  if (payloadPr.base?.ref !== expectedBaseBranch) {
    return { error: `pull request targets '${payloadPr.base?.ref}', not '${expectedBaseBranch}'` };
  }

  const currentHeadRef = payloadPr.head?.ref;
  if (typeof currentHeadRef !== 'string' || !BRANCH_RE.test(currentHeadRef)) {
    return { error: 'missing pull request head ref' };
  }
  if (releaseBranch && currentHeadRef !== releaseBranch) {
    return { error: `pull request head ref '${currentHeadRef}' does not match '${releaseBranch}'` };
  }

  const mergeSha = sha || context?.sha;
  const expectedBaseSha = payloadPr.base?.sha;
  const expectedHeadSha = payloadPr.head?.sha;
  if (!SHA_RE.test(mergeSha || '') || !SHA_RE.test(expectedBaseSha || '') || !SHA_RE.test(expectedHeadSha || '')) {
    return { error: 'missing or invalid base, merge, or head SHA' };
  }

  const excludedReleaseBranches = new Set([currentHeadRef]);
  if (releaseBranch) excludedReleaseBranches.add(releaseBranch);

  return {
    ok: {
      gateJob: gateJob.trim(),
      planJob: planJob.trim(),
      repository,
      expectedBaseBranch,
      excludedReleaseBranches,
      mergeSha,
      expectedBaseSha,
      expectedHeadSha,
      maxAgeHours: freshness.hours,
    },
  };
}

function inspectMergeCheckout(cwd, { mergeSha, expectedBaseSha, expectedHeadSha }) {
  // ENFORCEMENT (I2): Checked-out HEAD must be the exact two-parent PR merge [merge, base, head].
  const headSha = runGit(cwd, ['rev-parse', '--verify', 'HEAD']);
  if (headSha !== mergeSha) {
    return { error: `checked-out HEAD (${shortSha(headSha)}) does not match tested merge (${shortSha(mergeSha)})` };
  }
  const parts = runGit(cwd, ['rev-list', '--parents', '-n', '1', 'HEAD']).split(/\s+/);
  if (parts.length !== 3 || parts[0] !== mergeSha) {
    return { error: 'HEAD is not a two-parent PR merge commit' };
  }
  const [, baseSha, prHeadSha] = parts;
  if (!SHA_RE.test(baseSha) || !SHA_RE.test(prHeadSha)) {
    return { error: 'invalid merge parent SHAs' };
  }
  if (baseSha !== expectedBaseSha) {
    return { error: `checked-out merge HEAD^1 (${shortSha(baseSha)}) does not match PR base (${shortSha(expectedBaseSha)})` };
  }
  if (prHeadSha !== expectedHeadSha) {
    return { error: `checked-out merge HEAD^2 (${shortSha(prHeadSha)}) does not match PR head (${shortSha(expectedHeadSha)})` };
  }
  return { ok: { baseSha, prHeadSha } };
}

function inspectBaseCommit(cwd, baseSha) {
  let baseParentSha;
  let baseParentIso;
  let baseTreeSha;
  try {
    baseParentSha = runGit(cwd, ['rev-parse', '--verify', `${baseSha}^1`]);
    baseParentIso = runGit(cwd, ['show', '-s', '--format=%cI', baseParentSha]);
    baseTreeSha = runGit(cwd, ['rev-parse', '--verify', `${baseSha}^{tree}`]);
  } catch {
    return { error: `base commit ${shortSha(baseSha)} has no verifiable local parent or tree (fetch-depth >= 3 required)` };
  }
  const baseParentTimeMs = parseIsoTimestampMs(baseParentIso);
  if (!SHA_RE.test(baseParentSha) || !SHA_RE.test(baseTreeSha) || baseParentTimeMs === null) {
    return { error: `could not verify parent commit metadata for base ${shortSha(baseSha)}` };
  }
  return { ok: { baseParentSha, baseParentTimeMs, baseTreeSha } };
}

function sortedConclusiveRuns(runs) {
  const conclusive = runs.filter(
    (run) => run.status === 'completed' && !IGNORED_CONCLUSIONS.has(run.conclusion),
  );
  if (!conclusive.length) return { runs: [], error: null };
  for (const run of conclusive) {
    if (parseIsoTimestampMs(run.updated_at || run.created_at) === null) {
      return { runs: [], error: `run ${run.id} has an unparseable completion timestamp` };
    }
  }
  conclusive.sort(newestFirst);
  return { runs: conclusive, error: null };
}

function latestConclusiveRun(runs) {
  const { runs: sorted, error } = sortedConclusiveRuns(runs);
  return { run: sorted[0] || null, error };
}

function checkJobFreshness(run, requiredJobs, maxAgeHours, nowMs) {
  const times = requiredJobs.map((job) => parseIsoTimestampMs(job.completed_at));
  if (times.some((ms) => ms === null)) {
    return `run ${run.id} lacks verifiable completion timestamps`;
  }
  const oldest = Math.min(...times);
  const newest = Math.max(...times);
  if (newest > nowMs) {
    return `run ${run.id} has a future completion timestamp`;
  }
  if (nowMs - oldest > maxAgeHours * HOUR_MS) {
    return `run ${run.id} exceeded ${maxAgeHours}h freshness window`;
  }
  return null;
}

function verifyRequiredJobs(jobs, { gateJob, planJob, ownerMarker, allowWaivedPlan = false }) {
  const gateJobs = jobs.filter((job) => typeof job.name === 'string' && matchesJobPattern(job.name, gateJob));
  const planJobs = jobs.filter((job) => typeof job.name === 'string' && matchesJobPattern(job.name, planJob));
  const contradicted = [...gateJobs, ...planJobs].some(
    (job) => job.status === 'completed' && job.conclusion !== 'success' && !IGNORED_CONCLUSIONS.has(job.conclusion),
  );
  if (contradicted) {
    return { ok: false, contradicted: true, reason: `required job failed in candidate run` };
  }
  if (gateJobs.length !== 1 || gateJobs[0].status !== 'completed' || gateJobs[0].conclusion !== 'success') {
    return { ok: false, contradicted: false, reason: `lacks unique passing '${gateJob}' job` };
  }
  const waivedPlan = allowWaivedPlan && planJobs[0]?.conclusion === 'skipped';
  if (planJobs.length !== 1 || planJobs[0].status !== 'completed' || (planJobs[0].conclusion !== 'success' && !waivedPlan)) {
    return { ok: false, contradicted: false, reason: `lacks unique passing '${planJob}' job` };
  }
  // Suffix matches are safe only when the same reusable workflow owns both jobs.
  if (planJobs[0].name.slice(0, -planJob.length) !== gateJobs[0].name.slice(0, -gateJob.length)) {
    return { ok: false, contradicted: true, reason: 'planner and gate have different workflow prefixes' };
  }
  // A skipped planner has no steps, so it has no ownership marker to check.
  if (waivedPlan) return { ok: true, contradicted: false, jobs: [gateJobs[0]] };
  // ENFORCEMENT (I5): Merged-PR proof binds the passing planner job to the exact PR number and head SHA.
  if (ownerMarker !== null) {
    const steps = planJobs[0].steps;
    const hasMarker = Array.isArray(steps) && steps.some(
      (step) => step && step.name === ownerMarker && step.conclusion === 'success',
    );
    if (!hasMarker) {
      return { ok: false, contradicted: false, reason: `planner '${planJob}' lacks successful ownership marker '${ownerMarker}'` };
    }
  }
  return { ok: true, contradicted: false, jobs: [planJobs[0], gateJobs[0]] };
}

function couldBelongToRepo(run, repository) {
  return !run?.head_repository?.full_name || run.head_repository.full_name === repository;
}

async function findCurrentHeadContradiction(search, context, workflowId, prHeadSha, repository) {
  const runs = await search.runs({ workflow_id: workflowId, head_sha: prHeadSha, event: 'pull_request' });
  // ENFORCEMENT (I3): Any prior non-ignored, non-success run on this release PR head prevents reuse.
  const failed = runs.find(
    (run) =>
      run.id !== context.runId &&
      run.workflow_id === workflowId &&
      run.head_sha === prHeadSha &&
      couldBelongToRepo(run, repository) &&
      run.status === 'completed' &&
      run.conclusion !== 'success' &&
      !IGNORED_CONCLUSIONS.has(run.conclusion),
  );
  if (failed) {
    return `current PR head ${shortSha(prHeadSha)} has prior ${failed.conclusion || 'unsuccessful'} run ${failed.id}`;
  }
  return null;
}

async function verifyDirectBaseRun(
  search,
  context,
  workflowId,
  { baseSha, repository, expectedBaseBranch, gateJob, planJob, maxAgeHours },
) {
  const directRuns = await search.runs({ workflow_id: workflowId, head_sha: baseSha });
  const defaultBranchRuns = directRuns.filter(
    (run) =>
      run.id !== context.runId &&
      run.workflow_id === workflowId &&
      run.head_sha === baseSha &&
      run.head_branch === expectedBaseBranch &&
      couldBelongToRepo(run, repository) &&
      DIRECT_BASE_EVENTS.has(run.event),
  );
  const { runs: conclusiveDirect, error: timestampError } = sortedConclusiveRuns(defaultBranchRuns);
  if (timestampError) return { decided: true, proven: false, proofRunId: '', reason: timestampError };
  if (!conclusiveDirect.length) return { decided: false };

  // ENFORCEMENT (I4): Walk conclusive default-branch runs newest-first. A failing or rerun
  // default-branch run on baseSha is a hard stop and never falls through to an older PR; a
  // newer run that skipped plan/gate jobs cannot mask an older direct failure on baseSha.
  for (const candidate of conclusiveDirect) {
    if (!candidate.head_repository?.full_name) {
      return { decided: true, proven: false, proofRunId: '', reason: 'unverified default-branch run owner' };
    }
    if (candidate.conclusion !== 'success') {
      return {
        decided: true,
        proven: false,
        proofRunId: '',
        reason: `direct default-branch run ${candidate.id} on ${shortSha(baseSha)} concluded ${candidate.conclusion}`,
      };
    }
    if (candidate.run_attempt !== 1) {
      return {
        decided: true,
        proven: false,
        proofRunId: '',
        reason: `direct default-branch run ${candidate.id} on ${shortSha(baseSha)} is attempt ${candidate.run_attempt} (first attempt required)`,
      };
    }

    const jobs = await search.jobs(candidate.id, 1);
    const jobCheck = verifyRequiredJobs(jobs, { gateJob, planJob, ownerMarker: null });
    if (jobCheck.contradicted) {
      return {
        decided: true,
        proven: false,
        proofRunId: '',
        reason: `direct default-branch run ${candidate.id} on ${shortSha(baseSha)} had conflicting planner or gate evidence`,
      };
    }
    if (!jobCheck.ok) {
      continue;
    }

    const freshnessError = checkJobFreshness(candidate, jobCheck.jobs, maxAgeHours, search.nowMs);
    if (freshnessError) {
      return { decided: true, proven: false, proofRunId: '', reason: `direct default-branch ${freshnessError}` };
    }

    return {
      decided: true,
      proven: true,
      proofRunId: String(candidate.id),
      reason: `direct ${candidate.event} run ${candidate.id} on ${expectedBaseBranch} (${shortSha(baseSha)}) passed '${planJob}' and '${gateJob}'`,
    };
  }
  return { decided: false };
}

async function verifyMergedSourcePr({
  github,
  context,
  core,
  cwd,
  search,
  evidenceCache,
  workflowId,
  baseSha,
  repository,
  expectedBaseBranch,
  excludedReleaseBranches,
  gateJob,
  planJob,
  maxAgeHours,
  recheckParent,
}) {
  const baseInfo = inspectBaseCommit(cwd, baseSha);
  if (baseInfo.error) return failClosed(core, baseInfo.error);
  const { baseParentSha, baseParentTimeMs, baseTreeSha } = baseInfo.ok;

  // Reuse the single canonical merged-PR discovery owner from resolve-lane-evidence/merged.cjs.
  let mergedReason = null;
  const sourcePr = await mergedPullRequest({
    github,
    context,
    sha: baseSha,
    branch: expectedBaseBranch,
    attempt: 1,
    core,
    evidenceCache,
    onReason: (reason) => {
      mergedReason = reason;
    },
  });
  if (!sourcePr) {
    return failClosed(core, mergedReason?.detail || `no unique same-repository merged PR found for base ${shortSha(baseSha)}`);
  }

  if (!isSameRepository(sourcePr, repository)) {
    return failClosed(core, `source PR #${sourcePr.number} failed same-repository verification`);
  }
  // ENFORCEMENT (I6): A release PR's run may have waived every test lane, so it never proves its
  // commit. A recheck may only step over it: the release diff then stays in the rechecked range.
  const isRelease = excludedReleaseBranches.has(sourcePr.head?.ref);
  const chained = `source PR #${sourcePr.number} is a chained release PR on '${sourcePr.head?.ref}'`;
  if (isRelease && recheckParent !== true) return failClosed(core, chained);
  const sourceHeadSha = sourcePr.head?.sha;
  const sourceHeadRef = sourcePr.head?.ref;
  if (!SHA_RE.test(sourceHeadSha || '') || typeof sourceHeadRef !== 'string' || !sourceHeadRef) {
    return failClosed(core, `source PR #${sourcePr.number} has invalid head metadata`);
  }

  // A stale squash cannot prove the current base. Only an explicit request for a
  // new comparison range warrants checking its run and then the actual parent.
  const stale = sourcePr.base?.sha !== baseParentSha;
  const mismatch = `source PR #${sourcePr.number} base (${shortSha(sourcePr.base?.sha)}) differs from ${shortSha(baseSha)}^1 (${shortSha(baseParentSha)})`;
  if (stale && (recheckParent !== true || !SHA_RE.test(sourcePr.base?.sha || ''))) return failClosed(core, mismatch);

  if (!stale) {
    // Only an identical source tree can justify skipping validation.
    const sourceCommit = await search.read(`git-commit:${sourceHeadSha}`, () =>
      search.request('git-commit', github.rest.git.getCommit, { commit_sha: sourceHeadSha }),
    );
    const sourceTreeSha = sourceCommit?.data?.tree?.sha;
    if (!SHA_RE.test(sourceTreeSha || '') || sourceTreeSha !== baseTreeSha) {
      return failClosed(core, `source PR #${sourcePr.number} head tree differs from release base ${shortSha(baseSha)}`);
    }
  }

  const sourceRuns = await search.runs({ workflow_id: workflowId, head_sha: sourceHeadSha, event: 'pull_request' });
  const branchRuns = sourceRuns.filter(
    (run) =>
      run.id !== context.runId &&
      run.workflow_id === workflowId &&
      run.head_sha === sourceHeadSha &&
      run.head_branch === sourceHeadRef &&
      couldBelongToRepo(run, repository),
  );
  const { run: latestSource, error: timestampError } = latestConclusiveRun(branchRuns);
  if (timestampError) return failClosed(core, timestampError);
  if (!latestSource || latestSource.conclusion !== 'success') {
    return failClosed(
      core,
      latestSource
        ? `source PR #${sourcePr.number} latest run ${latestSource.id} concluded ${latestSource.conclusion}`
        : `source PR #${sourcePr.number} head ${shortSha(sourceHeadSha)} has no passing run of this workflow`,
    );
  }
  if (!latestSource.head_repository?.full_name) {
    return failClosed(core, 'unverified source run owner');
  }
  if (latestSource.run_attempt !== 1) {
    return failClosed(
      core,
      `source PR #${sourcePr.number} latest run ${latestSource.id} is attempt ${latestSource.run_attempt} (first attempt required)`,
    );
  }
  // GitHub lists the PR open on the run's branch now, not the one it ran for. Release Please reuses
  // its branch, so a merged release PR's run names the next release PR, which has another head.
  const branchReused = (item) =>
    isRelease && item?.head?.ref === sourceHeadRef && SHA_RE.test(item.head.sha || '') && item.head.sha !== sourceHeadSha;
  if (
    Array.isArray(latestSource.pull_requests) &&
    latestSource.pull_requests.length > 0 &&
    !latestSource.pull_requests.some((item) => item?.number === sourcePr.number || branchReused(item))
  ) {
    return failClosed(core, `source run ${latestSource.id} is associated with a different PR than #${sourcePr.number}`);
  }

  const runCreatedMs = parseIsoTimestampMs(latestSource.created_at);
  if (runCreatedMs === null || (!stale && runCreatedMs < baseParentTimeMs)) {
    return failClosed(
      core,
      `source PR #${sourcePr.number} run ${latestSource.id} predates parent commit ${shortSha(baseParentSha)}`,
    );
  }

  const jobs = await search.jobs(latestSource.id, 1);
  const ownerMarker = `PR evidence #${sourcePr.number} head ${sourceHeadSha}`;
  const jobCheck = verifyRequiredJobs(jobs, { gateJob, planJob, ownerMarker, allowWaivedPlan: isRelease });
  if (!jobCheck.ok) {
    return failClosed(core, `source PR #${sourcePr.number} run ${latestSource.id} ${jobCheck.reason}`);
  }

  const freshnessError = checkJobFreshness(latestSource, jobCheck.jobs, maxAgeHours, search.nowMs);
  if (freshnessError) {
    return failClosed(core, `source PR #${sourcePr.number} ${freshnessError}`);
  }

  if (stale || isRelease) {
    return { ...failClosed(core, isRelease ? chained : mismatch), candidateParent: baseParentSha };
  }

  const reason = sanitizeReason(
    `source PR #${sourcePr.number} run ${latestSource.id} validated ${shortSha(baseSha)} ('${planJob}' and '${gateJob}')`,
  );
  core?.info?.(`Validation proven: ${reason}`);
  return { proven: true, proofRunId: String(latestSource.id), reason };
}

async function verifyCommit(inputs) {
  const { search, context, workflowId, core } = inputs;
  const direct = await verifyDirectBaseRun(search, context, workflowId, inputs);
  if (!direct.decided) return verifyMergedSourcePr(inputs);
  if (!direct.proven) return failClosed(core, direct.reason);
  const reason = sanitizeReason(direct.reason);
  core?.info?.(`Validation proven: ${reason}`);
  return { proven: true, proofRunId: direct.proofRunId, reason };
}

async function verifyReleaseBase({
  github,
  context,
  core,
  gateJob,
  planJob,
  baseBranch = '',
  releaseBranch = '',
  maxAgeHours = MAX_BOUNDED_AGE_HOURS,
  sha = '',
  attempt = '',
  cwd = process.cwd(),
  nowMs = Date.now(),
  recheckParent = false,
  evidenceCache = new Map(),
}) {
  let search = null;
  let checkedJobs = [];
  try {
    const validated = validateInputsAndContext({
      context,
      gateJob,
      planJob,
      baseBranch,
      releaseBranch,
      maxAgeHours,
      sha,
      attempt,
    });
    if (validated.error) return failClosed(core, validated.error);
    const config = validated.ok;
    checkedJobs = [config.planJob, config.gateJob];

    const mergeInfo = inspectMergeCheckout(cwd, config);
    if (mergeInfo.error) return failClosed(core, mergeInfo.error);
    const { baseSha, prHeadSha } = mergeInfo.ok;

    search = evidenceSearch(github, context, evidenceCache, nowMs);
    const { data: currentRun } = await search.run(context.runId);
    const workflowId = currentRun?.workflow_id;
    if (!Number.isInteger(workflowId)) {
      return failClosed(core, `unable to resolve workflow_id for run ${context.runId}`, true);
    }

    const headContradiction = await findCurrentHeadContradiction(
      search,
      context,
      workflowId,
      prHeadSha,
      config.repository,
    );
    if (headContradiction) return failClosed(core, headContradiction);

    const inputs = {
      github, context, core, cwd, search, evidenceCache, workflowId,
      repository: config.repository,
      expectedBaseBranch: config.expectedBaseBranch,
      excludedReleaseBranches: config.excludedReleaseBranches,
      gateJob: config.gateJob,
      planJob: config.planJob,
      maxAgeHours: config.maxAgeHours,
    };
    const result = await verifyCommit({ ...inputs, baseSha, recheckParent });
    if (!result.candidateParent) return result;

    // A caller that tests the PR head must have the same base and tree as the
    // classified merge.
    const lineage = runGit(cwd, ['rev-list', '--parents', '-n', '1', prHeadSha]);
    if (lineage !== `${prHeadSha} ${baseSha}` ||
        runGit(cwd, ['rev-parse', 'HEAD^{tree}']) !== runGit(cwd, ['rev-parse', `${prHeadSha}^{tree}`])) {
      return failClosed(core, 'release head must directly follow its base and match the merge tree for revalidation');
    }
    // ENFORCEMENT (I6): Walk first parents to the nearest proven commit. Only a squash whose
    // own PR passed cleanly on an older base, or a cleanly landed release PR, has a
    // candidateParent; any other doubt, or the bound, ends the walk. An ancestor's success
    // never becomes proof for the release base.
    let { reason, candidateParent } = result;
    for (let behind = 1; behind <= MAX_RECHECK_COMMITS; behind += 1) {
      const ancestor = await verifyCommit({
        ...inputs, baseSha: candidateParent, recheckParent: behind < MAX_RECHECK_COMMITS,
      });
      if (ancestor.proven) {
        reason = `${reason}. Recheck changes since ${candidateParent} (run ${ancestor.proofRunId})`;
        core?.info?.(reason);
        return { proven: false, proofRunId: '', recheckBase: candidateParent, reason };
      }
      reason = `${reason}. Parent unverified: ${ancestor.reason}`;
      if (!ancestor.candidateParent) break;
      candidateParent = ancestor.candidateParent;
    }
    return failClosed(core, reason);
  } catch (error) {
    return failClosed(core, `base validation proof unavailable (${error.message})`, true);
  } finally {
    if (search && core?.info) {
      search.audit(core, 'verify-release-base', checkedJobs);
    }
  }
}

module.exports = {
  verifyReleaseBase,
  validateInputsAndContext,
  verifyRequiredJobs,
  latestConclusiveRun,
  parseIsoTimestampMs,
};
