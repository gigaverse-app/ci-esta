// Freshness bounds and structured per-lane decision explanations.
// All explanations come strictly from observations already gathered during discovery
// (zero extra API calls) and never claim properties of runs whose jobs were not inspected.

const DEFAULT_MAX_AGE_HOURS = 24;
const MAX_BOUNDED_AGE_HOURS = 168;
const DECIMAL_PATTERN = /^(?:\d+(?:\.\d+)?|\.\d+)$/;

// Invariant: lane reuse freshness is bounded to (0, 168] hours, defaulting to 24h so
// consumers with mutable external dependencies do not widen reuse unless they opt in.
function parseMaxAgeHours(raw) {
  if (raw === undefined) return { ok: true, hours: DEFAULT_MAX_AGE_HOURS };
  if (typeof raw === 'number') {
    if (Number.isFinite(raw) && raw > 0 && raw <= MAX_BOUNDED_AGE_HOURS) {
      return { ok: true, hours: raw };
    }
    return {
      ok: false,
      reason: `invalid max-age-hours '${raw}' (must be > 0 and <= ${MAX_BOUNDED_AGE_HOURS})`,
    };
  }
  const trimmed = String(raw).trim();
  const hours = Number(trimmed);
  if (!trimmed || !DECIMAL_PATTERN.test(trimmed) || !Number.isFinite(hours) || hours <= 0 || hours > MAX_BOUNDED_AGE_HOURS) {
    return {
      ok: false,
      reason: `invalid max-age-hours '${raw}' (must be > 0 and <= ${MAX_BOUNDED_AGE_HOURS})`,
    };
  }
  return { ok: true, hours };
}

function ageHours(timestamp, nowMs) {
  const parsed = Date.parse(timestamp || '');
  if (!Number.isFinite(parsed) || !Number.isFinite(nowMs)) return null;
  const diff = nowMs - parsed;
  if (diff < 0) return null;
  return Math.round((diff / 3600000) * 10) / 10;
}

function buildPreSearchDecisions(lanes, { reasonCode, reason, maxAgeHours = null }) {
  const decisions = {};
  for (const [key, job] of Object.entries(lanes || {})) {
    decisions[key] = {
      reused: false,
      decision: 'execute',
      job,
      reason_code: reasonCode,
      reason,
      max_age_hours: maxAgeHours,
    };
  }
  return decisions;
}

const NON_REUSE_PRIORITY = [
  'contradicted_pr_evidence',
  'contradicted_default_branch',
  'revoked_by_older_rerun',
  'unverified_pr_ownership',
  'rate_limited',
  'api_limit_exceeded',
  'incomplete_pr_chronology',
  'default_branch_api_error',
  'unavailable_pr_evidence',
  'merged_pr_api_error',
  'push_contradiction',
  'blocked_by_pr_refusal',
  'expired_candidates',
  'receipt_mismatch',
  'job_not_successful',
  'missing_receipt',
  'rerun_attempt_cannot_prove',
  'job_not_in_run',
  'job_inspection_limit',
  'inputs_mismatch_local',
  'fork_merged_pr',
  'ambiguous_merged_pr',
  'wrong_base_branch',
  'different_merge_commit',
  'unmerged_pr',
  'no_merged_pr',
  'no_pr_runs',
  'default_branch_unavailable',
  'no_default_branch_runs',
  'source_not_checked',
];

function reasonRank(code) {
  const index = NON_REUSE_PRIORITY.indexOf(code);
  return index === -1 ? NON_REUSE_PRIORITY.length : index;
}

function summarizeLaneDecision({
  jobName,
  reused,
  proof,
  prDiagnostic,
  trustedDiagnostic,
  maxAgeHours,
  nowMs,
  prNumber,
  releaseOnly = false,
  defaultBranch,
}) {
  if (reused && proof?.run) {
    const completedAt = proof.run.updated_at || proof.run.created_at || null;
    const age = ageHours(completedAt, nowMs);
    const shaShort = (proof.run.head_sha || '').slice(0, 7);
    const ageText = age === null ? 'unknown age' : `age ${age}h <= ${maxAgeHours}h`;
    const attempt = proof.run.run_attempt ?? 1;
    if (proof.source === 'default_branch') {
      const reasonCode = releaseOnly ? 'reused_release_base_default_branch_proof' : 'reused_default_branch_proof';
      const branchLabel = defaultBranch ? `'${defaultBranch}'` : 'default branch';
      return {
        reused: true,
        decision: 'reused',
        job: jobName,
        reason_code: reasonCode,
        reason: `reused from ${releaseOnly ? 'release-base ' : ''}default branch ${branchLabel} push run ${proof.run.id} (${shaShort}, attempt ${attempt}, ${ageText})`,
        max_age_hours: maxAgeHours,
        provenance: {
          source: 'default_branch',
          branch: defaultBranch || null,
          run_id: proof.run.id,
          run_attempt: attempt,
          head_sha: proof.run.head_sha || null,
          completed_at: completedAt,
          age_hours: age,
          release_only: Boolean(releaseOnly),
        },
      };
    }
    const reasonCode = releaseOnly ? 'reused_release_base_pr_proof' : 'reused_pr_proof';
    const prLabel = prNumber ? `PR #${prNumber}` : 'PR';
    return {
      reused: true,
      decision: 'reused',
      job: jobName,
      reason_code: reasonCode,
      reason: `reused from ${releaseOnly ? 'release-base ' : ''}${prLabel} run ${proof.run.id} (${shaShort}, attempt ${attempt}, ${ageText})`,
      max_age_hours: maxAgeHours,
      provenance: {
        source: 'pull_request',
        pull_request: prNumber ?? null,
        run_id: proof.run.id,
        run_attempt: attempt,
        head_sha: proof.run.head_sha || null,
        completed_at: completedAt,
        age_hours: age,
        release_only: Boolean(releaseOnly),
      },
    };
  }

  const sources = {};
  const parts = [];
  const codes = [];
  if (prDiagnostic) {
    sources.pull_request = prDiagnostic;
    if (prDiagnostic.reason_code) codes.push(prDiagnostic.reason_code);
    if (prDiagnostic.detail) {
      const prefix = prNumber ? `PR #${prNumber}` : 'PR source';
      parts.push(`${prefix}: ${prDiagnostic.detail}`);
    }
  }
  if (trustedDiagnostic) {
    sources.default_branch = trustedDiagnostic;
    if (trustedDiagnostic.reason_code) codes.push(trustedDiagnostic.reason_code);
    if (trustedDiagnostic.detail) {
      const prefix = defaultBranch ? `default branch '${defaultBranch}'` : 'default branch';
      parts.push(`${prefix}: ${trustedDiagnostic.detail}`);
    }
  }
  codes.sort((left, right) => reasonRank(left) - reasonRank(right));
  const reasonCode = codes[0] || 'no_matching_proof';
  const reason = parts.length ? parts.join('; ') : 'no reusable evidence found';
  return {
    reused: false,
    decision: 'execute',
    job: jobName,
    reason_code: reasonCode,
    reason,
    max_age_hours: maxAgeHours,
    sources,
  };
}

function formatDecisionLog(laneKey, decision) {
  return `Lane '${laneKey}' (${decision.job}): ${decision.decision} — ${decision.reason}`;
}

module.exports = {
  DEFAULT_MAX_AGE_HOURS,
  MAX_BOUNDED_AGE_HOURS,
  parseMaxAgeHours,
  ageHours,
  buildPreSearchDecisions,
  summarizeLaneDecision,
  formatDecisionLog,
};
