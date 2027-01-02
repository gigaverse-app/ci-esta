const SHA_PATTERN = /^[0-9a-f]{40}$/;
// GitHub masks secret values everywhere in a job, step names included: a job holding a secret
// "33" shows a receipt as ...eb5***1edbb... (backend-common#216's CI drill). Masking hides
// characters and never changes the rest, so a masked receipt still proves the lane when every
// visible segment matches, in order, and no more than this many characters are hidden.
const MAX_MASKED_RECEIPT_CHARS = 16;

const {evidenceSearch, matchesJobPattern, relevantRunIds, newestFirst} = require('./search.cjs');
const {parseReusablePytestStatus} = require('../publish-pytest-evidence/status.cjs');
const {classifyApiError} = require('../resolve-lane-evidence/decisions.cjs');
const RECEIPT_PREFIX = 'Validated inputs ';

function receiptMatches(name, receipt) {
  if (name === receipt) return true;
  if (!receipt || !name.includes("***")) return false;
  const parts = name.split("***");
  const hidden = receipt.length - parts.join("").length;
  const last = parts[parts.length - 1];
  if (hidden <= 0 || hidden > MAX_MASKED_RECEIPT_CHARS) return false;
  if (!receipt.startsWith(parts[0]) || !receipt.endsWith(last)) return false;
  let at = parts[0].length;
  for (const part of parts.slice(1, -1)) {
    const found = receipt.indexOf(part, at);
    if (found < 0) return false;
    at = found + part.length;
  }
  return receipt.length - last.length >= at;
}
// The same receipt contract applies to PR and trusted default-branch jobs.
// Reruns can revoke evidence but never issue a new reusable proof.
function receiptEvidence(run, jobs, {jobName, receipt, headSha, conservativeFailures = false}) {
  const matching = jobs.filter(job => matchesJobPattern(job.name, jobName));
  const contradicted = matching.some(job => job.conclusion === 'failure' &&
    (conservativeFailures || run.head_sha === headSha ||
      (job.steps || []).some(step => receiptMatches(step.name, receipt))));
  const provenJobs = run.run_attempt === 1 ? matching.filter(job => job.conclusion === 'success' &&
    (job.steps || []).some(step => receiptMatches(step.name, receipt) && step.conclusion === 'success')) : [];
  return {encountered: matching.some(job => (job.steps || []).some(step => receiptMatches(step.name, receipt))),
    contradicted, jobs: provenJobs, proven: !contradicted && provenJobs.length > 0};
}

// Classify why an already-fetched run's jobs did not prove (jobName, receipt).
// Shared by PR and default-branch proof so both report identical, truthful reasons without extra API calls.
function classifyJobMiss(run, jobs, { jobName, receipt }) {
  const matching = (jobs || []).filter((job) => matchesJobPattern(job.name, jobName));
  if (!matching.length) {
    return {
      reason_code: 'job_not_in_run',
      detail: `job '${jobName}' did not run in run ${run.id}`,
      run_id: run.id,
    };
  }
  const hasMatchingStep = matching.some((job) =>
    (job.steps || []).some((step) => receiptMatches(step.name, receipt) && step.conclusion === 'success'),
  );
  if (run.run_attempt !== 1 && hasMatchingStep) {
    return {
      reason_code: 'rerun_attempt_cannot_prove',
      detail: `run ${run.id} attempt ${run.run_attempt} matched receipt but reruns cannot prove`,
      run_id: run.id,
      run_attempt: run.run_attempt,
    };
  }
  const succeeded = matching.filter((job) => job.conclusion === 'success');
  if (!succeeded.length) {
    const conclusions = [...new Set(matching.map((job) => job.conclusion || 'unknown'))].join(', ');
    return {
      reason_code: 'job_not_successful',
      detail: `'${jobName}' concluded ${conclusions} in run ${run.id}`,
      run_id: run.id,
      conclusion: conclusions,
    };
  }
  if (receipt) {
    const otherReceipt = succeeded.some((job) =>
      (job.steps || []).some(
        (step) => step.conclusion === 'success' && step.name?.startsWith(RECEIPT_PREFIX) && !receiptMatches(step.name, receipt),
      ),
    );
    if (otherReceipt) {
      return {
        reason_code: 'receipt_mismatch',
        detail: `'${jobName}' succeeded in run ${run.id} with a different receipt (inputs or execution scope differ)`,
        run_id: run.id,
      };
    }
    return {
      reason_code: 'missing_receipt',
      detail: `'${jobName}' succeeded in run ${run.id} without a matching completion receipt`,
      run_id: run.id,
    };
  }
  return {
    reason_code: 'job_not_proven',
    detail: `'${jobName}' in run ${run.id} did not satisfy proof requirements`,
    run_id: run.id,
  };
}

const HOUR_MS = 60 * 60 * 1000;
const MAX_ANCESTOR_HEADS = 10;

async function resolveIncrementalPrBase({
  github,
  context,
  core,
  fallbackBaseSha,
  headSha,
  headRef,
  pullRequestNumber,
  pullRequestCreatedAt,
  evidenceJobName,
  evidenceStepName = "",
  pytestEvidence,
  validationEvidence = false,
  testedMergeStepPrefix = "",
  sameHeadOnly = false,
  conservativeFailures = false,
  cancelledRunEvidenceJobPatterns = [],
  maxAgeHours = 168,
  nowMs = Date.now(),
  evidenceCache = new Map(),
  onReuse,
  onDecision,
}) {
  // One planning invocation may evaluate several lanes. Share only raw API evidence,
  // never verdicts: each lane still enforces its own receipt and newer-failure revocation.
  // The caller owns this snapshot; it must never survive into another planning invocation.
  const search = evidenceSearch(github, context, evidenceCache, nowMs);
  const checkPatterns = [evidenceJobName, ...(pytestEvidence ? [pytestEvidence.planJobName] : [])];
  const fallback = { baseSha: fallbackBaseSha, reused: false };
  const emitDecision = (diagnostic) => {
    if (onDecision) onDecision({ checked: true, ...diagnostic });
  };
  const emitStopped = () => {
    const code = classifyApiError(search.stopped, 'unavailable_pr_evidence');
    emitDecision({
      reason_code: code,
      detail: code === 'permission_denied'
        ? `GitHub API permission denied (${search.stopped.message})`
        : code === 'rate_limited'
          ? `GitHub API throttled (${search.stopped.message})`
          : `discovery stopped after API error (${search.stopped.message})`,
    });
  };
  const stopFallback = () => {
    emitStopped();
    return fallback;
  };
  const refuse = (reason, run, reasonCode) => {
    search.refuse(evidenceJobName, evidenceStepName, reason, run);
    const code = reasonCode || (
      reason.includes('contradictory') ? 'contradicted_pr_evidence' :
      reason.includes('ownership') ? 'unverified_pr_ownership' :
      reason.includes('chronology') ? 'incomplete_pr_chronology' :
      'unavailable_pr_evidence'
    );
    emitDecision({
      reason_code: code,
      detail: run ? `${reason} in run ${run.id} (${(run.head_sha || '').slice(0, 7)})` : reason,
      ...(run ? { run_id: run.id } : {}),
    });
    return fallback;
  };
  if (
    !SHA_PATTERN.test(fallbackBaseSha) ||
    !SHA_PATTERN.test(headSha) ||
    !headRef ||
    !evidenceJobName ||
    (validationEvidence && (!evidenceStepName || sameHeadOnly || pytestEvidence)) ||
    (sameHeadOnly && (!evidenceStepName || pytestEvidence)) ||
    (testedMergeStepPrefix && !validationEvidence) ||
    !Number.isInteger(pullRequestNumber) ||
    pullRequestNumber <= 0 ||
    !Number.isFinite(maxAgeHours) ||
    maxAgeHours <= 0
  ) {
    core.warning("Incremental PR inputs are invalid; falling back to the pull request base.");
    emitDecision({ reason_code: 'invalid_inputs', detail: 'incremental PR inputs are invalid' });
    return fallback;
  }

  try {
    const { data: currentRun } = await search.run(context.runId);
    const oldestReusableMs = search.nowMs - maxAgeHours * HOUR_MS;
    const reusableConclusions = pytestEvidence || sameHeadOnly || validationEvidence ? ["success", "failure", "cancelled"] : ["success", "cancelled"];
    // Every reason a listed run cannot serve as evidence. An empty list is the only
    // admission; the reasons are logged, because a silent fallback hid for weeks that
    // same-head reuse never fired.
    const recoveredOwners = new Set();
    const unverifiedOwners = new Set();
    let newestExpired = null;
    let observedMiss = null;
    const recordExpired = (run, ownershipVerified) => {
      const completedMs = Date.parse(run.updated_at || run.created_at || "");
      if (!Number.isFinite(completedMs) || completedMs >= oldestReusableMs) return;
      if (newestExpired && newestExpired.completedMs >= completedMs) return;
      const age = Math.round(((search.nowMs - completedMs) / HOUR_MS) * 10) / 10;
      newestExpired = {
        run_id: run.id,
        head_sha: run.head_sha || "",
        completedMs,
        age_hours: age,
        ownership_verified: ownershipVerified,
      };
    };
    const rejectionReasons = (run) => {
      const completedMs = Date.parse(run.updated_at || run.created_at || "");
      const reasons = [];
      const hasPrAssociation = recoveredOwners.has(run.id) ||
        (run.pull_requests || []).some((pullRequest) => pullRequest.number === pullRequestNumber);
      const ownerlessPrBranch = !hasPrAssociation && !(run.pull_requests || []).length &&
        run.event === "pull_request" && run.head_branch === headRef;
      const expired = Number.isFinite(completedMs) && completedMs < oldestReusableMs;
      if (run.workflow_id !== currentRun.workflow_id) reasons.push("another workflow");
      if (run.status !== "completed") reasons.push(`status ${run.status}`);
      else if (!validationEvidence && !pytestEvidence && !sameHeadOnly && !reusableConclusions.includes(run.conclusion)) reasons.push(`conclusion ${run.conclusion}`);
      // Receipt-bound lanes admit any head of this PR: the receipt names the tested inputs, so
      // an earlier head whose run carries the same receipt tested the same thing (a retag that
      // only moves a first-party pin to an identical tree). A different receipt never matches.
      if (!SHA_PATTERN.test(run.head_sha || "")) reasons.push("no head SHA");
      // Pytest proof needs a first attempt; same-head reruns are admitted only so
      // that their failures can revoke older same-head evidence.
      if (pytestEvidence && run.run_attempt !== 1 && run.head_sha !== headSha) reasons.push(`attempt ${run.run_attempt}`);
      if (!hasPrAssociation) {
        reasons.push(
          ownerlessPrBranch && expired
            ? `PR #${pullRequestNumber} ownership not checked (empty pull_requests)`
            : `not associated with PR #${pullRequestNumber}`,
        );
      }
      if (!Number.isFinite(completedMs)) reasons.push("no completion time");
      else if (expired) {
        reasons.push(`completed before ${new Date(oldestReusableMs).toISOString()}`);
        if (run.workflow_id === currentRun.workflow_id && run.status === "completed" &&
            SHA_PATTERN.test(run.head_sha || "") && (hasPrAssociation || ownerlessPrBranch)) {
          recordExpired(run, hasPrAssociation);
        }
      }
      return reasons;
    };
    const isReusableRun = (run) => run.id !== context.runId && rejectionReasons(run).length === 0;
    const recoverOwner = async (run) => {
      if (run.id === context.runId || (run.pull_requests || []).length ||
          run.event !== "pull_request" || run.head_branch !== headRef) return;
      const reasons = rejectionReasons(run);
      if (reasons.length !== 1 || reasons[0] !== `not associated with PR #${pullRequestNumber}`) return;
      unverifiedOwners.add(run.id);
      try {
        const jobs = await search.jobs(run.id, run.run_attempt);
        // GitHub may omit pull_requests even while a PR is open. A successful execution
        // marker binds this run to its actual PR and head; a matching branch never suffices.
        const owner = `PR evidence #${pullRequestNumber} head ${run.head_sha}`;
        if (jobs.some((job) => (job.steps || []).some((step) => step.name === owner && step.conclusion === "success"))) {
          recoveredOwners.add(run.id);
          unverifiedOwners.delete(run.id);
          core.info(`Recovered PR #${pullRequestNumber} ownership for run ${run.id} from its execution marker.`);
        }
      } catch (error) {
        core.warning(`Could not establish PR ownership for run ${run.id} (${error.message}); retaining validation.`);
      }
    };
    const sameHeadFromCheckRuns = async () => {
      let checkRuns;
      try {
        checkRuns = await search.checks(headSha);
      } catch (error) {
        const code = classifyApiError(error, 'unavailable_pr_evidence');
        if (code === 'permission_denied') {
          core.warning(
            `Could not inspect checks on ${headSha} (${error.message}); grant 'checks: read' in workflow or job permissions. Falling back.`,
          );
          refuse(
            `missing permission to inspect head checks (grant 'checks: read'): ${error.message}`,
            null,
            'permission_denied',
          );
        } else if (code === 'rate_limited') {
          core.warning(`Could not inspect checks on ${headSha} (${error.message}); falling back.`);
          refuse(`GitHub API throttled while inspecting head checks (${error.message})`, null, 'rate_limited');
        } else {
          core.warning(`Could not inspect checks on ${headSha} (${error.message}); falling back.`);
          refuse("unavailable head checks");
        }
        return null;
      }
      const runs = [];
      for (const runId of relevantRunIds(checkRuns, context.runId, checkPatterns)) {
        // Invariant: listedCompleted contains runs already returned completed and judged by
        // the workflow-run listing in this same invocation; skipping them avoids duplicate
        // getWorkflowRun API reads and duplicate rejection logs without hiding lagging runs.
        if (listedCompleted.has(runId)) continue;
        let run;
        try {
          ({ data: run } = await search.run(runId));
        } catch (error) {
          const code = classifyApiError(error, 'unavailable_pr_evidence');
          core.warning(`Could not inspect same-head run ${runId} (${error.message}); retaining validation.`);
          refuse(
            code === 'permission_denied'
              ? `missing permission to inspect same-head run ${runId} (grant 'actions: read'): ${error.message}`
              : code === 'rate_limited'
                ? `GitHub API throttled while inspecting same-head run ${runId} (${error.message})`
                : "unavailable head run",
            null,
            code,
          );
          return null;
        }
        runs.push(run);
      }
      // Check-run transport order cannot let an older success hide newer contradictory proof.
      for (const run of runs.sort(newestFirst)) {
        if (search.stopped) { emitStopped(); return null; }
        await recoverOwner(run);
        if (search.stopped) { emitStopped(); return null; }
        if (unverifiedOwners.has(run.id)) { refuse("unverified newer PR ownership", run); return null; }
        const reasons = [...rejectionReasons(run), ...(run.head_sha === headSha ? [] : ["different head"])];
        if (reasons.length) {
          reportRejection(run, reasons);
          continue;
        }
        const succeeded = await hasSuccessfulEvidence(run);
        if (search.stopped) { emitStopped(); return null; }
        if (sameHeadOnly && (contradictedSameHeadEvidence || jobsLookupError)) {
          return jobsLookupError
            ? refuse(`could not verify jobs for run ${run.id} (${jobsLookupError.message})`, run, 'unavailable_pr_evidence')
            : refuse("newer contradictory PR evidence", run);
        }
        if (succeeded) return admittedReuse(run);
      }
      return null;
    };
    const reportRejection = (run, reasons) =>
      core.info(`Candidate run ${run.id} (${(run.head_sha || "").slice(0, 7)}) rejected: ${reasons.join("; ")}`);
    const evidenceByRunId = new Map();
    const testedMergeByRunId = new Map();
    let contradictedSameHeadEvidence = false;
    let jobsLookupError = null;
    const outsideFallbackBaseBySha = new Map();
    // Runs the listing returned in their final state: already judged, never fetched again.
    const listedCompleted = new Set();
    const admittedReuse = async (run) => {
      // Observability is downstream of the verdict. A broken sink cannot revoke
      // proof or admit work which the resolver would otherwise execute.
      if (sameHeadOnly && onReuse) {
        try {
          const jobs = await search.jobs(run.id, run.run_attempt);
          await onReuse({run, jobs: (jobs || []).filter(job =>
            matchesJobPattern(job.name, evidenceJobName) && job.conclusion === 'success' &&
            (job.steps || []).some(step => receiptMatches(step.name, evidenceStepName) && step.conclusion === 'success'))});
        } catch (error) {
          core.warning(`Reuse measurements unavailable: ${error.message}`);
        }
      }
      return {baseSha: headSha, reused: true};
    };
    const hasSuccessfulEvidence = async (run) => {
      if (evidenceByRunId.has(run.id)) return evidenceByRunId.get(run.id);
      try {
        if (pytestEvidence?.successStatusContext) {
          const statuses = await search.statuses(run.head_sha);
          const gate = statuses.find((status) => status.context === pytestEvidence.successStatusContext);
          const runUrl = `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${run.id}`;
          // Bind the gate to this attempt, not another workflow on the same SHA, and require
          // the current PR base SHA so a zero-test pass from another base cannot skip diffs.
          // Every attempt of a run shares its URL, so only a first attempt proves.
          const parsed = parseReusablePytestStatus(gate, {
            contextName: pytestEvidence.successStatusContext,
            runUrl,
            expectedBaseSha: fallbackBaseSha,
          });
          if (run.run_attempt === 1 && parsed.reusable) {
            const proof = { baseSha: run.head_sha, reused: true };
            evidenceByRunId.set(run.id, proof);
            return proof;
          }
        }
        const jobs = await search.jobs(run.id, run.run_attempt);
        if (pytestEvidence) {
          const plan = jobs.find((job) => matchesJobPattern(job.name, pytestEvidence.planJobName));
          const test = jobs.find((job) => matchesJobPattern(job.name, evidenceJobName));
          const complete = test?.steps?.some((step) =>
            step.name === pytestEvidence.completionStepName && step.conclusion === "success");
          // Independent pytest proof never asserts that a security gate passed.
          // Failed proof only proposes a candidate: artifact validation + union
          // of EVERY unresolved failure is required before adopting its base.
          // Enforcement point: a pytest failure of THIS tree, including from an explicit
          // rerun, revokes every same-head proof. It never resurrects an older green run,
          // and never becomes a failure candidate: with an empty delta that path would
          // re-run only the failed files, so one flaky pass would turn a red commit green.
          if (run.head_sha === headSha && test?.conclusion === "failure") contradictedSameHeadEvidence = true;
          let proof = false;
          if (plan?.conclusion === "success" && complete && run.run_attempt === 1) {
            if (test.conclusion === "success") proof = { baseSha: run.head_sha, reused: true };
            const shards = test.name.match(/\b([1-9][0-9]*) concurrent shards\b/);
            if (test.conclusion === "failure" && shards) proof = {
              ...fallback, failedSha: run.head_sha, failedRunId: run.id, failedShardCount: Number(shards[1]),
            };
          }
          evidenceByRunId.set(run.id, proof);
          return proof;
        }
        // A later failure is new information, including from an explicit
        // rerun. Never reach back past it to resurrect an older green result.
        // A skipped completion step still names the inputs of a failed job. It
        // cannot prove success, but must revoke an older pass for those inputs.
        // Inventories use conservativeFailures: mutable advisory/image inputs can
        // change the verdict, and even a failure with an unavailable receipt
        // requires a fresh scan rather than resurrecting earlier success.
        const lane = sameHeadOnly ? receiptEvidence(run, jobs, {
          jobName: evidenceJobName, receipt: evidenceStepName, headSha, conservativeFailures,
        }) : null;
        if (lane?.contradicted) contradictedSameHeadEvidence = true;
        const evidenceJobs = jobs.filter((job) => matchesJobPattern(job.name, evidenceJobName));
        const primaryEvidenceSucceeded = lane ? lane.proven : evidenceJobs.some(
          (job) => job.conclusion === "success" &&
            (!evidenceStepName || (job.steps || []).some(
              (step) => receiptMatches(step.name, evidenceStepName) && step.conclusion === "success",
            )),
        );
        // A cancelled workflow can still finish already-admitted jobs. Reuse
        // it only when every scanner pattern is positively proven successful;
        // a missing, skipped, failed, or cancelled scanner fails open.
        const cancelledEvidenceSucceeded =
          sameHeadOnly || run.conclusion !== "cancelled" ||
          (cancelledRunEvidenceJobPatterns.length > 0 &&
            cancelledRunEvidenceJobPatterns.every((pattern) =>
              jobs.some(
                (job) => matchesJobPattern(job.name, pattern) && job.conclusion === "success",
              ),
            ));
        let proven = primaryEvidenceSucceeded && cancelledEvidenceSucceeded;
        if (proven && testedMergeStepPrefix) {
          const merges = evidenceJobs.filter(job => job.conclusion === "success" &&
            (job.steps || []).some(step => receiptMatches(step.name, evidenceStepName) && step.conclusion === "success"))
            .flatMap(job => (job.steps || []).filter(step =>
              step.conclusion === "success" && step.name.startsWith(testedMergeStepPrefix))
              .map(step => step.name.slice(testedMergeStepPrefix.length)));
          // Only the completed evidence job can name the exact tested merge; masked SHAs cannot identify it.
          proven = merges.length === 1 && SHA_PATTERN.test(merges[0]);
          if (proven) testedMergeByRunId.set(run.id, merges[0]);
          else reportRejection(run, ["missing or ambiguous tested merge identity"]);
        }
        if (!proven) {
          if (sameHeadOnly && !observedMiss && !lane?.contradicted) {
            observedMiss = classifyJobMiss(run, jobs, { jobName: evidenceJobName, receipt: evidenceStepName });
          }
          const reasons = [];
          if (sameHeadOnly && run.run_attempt !== 1) reasons.push(`attempt ${run.run_attempt} (reruns reproduce, never prove)`);
          if (!evidenceJobs.length) reasons.push(`no job '${evidenceJobName}'`);
          for (const job of evidenceJobs.filter((candidate) => candidate.conclusion !== "success")) {
            reasons.push(`'${job.name}' concluded ${job.conclusion}`);
          }
          if (evidenceStepName && evidenceJobs.some((job) => job.conclusion === "success") && !evidenceJobs.some(
            (job) => (job.steps || []).some((step) => receiptMatches(step.name, evidenceStepName) && step.conclusion === "success"),
          )) {
            reasons.push(`no successful step '${evidenceStepName}'`);
          }
          if (!cancelledEvidenceSucceeded) reasons.push("cancelled run lacks proof from every scanner");
          reportRejection(run, reasons);
        }
        evidenceByRunId.set(run.id, proven);
        return proven;
      } catch (error) {
        core.warning(`Could not verify evidence job for run ${run.id} (${error.message}); continuing.`);
        // Preserve the same conservative refusal barrier as a failure, but track the API error
        // separately so decisions never falsely report an API outage as a contradictory test failure.
        if (sameHeadOnly) jobsLookupError = error;
        else if (pytestEvidence && run.head_sha === headSha) contradictedSameHeadEvidence = true;
        evidenceByRunId.set(run.id, false);
        return false;
      }
    };
    const isOutsideFallbackBase = async (candidateSha) => {
      if (outsideFallbackBaseBySha.has(candidateSha)) {
        return outsideFallbackBaseBySha.get(candidateSha);
      }
      try {
        const { data: comparison } = await search.comparison(candidateSha, fallbackBaseSha);
        const outsideBase = !["ahead", "identical"].includes(comparison.status);
        if (!outsideBase) {
          core.info(
            `Ignoring successful ${candidateSha}: it is already contained in the current pull request base.`,
          );
        }
        outsideFallbackBaseBySha.set(candidateSha, outsideBase);
        return outsideBase;
      } catch (error) {
        core.warning(
          `Could not verify whether successful run head ${candidateSha} is already in the pull request base (${error.message}); continuing.`,
        );
        outsideFallbackBaseBySha.set(candidateSha, false);
        return false;
      }
    };

    // Metadata is shared once; jobs are read lazily only for eligible candidates.
    // An arbitrary candidate cutoff loses useful proof. A complete index is needed
    // because creation order does not order reruns' newer contradictory results.
    try {
      const pr = context.payload.pull_request;
      const created = pullRequestCreatedAt || (pr?.number === pullRequestNumber && pr.created_at);
      const indexedRuns = await search.runs({workflow_id: currentRun.workflow_id, branch: headRef,
        ...(created ? {created: `>=${created}`} : {})});
      const others = indexedRuns.filter((run) => run.id !== context.runId).sort(newestFirst);
      for (const run of others) if (run.status === "completed") listedCompleted.add(run.id);
      for (const run of others.slice(0, 20)) {
        const reasons = rejectionReasons(run);
        if (reasons.length) reportRejection(run, reasons);
      }
      const candidates = others.filter(run => {
        if (isReusableRun(run)) return true;
        const reasons = rejectionReasons(run);
        return !(run.pull_requests || []).length && run.event === "pull_request" && run.head_branch === headRef &&
          reasons.length === 1 && reasons[0] === `not associated with PR #${pullRequestNumber}`;
      });
      // When the base is the head's only parent, only the head can advance an
      // ancestor-based selection. Receipt-bound lanes can reuse inputs across siblings.
      if (!sameHeadOnly && pr?.commits === 1 && candidates.length &&
          candidates.every(run => run.head_sha !== headSha)) {
        const tip = await search.commit(headSha).catch(() => null);
        if (search.stopped) return stopFallback();
        if (tip?.data.parents?.length === 1 && tip.data.parents[0].sha === fallbackBaseSha) {
          core.info("The only commit above the PR base has no indexed ancestor candidate; running fresh validation.");
          return fallback;
        }
      }
      for (const candidate of candidates) {
        // Hydrate only the candidate being evaluated. Once recent proof suffices,
        // older ownerless runs need no job-detail API calls.
        await recoverOwner(candidate);
        if (search.stopped) return stopFallback();
        // An unverified newer owner cannot disappear and expose an older validation success.
        if (unverifiedOwners.has(candidate.id)) {
          if (!(validationEvidence || sameHeadOnly || pytestEvidence)) continue;
          core.info("Unverified PR ownership prevents advancing the selection base.");
          return refuse("unverified newer PR ownership", candidate);
        }
        if (validationEvidence && candidate.conclusion !== "success") {
          core.info("Newer unsuccessful validation prevents advancing the selection base.");
          return fallback;
        }
        const succeeded = await hasSuccessfulEvidence(candidate);
        if (search.stopped) return stopFallback();
        if (sameHeadOnly && (contradictedSameHeadEvidence || jobsLookupError)) {
          return jobsLookupError
            ? refuse(`could not verify jobs for run ${candidate.id} (${jobsLookupError.message})`, candidate, 'unavailable_pr_evidence')
            : refuse("newer contradictory PR evidence", candidate);
        }
        // Revoked same-head pytest evidence leaves ancestor proof, as before same-head reuse.
        if (pytestEvidence && contradictedSameHeadEvidence && candidate.head_sha === headSha) continue;
        if (!succeeded && validationEvidence) return fallback;
        if (!succeeded) continue;
        // Exact-head lanes require their own successful receipt naming the
        // tested merge SHA. No ancestor or overall workflow result substitutes.
        if (sameHeadOnly) return admittedReuse(candidate);
        // GitHub dynamically associates historical same-branch runs with a
        // newly opened PR. A run whose head has since landed in the base is
        // evidence for the previous PR, not for this recycled branch.
        if (!(await isOutsideFallbackBase(candidate.head_sha))) {
          if (search.stopped) return stopFallback();
          continue;
        }
        try {
          const { data: comparison } = await search.comparison(candidate.head_sha, headSha);
          if (["ahead", "identical"].includes(comparison.status)) {
            core.info(
              `Validated evidence candidate ${candidate.head_sha} from run ${candidate.id} for incremental PR selection.`,
            );
            return pytestEvidence ? evidenceByRunId.get(candidate.id) : {
              baseSha: candidate.head_sha, reused: true,
              ...(testedMergeStepPrefix ? { testedMergeSha: testedMergeByRunId.get(candidate.id) } : {}),
            };
          }
        } catch (error) {
          core.warning(
            `Could not verify whether successful run ${candidate.id} is an ancestor (${error.message}); continuing.`,
          );
        }
      }
    } catch (error) {
      const code = classifyApiError(error, null);
      if (code === 'rate_limited' || code === 'permission_denied') {
        core.warning(
          code === 'permission_denied'
            ? `Workflow evidence permission denied (check 'actions: read' and 'checks: read'); executing fresh validation: ${error.message}`
            : `Workflow evidence is throttled; executing fresh validation: ${error.message}`,
        );
        emitDecision({
          reason_code: code,
          detail: code === 'permission_denied'
            ? `GitHub API permission denied (${error.message})`
            : `GitHub API throttled (${error.message})`,
        });
        return fallback;
      }
      // A failed/incomplete chronology must not expose an older success through
      // a second discovery route. Only a complete but lagging index uses checks.
      core.warning(`Could not establish workflow history (${error.message}); executing fresh validation.`);
      const limitExceeded = code === 'api_limit_exceeded';
      return refuse(
        limitExceeded ? error.message : "incomplete PR chronology",
        null,
        limitExceeded ? 'api_limit_exceeded' : 'incomplete_pr_chronology',
      );
    }

    if (validationEvidence) return fallback;

    if (sameHeadOnly) {
      // Enforcement point for listing lag: the run listing can omit a just-completed run
      // (backend-common#216's drill: one lane of a plan found no candidate while later lanes
      // of the same plan did), but the head commit's own check runs name that run directly.
      const found = await sameHeadFromCheckRuns();
      if (found) return found;
      if (!search.stopped && !search.refusal(evidenceJobName, evidenceStepName)) {
        if (observedMiss) {
          emitDecision(observedMiss);
        } else if (newestExpired) {
          const shaShort = newestExpired.head_sha.slice(0, 7);
          const uninspectedNote = newestExpired.ownership_verified
            ? 'jobs not inspected'
            : 'ownership and jobs not checked';
          emitDecision({
            reason_code: 'expired_candidates',
            detail: `newest candidate run ${newestExpired.run_id} (${shaShort}) expired (age ${newestExpired.age_hours}h > ${maxAgeHours}h limit; ${uninspectedNote})`,
            expired_run_id: newestExpired.run_id,
            expired_age_hours: newestExpired.age_hours,
            ownership_verified: newestExpired.ownership_verified,
          });
        } else {
          emitDecision({
            reason_code: 'no_pr_runs',
            detail: `no completed run of this workflow proved '${evidenceJobName}' for PR #${pullRequestNumber}`,
          });
        }
      }
      core.info(
        `No completed run of this workflow on ${headSha.slice(0, 7)} proved '${evidenceJobName}' for PR #${pullRequestNumber}.`,
      );
      return fallback;
    }

    // GitHub's workflow index can lag behind a completed run. Check runs on
    // recent first-parent ancestors expose their workflow run IDs immediately.
    // Inspect one ancestor at a time and return as soon as proof is found; this
    // bounds the common rapid-push path to two small API calls.
    let ancestorSha = headSha;
    for (let depth = 0; depth < MAX_ANCESTOR_HEADS; depth += 1) {
      let firstParentSha;
      try {
        const { data: commit } = await search.commit(ancestorSha);
        firstParentSha = commit.parents[0]?.sha;
        if (
          !SHA_PATTERN.test(firstParentSha || "") ||
          firstParentSha === ancestorSha ||
          firstParentSha === fallbackBaseSha
        ) {
          break;
        }
      } catch (error) {
        core.warning(`Could not walk ancestors from ${ancestorSha} (${error.message}); falling back.`);
        break;
      }
      try {
        const checkResponse = await search.checks(firstParentSha);
        const runIds = relevantRunIds(checkResponse, context.runId, checkPatterns);
        // Enforcement point: the walk exists only for runs the listing has not caught up with,
        // and lag hides only the newest runs. Once an ancestor names a run the listing already
        // returned completed, that run was judged above and every older ancestor's run is
        // older still, so it was listed too. Walking on re-fetched every run of every workflow
        // on ten ancestors (31s per backend plan job) for proof the listing had already refused.
        if ([...runIds].some((runId) => listedCompleted.has(runId))) {
          core.info(`Ancestor ${firstParentSha.slice(0, 7)} was already listed; no older run can be missing.`);
          break;
        }
        let inspected = 0;
        let ownRun = false;
        for (const runId of runIds) {
          if (search.stopped) return stopFallback();
          try {
            const { data: run } = await search.run(runId);
            inspected += 1;
            await recoverOwner(run);
            if (recoveredOwners.has(run.id) || (run.pull_requests || []).some((pullRequest) => pullRequest.number === pullRequestNumber)) {
              ownRun = true;
            }
            if (
              run.head_sha === firstParentSha &&
              isReusableRun(run) &&
              (await hasSuccessfulEvidence(run)) &&
              (await isOutsideFallbackBase(run.head_sha))
            ) {
              core.info(
                `Validated evidence candidate ${run.head_sha} from run ${run.id} for incremental PR selection.`,
              );
              return pytestEvidence ? evidenceByRunId.get(run.id) : { baseSha: run.head_sha, reused: true };
            }
          } catch (error) {
            core.warning(`Could not inspect previous-head run ${runId} (${error.message}); continuing.`);
          }
        }
        // Enforcement point: runs of other PRs are never reusable, and every older ancestor
        // is further outside this PR. A PR's first run otherwise walked ten commits of main
        // (or of the branch it was cut from), fetching every run on each. An ancestor with no
        // runs at all is walked past: commits pushed together get no runs of their own.
        if (inspected > 0 && !ownRun) {
          core.info(`Ancestor ${firstParentSha.slice(0, 7)} has no run of PR #${pullRequestNumber}; its history ends here.`);
          break;
        }
      } catch (error) {
        core.warning(`Could not inspect checks on ${firstParentSha} (${error.message}); falling back.`);
        break;
      }
      ancestorSha = firstParentSha;
    }

    core.info("No fresh successful ancestor was proven; using the pull request base.");
    return fallback;
  } catch (error) {
    const code = classifyApiError(error, 'unavailable_pr_evidence');
    core.warning(`Could not inspect prior workflow runs (${error.message}); falling back to the pull request base.`);
    return refuse(
      code === 'permission_denied'
        ? `missing permission to inspect prior workflow runs (${error.message})`
        : code === 'rate_limited'
          ? `GitHub API throttled (${error.message})`
          : "unavailable PR evidence",
      null,
      code,
    );
  } finally {
    search.audit(core, "pull-request", evidenceJobName);
  }
}

module.exports = { resolveIncrementalPrBase, receiptEvidence, classifyJobMiss };
