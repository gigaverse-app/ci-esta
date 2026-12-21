const fs = require('node:fs');

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function outcome(name, result, required, releaseWaived = false) {
  // ENFORCEMENT (I3): An unexpected skip is not success. Failure, cancellation,
  // and missing or unknown results can never be waived even for an unneeded lane
  // or an accepted release waiver.
  if (result === 'success' || ((required === false || releaseWaived) && result === 'skipped')) {
    return '';
  }
  if (result === 'failure') {
    return `${name} failed`;
  }
  if (result === 'cancelled') {
    return `${name} was cancelled`;
  }
  if (result === 'skipped') {
    return `${name} was skipped but is required`;
  }
  return result ? `${name} ended with result '${result}'` : `${name} has no result`;
}

function parseReleaseWaiver(needs, rawJob = '', rawOnly = 'false', rawWaive = '[]') {
  if (!isPlainObject(needs)) {
    throw new Error('needs must be a JSON object.');
  }
  if (typeof rawJob !== 'string') {
    throw new Error('release-job must be a string.');
  }
  if (rawJob !== '' && rawJob.trim() !== rawJob) {
    throw new Error('release-job must not have leading or trailing whitespace.');
  }
  const waiveText = typeof rawWaive === 'string' ? rawWaive.trim() : '';
  const waive = Array.isArray(rawWaive)
    ? rawWaive
    : waiveText
      ? JSON.parse(waiveText)
      : [];
  if (!Array.isArray(waive)) {
    throw new Error('release-waive must be a JSON array of direct prerequisite job IDs.');
  }
  for (const jobId of waive) {
    if (typeof jobId !== 'string' || !jobId || jobId.trim() !== jobId) {
      throw new Error('release-waive entries must be non-empty job ID strings without surrounding whitespace.');
    }
  }
  const waiveSet = new Set(waive);
  if (waiveSet.size !== waive.length) {
    throw new Error('release-waive must not contain duplicate job IDs.');
  }
  const onlyTrue = rawOnly === 'true';

  if (!rawJob && !waive.length) {
    if (rawOnly !== '' && rawOnly !== 'false') {
      throw new Error('release-only requires release-job and release-waive when set to a non-false value.');
    }
    return { configured: false, job: '', jobResult: '', onlyTrue: false, waive: [], waiveSet, eligible: false };
  }
  if (!rawJob) {
    throw new Error('release-waive requires release-job to name a direct prerequisite classifier.');
  }
  if (!waive.length) {
    throw new Error('release-job requires a non-empty release-waive list of direct prerequisites.');
  }
  if (!Object.hasOwn(needs, rawJob)) {
    throw new Error(`release-job '${rawJob}' must be a direct prerequisite in needs.`);
  }
  if (waiveSet.has(rawJob)) {
    throw new Error(`release-waive cannot include release-job '${rawJob}'.`);
  }
  const unknown = waive.filter(jobId => !Object.hasOwn(needs, jobId)).sort();
  if (unknown.length) {
    throw new Error(`release-waive references jobs not in needs: ${unknown.join(', ')}.`);
  }

  const jobResult = typeof needs[rawJob]?.result === 'string' ? needs[rawJob].result : '';
  // ENFORCEMENT (I1): A release waiver is eligible only when the configured classifier
  // is a direct prerequisite with result 'success' and exact release-only 'true'.
  const eligible = jobResult === 'success' && onlyTrue;
  return { configured: true, job: rawJob, jobResult, onlyTrue, waive: [...waive].sort(), waiveSet, eligible };
}

function gateFailures(needs, required, releaseWaiver = null) {
  if (!isPlainObject(needs)) {
    throw new Error('needs must be a JSON object.');
  }
  if (!isPlainObject(required)) {
    throw new Error('required must be a JSON object.');
  }
  const keys = Object.keys(needs).sort();
  if (!keys.length || JSON.stringify(keys) !== JSON.stringify(Object.keys(required).sort())) {
    throw new Error('Every direct prerequisite must have an explicit admission decision.');
  }
  const untyped = keys.filter(key => typeof required[key] !== 'boolean');
  if (untyped.length) {
    throw new Error(`Admission decisions must be true or false: ${untyped.join(', ')}`);
  }
  const canWaive = Boolean(releaseWaiver?.eligible);
  return keys
    .map(key => {
      // ENFORCEMENT (I2): Waive only explicitly listed direct job IDs, never the classifier
      // itself or any unrelated prerequisite.
      const waived = canWaive && key !== releaseWaiver.job && releaseWaiver.waiveSet.has(key);
      return outcome(key, needs[key]?.result, required[key], waived);
    })
    .filter(Boolean);
}

function failureMessage(failures, total) {
  return `Validation gate failed: ${failures.length} of ${total} prerequisite jobs did not pass: ` +
    `${failures.join('; ')}.`;
}

function validateGate(needs, required, releaseWaiver = null) {
  const failures = gateFailures(needs, required, releaseWaiver);
  if (failures.length) {
    throw new Error(failureMessage(failures, Object.keys(needs).length));
  }
}

function selectedRequirements(needs, planner, lanes, laneJobs, releaseWaiver = null) {
  if (!isPlainObject(needs)) {
    throw new Error('needs must be a JSON object.');
  }
  if (!isPlainObject(lanes) || !isPlainObject(laneJobs)) {
    throw new Error('Lane and job maps must be JSON objects.');
  }
  // Without lane-jobs no job is optional: every direct prerequisite must succeed,
  // and no planner is involved. A lane mapping makes skips possible, so it needs one.
  const required = Object.fromEntries(Object.keys(needs).map(name => [name, true]));
  const hasLaneJobs = Object.keys(laneJobs).length > 0;
  if (releaseWaiver?.configured && Object.hasOwn(laneJobs, releaseWaiver.job)) {
    throw new Error(`lane-jobs cannot map release-job '${releaseWaiver.job}'.`);
  }
  if (hasLaneJobs) {
    if (!Object.hasOwn(needs, planner)) {
      throw new Error(`lane-jobs needs the planner '${planner}' as a direct prerequisite; set the planner input to the job that produced the lanes.`);
    }
    for (const [job, inputs] of Object.entries(laneJobs)) {
      if (!Object.hasOwn(needs, job) || job === planner || !Array.isArray(inputs) || !inputs.length ||
          inputs.some(lane => typeof lane !== 'string' || !lane)) {
        throw new Error(`Invalid lane mapping for ${job}`);
      }
      required[job] = !(needs[planner]?.result === 'success' && inputs.every(lane => lanes[lane] === false));
    }
  }
  // A separate early classifier may skip on non-release runs without activating the waiver;
  // every normal prerequisite still remains required, and a failed/cancelled classifier still fails.
  // When the classifier IS the active planner, it remains required.
  if (releaseWaiver?.configured && (!hasLaneJobs || releaseWaiver.job !== planner)) {
    required[releaseWaiver.job] = false;
  }
  return required;
}

function formatJobList(jobs) {
  return jobs.length ? jobs.map(job => `\`${job}\``).join(', ') : 'none';
}

function buildReleaseSummary({ releaseWaiver, succeeded, waivedSkipped, otherSkipped, failures }) {
  if (failures.length) {
    return [
      '### Validation gate: release-only waiver not accepted',
      '',
      `- Classifier: \`${releaseWaiver.job}\` (\`${releaseWaiver.jobResult || 'missing'}\`, \`release-only: ${releaseWaiver.onlyTrue ? 'true' : 'false'}\`)`,
      `- Failures: ${failures.join('; ')}`,
      '- Required work was not bypassed.',
      '',
    ].join('\n');
  }
  const lines = [
    '### Validation gate: release-only waiver accepted',
    '',
    `- Classifier: \`${releaseWaiver.job}\` (\`success\`, \`release-only: true\`)`,
    `- Waived skipped jobs: ${formatJobList(waivedSkipped)}`,
    `- Succeeded prerequisites: ${formatJobList(succeeded)}`,
  ];
  if (otherSkipped.length) {
    lines.push(`- Other not-required skipped jobs: ${formatJobList(otherSkipped)}`);
  }
  lines.push('- Skipped jobs were not executed and do not prove test or scan execution.', '');
  return lines.join('\n');
}

function appendStepSummary(env, content) {
  const summaryPath = (env.GITHUB_STEP_SUMMARY || '').trim();
  if (summaryPath && content) {
    fs.appendFileSync(summaryPath, content, 'utf8');
  }
}

/**
 * The action's entry point. A failing prerequisite is the gate's expected verdict, not an error in the action:
 * report every job that did not pass through `core.setFailed`, so the log and annotation name them plainly
 * instead of github-script's "Unhandled error" wrapper around a thrown exception.
 */
function run(env, core) {
  let needs;
  let required;
  let releaseWaiver;
  let failures;
  try {
    needs = JSON.parse(env.VALIDATION_NEEDS);
    if (!isPlainObject(needs)) {
      throw new Error('needs must be a JSON object.');
    }
    const hasRequired = Boolean((env.VALIDATION_REQUIRED || '').trim());
    const laneJobs = JSON.parse(env.VALIDATION_LANE_JOBS || '{}');
    if (!isPlainObject(laneJobs)) {
      throw new Error('Lane and job maps must be JSON objects.');
    }
    if (hasRequired && Object.keys(laneJobs).length) {
      throw new Error('Cannot combine required with lane-jobs.');
    }
    releaseWaiver = parseReleaseWaiver(
      needs,
      env.VALIDATION_RELEASE_JOB ?? '',
      env.VALIDATION_RELEASE_ONLY ?? 'false',
      env.VALIDATION_RELEASE_WAIVE ?? '[]',
    );
    required = hasRequired
      ? JSON.parse(env.VALIDATION_REQUIRED)
      : selectedRequirements(
          needs,
          env.VALIDATION_PLANNER,
          JSON.parse(env.VALIDATION_LANES || '{}'),
          laneJobs,
          releaseWaiver,
        );
    failures = gateFailures(needs, required, releaseWaiver);
  } catch (error) {
    core.setOutput?.('release-only', 'false');
    core.setFailed(`Validation gate configuration error: ${error.message}`);
    return;
  }

  const keys = Object.keys(needs).sort();
  if (failures.length) {
    core.setOutput?.('release-only', 'false');
    if (releaseWaiver.configured && releaseWaiver.onlyTrue) {
      appendStepSummary(
        env,
        buildReleaseSummary({
          releaseWaiver,
          succeeded: [],
          waivedSkipped: [],
          otherSkipped: [],
          failures,
        }),
      );
    }
    core.setFailed(failureMessage(failures, keys.length));
    return;
  }

  const succeeded = keys.filter(key => needs[key]?.result === 'success');
  const waivedRequired = releaseWaiver.eligible
    ? releaseWaiver.waive.filter(key => required[key] === true && needs[key]?.result === 'skipped')
    : [];
  // ENFORCEMENT (I4): Emit release-only='true' only when the gate passed with an
  // accepted release waiver that actually waived at least one required skipped job.
  const waiverAccepted = releaseWaiver.eligible && waivedRequired.length > 0;
  const waivedSkipped = waiverAccepted
    ? releaseWaiver.waive.filter(key => needs[key]?.result === 'skipped')
    : [];
  core.setOutput?.('release-only', waiverAccepted ? 'true' : 'false');

  if (waiverAccepted) {
    const waivedSet = new Set(waivedSkipped);
    const otherSkipped = keys.filter(key => needs[key]?.result === 'skipped' && !waivedSet.has(key));
    appendStepSummary(
      env,
      buildReleaseSummary({
        releaseWaiver,
        succeeded,
        waivedSkipped,
        otherSkipped,
        failures: [],
      }),
    );
    const parts = [
      `Validation gate passed: ${succeeded.length} prerequisite jobs succeeded`,
      `waived by release-only classification (${releaseWaiver.job}): ${waivedSkipped.join(', ')}`,
    ];
    if (otherSkipped.length) {
      parts.push(`skipped as not needed by the plan: ${otherSkipped.join(', ')}`);
    }
    core.info(`${parts.join('; ')}.`);
    return;
  }

  const skipped = keys.filter(key => needs[key]?.result === 'skipped');
  core.info(
    `Validation gate passed: ${succeeded.length} prerequisite jobs succeeded` +
      (skipped.length ? `; skipped as not needed by the plan: ${skipped.join(', ')}.` : '.'),
  );
}

module.exports = { validateGate, selectedRequirements, gateFailures, parseReleaseWaiver, run };
