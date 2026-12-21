'use strict';

const SHA_RE = /^[0-9a-f]{40}$/;
const DEFAULT_STATUS_CONTEXT = 'ci-observability/python-tests';
const REUSABLE_STATUS_PREFIX = 'Default gate passed; base=';
const REUSABLE_DESCRIPTION_RE = /^Default gate passed; base=([0-9a-f]{40})$/;
const RELEASE_ONLY_SKIP_DESCRIPTION = 'Release-only metadata change; Python tests skipped';
const MAX_DESCRIPTION_LENGTH = 140;

function sanitizeDescription(text) {
  const singleLine = String(text ?? '').replace(/[\r\n\t]+/g, ' ').trim();
  return singleLine.length > MAX_DESCRIPTION_LENGTH
    ? `${singleLine.slice(0, MAX_DESCRIPTION_LENGTH - 3)}...`
    : singleLine;
}

function formatReusableDescription(baseSha) {
  if (typeof baseSha !== 'string' || !SHA_RE.test(baseSha)) {
    throw new Error('Reusable pytest status requires a 40-character hexadecimal pull request base SHA.');
  }
  return `${REUSABLE_STATUS_PREFIX}${baseSha}`;
}

function parseReusableDescription(description) {
  if (typeof description !== 'string') {
    return { reusable: false, baseSha: null };
  }
  const match = REUSABLE_DESCRIPTION_RE.exec(description);
  if (!match) {
    return { reusable: false, baseSha: null };
  }
  return { reusable: true, baseSha: match[1] };
}

// INVARIANT: Only a green commit status bound to the exact context, workflow run URL,
// reusable base-provenance description, and expected PR base SHA may admit pytest reuse.
function parseReusablePytestStatus(status, { contextName, runUrl, expectedBaseSha } = {}) {
  if (!status || typeof status !== 'object') {
    return { reusable: false, baseSha: null };
  }
  if (status.state !== 'success') {
    return { reusable: false, baseSha: null };
  }
  if (contextName !== undefined && status.context !== contextName) {
    return { reusable: false, baseSha: null };
  }
  if (runUrl !== undefined && status.target_url !== runUrl) {
    return { reusable: false, baseSha: null };
  }
  const parsed = parseReusableDescription(status.description);
  if (!parsed.reusable) {
    return { reusable: false, baseSha: null };
  }
  if (expectedBaseSha !== undefined) {
    if (typeof expectedBaseSha !== 'string' || !SHA_RE.test(expectedBaseSha) || parsed.baseSha !== expectedBaseSha) {
      return { reusable: false, baseSha: null };
    }
  }
  return parsed;
}

/**
 * Compute the truthful commit status verdict and description for a pytest merge gate.
 *
 * INVARIANT: fail closed. Any test result other than `success` publishes `failure`,
 * except when planning positively proved zero selected tests (`planResult === 'success'`
 * and `shardCount === '0'` with `testResult === 'skipped'`) or a verified release-only
 * classification skipped both planning and testing. Verified release-only skips, reruns,
 * forks, non-PR events, missing base SHAs, and failures never emit a reusable description.
 */
function buildPytestEvidenceStatus({
  eventName,
  runAttempt,
  prBaseSha = '',
  sameRepo = false,
  planResult = '',
  testResult = '',
  gateStatus = '',
  shardCount = '',
  releaseOnly = false,
  failureReason = '',
}) {
  const normalizedPlan = String(planResult ?? '').trim();
  const normalizedTest = String(testResult ?? '').trim();
  const normalizedGate = String(gateStatus ?? '').trim();
  const normalizedShards = String(shardCount ?? '').trim();
  const normalizedAttempt = String(runAttempt ?? '').trim();
  const isPullRequest = eventName === 'pull_request';
  const isReleaseOnly = releaseOnly === true || releaseOnly === 'true';

  // A partial waiver must never fall through to a reusable ordinary pass.
  const ordinary = releaseOnly === false || releaseOnly === 'false' || releaseOnly === '';
  const verifiedReleaseOnly = isReleaseOnly && normalizedPlan === 'skipped' && normalizedTest === 'skipped';
  const planSucceeded = normalizedPlan === 'success';
  const noTestsSelected = planSucceeded && normalizedShards === '0';
  const testsPassed = normalizedTest === 'success' || (noTestsSelected && normalizedTest === 'skipped');
  const gatePassed = normalizedGate === 'success';

  const state = gatePassed && (verifiedReleaseOnly || (ordinary && planSucceeded && testsPassed))
    ? 'success'
    : 'failure';

  if (state === 'success' && verifiedReleaseOnly) {
    return {
      state: 'success',
      description: RELEASE_ONLY_SKIP_DESCRIPTION,
      reusable: false,
    };
  }

  if (state === 'success' && isPullRequest) {
    // INVARIANT: A pull_request event without a valid 40-hex base SHA cannot prove what
    // was validated; fail closed rather than publishing an ungrounded or malformed proof.
    if (typeof prBaseSha !== 'string' || !SHA_RE.test(prBaseSha)) {
      return {
        state: 'failure',
        description: 'Missing pull request base SHA',
        reusable: false,
      };
    }
    if (!sameRepo) {
      return {
        state: 'success',
        description: 'Default gate passed; fork pull request',
        reusable: false,
      };
    }
    if (normalizedAttempt !== '1') {
      const attemptLabel = /^[1-9][0-9]*$/.test(normalizedAttempt)
        ? `rerun attempt ${normalizedAttempt}`
        : 'unverified attempt';
      return {
        state: 'success',
        description: `Default gate passed; ${attemptLabel}`,
        reusable: false,
      };
    }
    return {
      state: 'success',
      description: formatReusableDescription(prBaseSha),
      reusable: true,
    };
  }

  if (state === 'success') {
    return {
      state: 'success',
      description: noTestsSelected ? 'No default tests selected' : `Python test matrix: ${normalizedTest}`,
      reusable: false,
    };
  }

  const customFailure = sanitizeDescription(failureReason);
  let description;
  if (customFailure) {
    description = customFailure.startsWith('Default gate passed')
      ? sanitizeDescription(`Gate failed: ${customFailure}`)
      : customFailure;
  } else if (!gatePassed) {
    description = sanitizeDescription(`Required validation: ${normalizedGate || 'unknown'}`);
  } else if (!ordinary) {
    description = 'Inconsistent release waiver and job results';
  } else if (!planSucceeded) {
    description = sanitizeDescription(`Test planning: ${normalizedPlan || 'unknown'}`);
  } else {
    description = sanitizeDescription(`Python test matrix: ${normalizedTest || 'unknown'}`);
  }

  return {
    state: 'failure',
    description,
    reusable: false,
  };
}

module.exports = {
  DEFAULT_STATUS_CONTEXT,
  MAX_DESCRIPTION_LENGTH,
  RELEASE_ONLY_SKIP_DESCRIPTION,
  REUSABLE_DESCRIPTION_RE,
  REUSABLE_STATUS_PREFIX,
  SHA_RE,
  buildPytestEvidenceStatus,
  formatReusableDescription,
  parseReusableDescription,
  parseReusablePytestStatus,
};
