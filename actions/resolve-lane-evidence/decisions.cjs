// Freshness bounds, event-eligibility classification, and structured per-lane decision explanations.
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

function headerValue(headers, name) {
  if (!headers || typeof headers !== 'object') return undefined;
  if (name in headers) return headers[name];
  const lower = name.toLowerCase();
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() === lower) return value;
  }
  return undefined;
}

function isRateLimitError(error) {
  const status = error?.status ?? error?.response?.status;
  if (status === 429) return true;
  if (status !== 403) return false;
  const remaining = headerValue(error?.response?.headers, 'x-ratelimit-remaining')
    ?? headerValue(error?.headers, 'x-ratelimit-remaining');
  if (remaining !== undefined && remaining !== null && String(remaining).trim() === '0') {
    return true;
  }
  const retryAfter = headerValue(error?.response?.headers, 'retry-after')
    ?? headerValue(error?.headers, 'retry-after');
  if (retryAfter !== undefined && retryAfter !== null && String(retryAfter).trim() !== '') {
    return true;
  }
  return /rate limit|secondary rate|abuse detection/i.test(error?.message || '');
}

// Single classifier for GitHub discovery API errors across PR and default-branch sources.
function classifyApiError(error, defaultCode) {
  if (isRateLimitError(error)) return 'rate_limited';
  const status = error?.status ?? error?.response?.status;
  if (status === 403) return 'permission_denied';
  if (/1,000-result completeness limit/i.test(error?.message || '')) return 'api_limit_exceeded';
  return defaultCode;
}

// Invariant: reuse only runs on first-attempt same-repository PRs or first-attempt
// branch pushes with reuse-after-merge=true and complete input-paths. Fork PRs,
// tag pushes, reruns, schedules, and manual dispatches never consume PR or default-branch proof.
function classifyEventEligibility({ eventName, ref, attempt, afterMerge, pathsCount, pr, repoFullName }) {
  const isPrEvent = eventName === 'pull_request';
  const isSameRepoPr = isPrEvent && pr?.head?.repo?.full_name === repoFullName;
  const isBranchPush = eventName === 'push' && Boolean(ref?.startsWith('refs/heads/'));
  const isEligiblePush = isBranchPush && afterMerge && pathsCount > 0;
  if (attempt === 1 && (isSameRepoPr || isEligiblePush)) {
    return { eligible: true, reasonCode: null, reason: null };
  }
  if (attempt !== 1) {
    return {
      eligible: false,
      reasonCode: 'rerun_attempt',
      reason: `attempt ${Number.isFinite(attempt) ? attempt : 'unknown'} executes fresh (only first attempts reuse evidence)`,
    };
  }
  if (isPrEvent && !isSameRepoPr) {
    return {
      eligible: false,
      reasonCode: 'fork_pull_request',
      reason: 'fork pull request executes fresh (same-repository PR required)',
    };
  }
  if (eventName === 'push' && !afterMerge) {
    return {
      eligible: false,
      reasonCode: 'after_merge_disabled',
      reason: 'push event requires reuse-after-merge=true',
    };
  }
  if (eventName === 'push' && !isBranchPush) {
    return {
      eligible: false,
      reasonCode: 'non_branch_push',
      reason: `push ref '${ref || ''}' is not a branch push (refs/heads/* required)`,
    };
  }
  if (eventName === 'push' && !pathsCount) {
    return {
      eligible: false,
      reasonCode: 'missing_input_paths',
      reason: 'reuse-after-merge requires non-empty input-paths',
    };
  }
  return {
    eligible: false,
    reasonCode: 'ineligible_event',
    reason: `event '${eventName}' does not reuse evidence`,
  };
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
  'permission_denied',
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

function buildReusedDecision({ jobName, proof, maxAgeHours, nowMs, prNumber, releaseOnly, defaultBranch }) {
  const completedAt = proof.completedAt;
  const age = ageHours(completedAt, nowMs);
  const shaShort = (proof.run.head_sha || '').slice(0, 7);
  const ageText = age === null ? 'unknown age' : `age ${age}h <= ${maxAgeHours}h`;
  const attempt = proof.run.run_attempt ?? 1;
  const isDefault = proof.source === 'default_branch';
  const reasonCode = isDefault
    ? (releaseOnly ? 'reused_release_base_default_branch_proof' : 'reused_default_branch_proof')
    : (releaseOnly ? 'reused_release_base_pr_proof' : 'reused_pr_proof');
  const originLabel = isDefault
    ? `default branch ${defaultBranch ? `'${defaultBranch}'` : 'default branch'} push`
    : (prNumber ? `PR #${prNumber}` : 'PR');
  const provenance = {
    source: isDefault ? 'default_branch' : 'pull_request',
    ...(isDefault ? { branch: defaultBranch || null } : { pull_request: prNumber ?? null }),
    run_id: proof.run.id,
    run_attempt: attempt,
    head_sha: proof.run.head_sha || null,
    completed_at: completedAt,
    age_hours: age,
    release_only: Boolean(releaseOnly),
  };
  return {
    reused: true,
    decision: 'reused',
    job: jobName,
    reason_code: reasonCode,
    reason: `reused from ${releaseOnly ? 'release-base ' : ''}${originLabel} run ${proof.run.id} (${shaShort}, attempt ${attempt}, ${ageText})`,
    max_age_hours: maxAgeHours,
    provenance,
  };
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
    return buildReusedDecision({ jobName, proof, maxAgeHours, nowMs, prNumber, releaseOnly, defaultBranch });
  }
  const sources = {};
  const parts = [];
  const codes = [];
  if (prDiagnostic) {
    sources.pull_request = prDiagnostic;
    if (prDiagnostic.reason_code) codes.push(prDiagnostic.reason_code);
    if (prDiagnostic.detail) {
      parts.push(`${prNumber ? `PR #${prNumber}` : 'PR source'}: ${prDiagnostic.detail}`);
    }
  }
  if (trustedDiagnostic) {
    sources.default_branch = trustedDiagnostic;
    if (trustedDiagnostic.reason_code) codes.push(trustedDiagnostic.reason_code);
    if (trustedDiagnostic.detail) {
      parts.push(`${defaultBranch ? `default branch '${defaultBranch}'` : 'default branch'}: ${trustedDiagnostic.detail}`);
    }
  }
  codes.sort((left, right) => reasonRank(left) - reasonRank(right));
  return {
    reused: false,
    decision: 'execute',
    job: jobName,
    reason_code: codes[0] || 'no_matching_proof',
    reason: parts.length ? parts.join('; ') : 'no reusable evidence found',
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
  isRateLimitError,
  classifyApiError,
  classifyEventEligibility,
  buildPreSearchDecisions,
  summarizeLaneDecision,
  formatDecisionLog,
};
