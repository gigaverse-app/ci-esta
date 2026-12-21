const {evidenceSearch, newestFirst} = require('../resolve-incremental-pr-base/search.cjs');
const {receiptEvidence, classifyJobMiss} = require('../resolve-incremental-pr-base/resolve.cjs');
const {DEFAULT_MAX_AGE_HOURS, MAX_BOUNDED_AGE_HOURS, ageHours} = require('./decisions.cjs');
// Proof from the default branch's own push runs.
//
// A pull request's runs prove a lane only for that pull request. The default branch's
// push runs execute its own, already-merged workflow, so they are trusted proof for any
// run whose receipt is identical: the same declared inputs, the same execution context
// and the same receipt format. This is what lets a version-only release reuse a lane
// that the release's base never ran (its merged pull request changed only documentation),
// because an earlier push to the default branch proved those identical inputs.

// Upper bound on positive-proof job reads when local Git input pre-filtering cannot
// exclude default-branch runs (e.g. shallow checkouts over a 168h window). Stopping
// without finding proof is strictly conservative (executes fresh); revocation checks
// for an already-found proof are never truncated.
const DEFAULT_MAX_JOB_INSPECTIONS = 40;

// The newest run decides: a newer failure of the same job with the same receipt revokes
// older successes, as it does for pull-request evidence.
async function trustedPushProof({
  github,
  context,
  core,
  jobName,
  receipt,
  maxAgeHours = DEFAULT_MAX_AGE_HOURS,
  maxJobInspections = DEFAULT_MAX_JOB_INSPECTIONS,
  inputMatcher = null,
  nowMs = Date.now(),
  cache = new Map(),
  onDecision,
}) {
  const emit = (diagnostic) => {
    if (onDecision) onDecision({ checked: true, ...diagnostic });
  };
  const branch = context.payload.repository?.default_branch;
  if (!branch || !receipt) {
    emit({
      checked: false,
      reason_code: !branch ? 'default_branch_unavailable' : 'missing_receipt',
      detail: !branch ? 'repository default branch is unavailable' : 'no completion receipt computed',
    });
    return null;
  }
  // Invariant: trusted default-branch reuse obeys the same (0, 168]h ceiling as PR reuse.
  if (!Number.isFinite(maxAgeHours) || maxAgeHours <= 0 || maxAgeHours > MAX_BOUNDED_AGE_HOURS) {
    core.warning(`Invalid default-branch maxAgeHours '${maxAgeHours}'; must be > 0 and <= ${MAX_BOUNDED_AGE_HOURS}. Executing fresh.`);
    emit({
      checked: false,
      reason_code: 'invalid_max_age_hours',
      detail: `invalid max-age-hours '${maxAgeHours}' (must be > 0 and <= ${MAX_BOUNDED_AGE_HOURS})`,
    });
    return null;
  }
  const search = evidenceSearch(github, context, cache, nowMs);
  if (!search.canSearch(jobName, receipt)) {
    const prior = search.refusal(jobName, receipt);
    emit({
      checked: false,
      reason_code: search.stopped ? 'rate_limited' : 'blocked_by_pr_refusal',
      detail: search.stopped
        ? `discovery stopped after API error (${search.stopped.message})`
        : `blocked by earlier refusal (${prior?.reason || 'unavailable PR chronology'})`,
    });
    return null;
  }
  const {data: current} = await search.run(context.runId);
  const oldest = search.nowMs - maxAgeHours * 3600 * 1000;
  // Ask only for the window that can prove anything; the branch's whole history grows without bound.
  const since = new Date(oldest - 3600 * 1000).toISOString();
  const runs = await search.runs({workflow_id: current.workflow_id, branch, event: 'push',
    status: 'completed', created: `>=${since}`});
  let newestExpired = null;
  let blockedByRefusal = 0;
  const fresh = [];
  for (const run of runs) {
    if (run.id === context.runId) continue;
    const completedMs = Date.parse(run.updated_at);
    if (!Number.isFinite(completedMs) || completedMs < oldest) {
      if (Number.isFinite(completedMs) && (!newestExpired || completedMs > newestExpired.completedMs)) {
        newestExpired = {
          run_id: run.id,
          head_sha: run.head_sha || '',
          completedMs,
          age_hours: ageHours(run.updated_at, search.nowMs),
        };
      }
      continue;
    }
    if (!search.allows(jobName, receipt, run)) {
      blockedByRefusal += 1;
      continue;
    }
    fresh.push(run);
  }
  fresh.sort(newestFirst);

  let filteredLocalCount = 0;
  let candidates = fresh;
  if (inputMatcher && fresh.length) {
    // Soundness: inputMatcher only returns 'mismatch' when both run.head_sha and run.head_sha^1
    // are SHA-verified locally and differ on a non-pin declared input path, so the run cannot
    // have emitted this receipt (neither as proof nor as contradiction).
    const verdicts = await inputMatcher(fresh.map((run) => run.head_sha));
    if (verdicts) {
      candidates = [];
      for (const run of fresh) {
        if (verdicts.get(run.head_sha) === 'mismatch') filteredLocalCount += 1;
        else candidates.push(run);
      }
    }
  }

  const budget = Number.isFinite(maxJobInspections) && maxJobInspections > 0
    ? Math.floor(maxJobInspections) : DEFAULT_MAX_JOB_INSPECTIONS;
  const toInspect = candidates.slice(0, budget);
  let observedMiss = null;

  for (const [index, run] of toInspect.entries()) {
    search.readAheadJobs(toInspect, index);
    const jobs = await search.jobs(run.id, run.run_attempt);
    const evidence = receiptEvidence(run, jobs, {jobName, receipt});
    if (evidence.contradicted) {
      search.refuse(jobName, receipt, 'newer contradictory default-branch evidence', run);
      core.info(`Default-branch run ${run.id} has '${jobName}' failure for these inputs; executing fresh.`);
      emit({
        reason_code: 'contradicted_default_branch',
        detail: `default-branch run ${run.id} (${(run.head_sha || '').slice(0, 7)}) failed '${jobName}' for these inputs`,
        run_id: run.id,
      });
      return null;
    }
    if (evidence.proven) {
      // Creation time scopes the cheap positive-proof search, not revocation.
      // An old run can finish/rerun now. Only once we have useful proof do we
      // load that older metadata, then inspect jobs solely for newer results.
      const older = await search.runs({workflow_id: current.workflow_id, branch, event: 'push',
        status: 'completed', created: `<${since}`});
      let laters = older.filter(other => other.id !== context.runId && newestFirst(other, run) < 0).sort(newestFirst);
      if (inputMatcher && laters.length) {
        const laterVerdicts = await inputMatcher(laters.map((other) => other.head_sha));
        if (laterVerdicts) {
          laters = laters.filter((other) => laterVerdicts.get(other.head_sha) !== 'mismatch');
        }
      }
      for (const [laterIndex, later] of laters.entries()) {
        search.readAheadJobs(laters, laterIndex);
        const laterEvidence = receiptEvidence(later, await search.jobs(later.id, later.run_attempt), {jobName, receipt});
        if (laterEvidence.contradicted) {
          search.refuse(jobName, receipt, 'newer result from an older default-branch run', later);
          core.info(`Default-branch run ${later.id} has a newer failure for these inputs; executing fresh.`);
          emit({
            reason_code: 'revoked_by_older_rerun',
            detail: `older default-branch run ${later.id} (${(later.head_sha || '').slice(0, 7)}) produced a newer failure for these inputs`,
            run_id: later.id,
          });
          return null;
        }
      }
      core.info(`Default-branch run ${run.id} (${run.head_sha.slice(0, 7)}) proved '${jobName}' for identical inputs.`);
      emit({
        reason_code: 'reused_default_branch_proof',
        detail: `proved by default-branch run ${run.id} (${run.head_sha.slice(0, 7)})`,
        run_id: run.id,
      });
      return {run, jobs: evidence.jobs};
    }
    if (evidence.encountered) {
      emit(classifyJobMiss(run, jobs, { jobName, receipt }));
      return null;
    }
    if (!observedMiss) {
      observedMiss = classifyJobMiss(run, jobs, { jobName, receipt });
    }
  }

  if (candidates.length > toInspect.length) {
    emit({
      reason_code: 'job_inspection_limit',
      detail: `inspected ${toInspect.length} of ${candidates.length} default-branch push runs within ${maxAgeHours}h without matching receipt`,
      inspected_runs: toInspect.length,
      total_candidates: candidates.length,
    });
  } else if (observedMiss) {
    emit(observedMiss);
  } else if (filteredLocalCount > 0) {
    emit({
      reason_code: 'inputs_mismatch_local',
      detail: `${filteredLocalCount} push run(s) within ${maxAgeHours}h skipped locally (different declared inputs)`,
      filtered_runs: filteredLocalCount,
    });
  } else if (blockedByRefusal > 0) {
    const prior = search.refusal(jobName, receipt);
    emit({
      reason_code: 'blocked_by_pr_refusal',
      detail: `${blockedByRefusal} older push run(s) blocked by newer refusal (${prior?.reason || 'contradiction'}${prior?.run ? ` in run ${prior.run.id}` : ''})`,
      ...(prior?.run ? { run_id: prior.run.id } : {}),
    });
  } else if (newestExpired) {
    emit({
      reason_code: 'expired_candidates',
      detail: `newest push run ${newestExpired.run_id} (${newestExpired.head_sha.slice(0, 7)}) expired (age ${newestExpired.age_hours}h > ${maxAgeHours}h limit; jobs not inspected)`,
      expired_run_id: newestExpired.run_id,
      expired_age_hours: newestExpired.age_hours,
    });
  } else {
    emit({
      reason_code: 'no_default_branch_runs',
      detail: `no completed push runs within ${maxAgeHours}h`,
    });
  }
  return null;
}

module.exports = {trustedPushProof, DEFAULT_MAX_JOB_INSPECTIONS};
