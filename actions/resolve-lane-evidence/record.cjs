// Observations only. The strict reuse/v1 wire format and admission logic are independent.
const fs = require('node:fs');
const path = require('node:path');

function writeRecord(context, core, decisions, measurements, jobCompletions) {
  const repository = `${context.repo.owner}/${context.repo.repo}`;
  const attempt = Number(process.env.GITHUB_RUN_ATTEMPT);
  const workflow = process.env.GITHUB_WORKFLOW.replace(/[^a-zA-Z0-9_.-]+/g, '-');
  const name = `ci-esta-lanes-${workflow}-${attempt}`;
  const directory = fs.mkdtempSync(path.join(process.env.RUNNER_TEMP, 'ci-esta-lanes-'));
  const file = path.join(directory, 'lanes.json');
  const lanes = Object.entries(decisions).map(([key, decision]) => {
    const jobs = measurements.filter(item => item.lane === key);
    const job = jobs.length === 1 ? jobs[0] : null;
    const origin = decision.provenance;
    const source = origin ? {
      run_id: origin.run_id, run_attempt: origin.run_attempt,
      job_url: `https://github.com/${repository}/actions/runs/${origin.run_id}` +
        (job?.source_job_id ? `/job/${job.source_job_id}` : ''),
      completed_at: jobCompletions.get(key) ?? null,
      // This is the source job clock. The reader clears it for gates attesting to children.
      duration_seconds: job?.source_seconds ?? null,
      timing_reason: !job ? 'multiple_jobs' : job.source_seconds == null ? 'job_clock_unavailable' : null,
    } : null;
    return {
      key, job_name: decision.job, decision: decision.decision,
      reason_code: origin ? null : decision.reason_code, source,
      pr_reason: decision.sources?.pull_request?.reason_code ?? null,
      default_branch_reason: decision.sources?.default_branch?.reason_code ?? null,
    };
  });
  fs.writeFileSync(file, JSON.stringify({
    schema: 'ci-esta/lanes/v1', repository, run_id: context.runId, run_attempt: attempt,
    head_sha: context.payload.pull_request?.head.sha || context.sha,
    planner_job: process.env.PLANNER_JOB || process.env.GITHUB_JOB, lanes,
  }));
  core.setOutput('lanes-name', name);
  core.setOutput('lanes-path', file);
}

module.exports = {writeRecord};
