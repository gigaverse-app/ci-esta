const { DEFAULT_MAX_AGE_HOURS, classifyApiError, summarizeLaneDecision } = require('./decisions.cjs');

// Resolve independent evidence lanes concurrently while preserving per-jobName PR -> trusted ordering
// and deterministic output order.
function jobMeasurements(lane, run, jobs, receipt = null) {
  return jobs.map((job) => {
    const seconds = (Date.parse(job.completed_at) - Date.parse(job.started_at)) / 1000;
    const entry = {
      lane,
      job: job.name,
      source_run_id: run.id,
      source_attempt: run.run_attempt,
      source_head_sha: run.head_sha,
      source_job_id: job.id,
      source_seconds: Number.isFinite(seconds) && seconds >= 0 ? seconds : null,
    };
    if (receipt) entry.receipt = receipt;
    return entry;
  });
}

async function resolveLanes({
  lanes,
  jobCompletions,
  checkPr,
  checkTrusted,
  resolvePr,
  resolveTrusted,
  core,
  receipt = null,
  maxAgeHours = DEFAULT_MAX_AGE_HOURS,
  nowMs = Date.now(),
  prNumber = null,
  releaseOnly = false,
  defaultBranch = null,
  prSkipDiagnostic = null,
  trustedSkipDiagnostic = null,
}) {
  const entries = Object.entries(lanes);
  if (!entries.length || (!checkPr && !checkTrusted)) {
    return { reused: {}, measuredLanes: [], decisions: {} };
  }

  // Group by unique jobName so PR-proof refusal is always recorded before default-branch proof
  // checks the same (jobName, receipt), even if two lane keys map to one job name.
  const uniqueJobNames = [...new Set(entries.map(([, jobName]) => jobName))];
  const verdicts = new Map();

  await Promise.all(
    uniqueJobNames.map(async (jobName) => {
      let reused = false;
      let proof = null;
      let prDiagnostic = checkPr ? null : prSkipDiagnostic;
      let trustedDiagnostic = checkTrusted ? null : trustedSkipDiagnostic;
      if (checkPr) {
        const result = await resolvePr(
          jobName,
          ({ run, jobs }) => {
            proof = { source: 'pull_request', run, jobs };
          },
          (diagnostic) => {
            prDiagnostic = diagnostic;
          },
        );
        if (result.reused) reused = true;
      }
      if (!reused && checkTrusted) {
        try {
          const trusted = await resolveTrusted(jobName, (diagnostic) => {
            trustedDiagnostic = diagnostic;
          });
          if (trusted) {
            reused = true;
            proof = { source: 'default_branch', ...trusted };
          }
        } catch (error) {
          const code = classifyApiError(error, 'default_branch_api_error');
          core.warning(
            code === 'permission_denied'
              ? `Default-branch evidence permission denied for '${jobName}' (${error.message}); grant 'actions: read'. Executing fresh.`
              : `Default-branch evidence unavailable for '${jobName}' (${error.message}); executing fresh.`,
          );
          trustedDiagnostic = {
            checked: true,
            reason_code: code,
            detail: code === 'permission_denied'
              ? `default-branch lookup permission denied (grant 'actions: read'): ${error.message}`
              : `default-branch lookup failed (${error.message})`,
          };
        }
      }
      // A later workflow update cannot refresh a completed lane. All matching
      // jobs must be fresh. Older jobs APIs can omit the per-job timestamp.
      if (reused && proof) {
        const runTime = proof.run.updated_at || proof.run.created_at;
        const times = proof.jobs.map((job) => Date.parse(job.completed_at ?? runTime));
        const oldest = Math.min(...times);
        const invalid = !Number.isFinite(oldest) || Math.max(...times) > nowMs;
        if (invalid || nowMs - oldest > maxAgeHours * 3600000) {
          const diagnostic = {
            checked: true,
            reason_code: invalid ? 'invalid_completion_time' : 'expired_candidates',
            detail: invalid ? 'unverified job completion time' : `job in run ${proof.run.id} exceeded ${maxAgeHours}h`,
            run_id: proof.run.id,
          };
          if (proof.source === 'pull_request') prDiagnostic = diagnostic;
          else trustedDiagnostic = diagnostic;
          reused = false;
        } else {
          proof.completedAt = new Date(oldest).toISOString();
        }
      }
      verdicts.set(jobName, { reused, proof, prDiagnostic, trustedDiagnostic });
    }),
  );

  // Assemble outputs in the exact declaration order of `lanes` for deterministic artifacts.
  const reused = {};
  const measuredLanes = [];
  const decisions = {};
  for (const [key, jobName] of entries) {
    const verdict = verdicts.get(jobName);
    decisions[key] = summarizeLaneDecision({
      jobName,
      reused: Boolean(verdict?.reused),
      proof: verdict?.proof || null,
      prDiagnostic: verdict?.prDiagnostic || null,
      trustedDiagnostic: verdict?.trustedDiagnostic || null,
      maxAgeHours,
      nowMs,
      prNumber,
      releaseOnly,
      defaultBranch,
    });
    if (!verdict?.reused) continue;
    reused[key] = true;
    if (verdict.proof) {
      // Admission can fall back to the run clock. Only report actual job timestamps.
      if (verdict.proof.jobs.length === 1) {
        jobCompletions?.set(key, verdict.proof.jobs[0].completed_at ?? null);
      }
      measuredLanes.push(...jobMeasurements(key, verdict.proof.run, verdict.proof.jobs, receipt));
    }
  }
  return { reused, measuredLanes, decisions };
}

module.exports = { resolveLanes };
