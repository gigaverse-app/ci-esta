const { DEFAULT_MAX_AGE_HOURS, summarizeLaneDecision } = require('./decisions.cjs');

// Resolve independent evidence lanes concurrently while preserving per-jobName PR -> trusted ordering
// and deterministic output order.
function jobMeasurements(lane, run, jobs) {
  return jobs.map((job) => {
    const seconds = (Date.parse(job.completed_at) - Date.parse(job.started_at)) / 1000;
    return {
      lane,
      job: job.name,
      source_run_id: run.id,
      source_attempt: run.run_attempt,
      source_head_sha: run.head_sha,
      source_job_id: job.id,
      source_seconds: Number.isFinite(seconds) && seconds >= 0 ? seconds : null,
    };
  });
}

async function resolveLanes({
  lanes,
  checkPr,
  checkTrusted,
  resolvePr,
  resolveTrusted,
  core,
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
          core.warning(`Default-branch evidence unavailable for '${jobName}' (${error.message}); executing fresh.`);
          const limitExceeded = /1,000-result completeness limit/i.test(error.message || '');
          const throttled = [403, 429].includes(error.status);
          trustedDiagnostic = {
            checked: true,
            reason_code: throttled ? 'rate_limited' : limitExceeded ? 'api_limit_exceeded' : 'default_branch_api_error',
            detail: `default-branch lookup failed (${error.message})`,
          };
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
      measuredLanes.push(...jobMeasurements(key, verdict.proof.run, verdict.proof.jobs));
    }
  }
  return { reused, measuredLanes, decisions };
}

module.exports = { resolveLanes };
