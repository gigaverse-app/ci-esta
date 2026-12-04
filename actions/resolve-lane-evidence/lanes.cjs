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
}) {
  const entries = Object.entries(lanes);
  if (!entries.length || (!checkPr && !checkTrusted)) {
    return { reused: {}, measuredLanes: [] };
  }

  // Group by unique jobName so PR-proof refusal is always recorded before default-branch proof
  // checks the same (jobName, receipt), even if two lane keys map to one job name.
  const uniqueJobNames = [...new Set(entries.map(([, jobName]) => jobName))];
  const verdicts = new Map();

  await Promise.all(
    uniqueJobNames.map(async (jobName) => {
      let reused = false;
      let proof = null;
      if (checkPr) {
        const result = await resolvePr(jobName, ({ run, jobs }) => {
          proof = { run, jobs };
        });
        if (result.reused) reused = true;
      }
      if (!reused && checkTrusted) {
        try {
          const trusted = await resolveTrusted(jobName);
          if (trusted) {
            reused = true;
            proof = trusted;
          }
        } catch (error) {
          core.warning(`Default-branch evidence unavailable for '${jobName}' (${error.message}); executing fresh.`);
        }
      }
      verdicts.set(jobName, { reused, proof });
    }),
  );

  // Assemble outputs in the exact declaration order of `lanes` for deterministic artifacts.
  const reused = {};
  const measuredLanes = [];
  for (const [key, jobName] of entries) {
    const verdict = verdicts.get(jobName);
    if (!verdict?.reused) continue;
    reused[key] = true;
    if (verdict.proof) {
      measuredLanes.push(...jobMeasurements(key, verdict.proof.run, verdict.proof.jobs));
    }
  }
  return { reused, measuredLanes };
}

module.exports = { resolveLanes };
