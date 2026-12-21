'use strict';

const {
  DEFAULT_STATUS_CONTEXT,
  SHA_RE,
  buildPytestEvidenceStatus,
} = require('./status.cjs');

const CONTEXT_NAME_RE = /^[^\x00-\x1f\x7f]{1,255}$/;
const NON_RETRYABLE_HTTP_STATUSES = new Set([400, 401, 404, 422]);
const DEFAULT_MAX_ATTEMPTS = 3;
const DEFAULT_BASE_DELAY_MS = 2000;

function isSameRepositoryPullRequest(context) {
  const owner = context?.repo?.owner;
  const repo = context?.repo?.repo;
  const pr = context?.payload?.pull_request;
  if (typeof owner !== 'string' || !owner || typeof repo !== 'string' || !repo) return false;
  if (!pr?.base?.repo || !pr?.head?.repo) return false;
  const repository = `${owner}/${repo}`;
  if (pr.base.repo.full_name !== repository || pr.head.repo.full_name !== repository) return false;
  if (pr.base.repo.id !== undefined || pr.head.repo.id !== undefined) {
    if (pr.base.repo.id !== pr.head.repo.id) return false;
  }
  return true;
}

// INVARIANT: Target commit SHA, base SHA, and target_url come solely from GitHub's
// trusted workflow context so untrusted inputs cannot target an arbitrary commit SHA.
function resolveTrustedTarget(context) {
  const owner = context?.repo?.owner;
  const repo = context?.repo?.repo;
  const serverUrl = context?.serverUrl;
  const runId = Number(context?.runId);
  if (typeof owner !== 'string' || !owner || typeof repo !== 'string' || !repo) {
    throw new Error('Missing repository owner or name in GitHub event context.');
  }
  if (typeof serverUrl !== 'string' || !/^https?:\/\/\S+$/.test(serverUrl)) {
    throw new Error('Missing or invalid serverUrl in GitHub event context.');
  }
  const normalizedServerUrl = serverUrl.replace(/\/+$/, '');
  if (!Number.isInteger(runId) || runId <= 0) {
    throw new Error('Missing or invalid runId in GitHub event context.');
  }

  const eventName = context?.eventName;
  if (eventName === 'pull_request') {
    const headSha = context?.payload?.pull_request?.head?.sha;
    if (typeof headSha !== 'string' || !SHA_RE.test(headSha)) {
      throw new Error('Missing or invalid pull_request.head.sha in GitHub event context.');
    }
    const baseSha = context?.payload?.pull_request?.base?.sha ?? '';
    return {
      owner,
      repo,
      sha: headSha,
      prBaseSha: typeof baseSha === 'string' ? baseSha : '',
      sameRepo: isSameRepositoryPullRequest(context),
      targetUrl: `${normalizedServerUrl}/${owner}/${repo}/actions/runs/${runId}`,
    };
  }

  const sha = context?.sha;
  if (typeof sha !== 'string' || !SHA_RE.test(sha)) {
    throw new Error('Missing or invalid commit sha in GitHub event context.');
  }
  return {
    owner,
    repo,
    sha,
    prBaseSha: '',
    sameRepo: false,
    targetUrl: `${normalizedServerUrl}/${owner}/${repo}/actions/runs/${runId}`,
  };
}

function validateStatusContext(statusContext) {
  const trimmed = String(statusContext ?? '').trim() || DEFAULT_STATUS_CONTEXT;
  if (!CONTEXT_NAME_RE.test(trimmed)) {
    throw new Error('Status context must be 1-255 printable characters.');
  }
  return trimmed;
}

function isRetryableError(error) {
  const status = error?.status ?? error?.response?.status;
  if (typeof status === 'number' && NON_RETRYABLE_HTTP_STATUSES.has(status)) {
    return false;
  }
  return true;
}

function defaultSleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function publishPytestEvidence({
  github,
  context,
  core,
  planResult,
  testResult,
  gateStatus,
  shardCount = '',
  releaseOnly = false,
  statusContext = DEFAULT_STATUS_CONTEXT,
  failureReason = '',
  runAttempt = process.env.GITHUB_RUN_ATTEMPT ?? '',
  maxAttempts = DEFAULT_MAX_ATTEMPTS,
  baseDelayMs = DEFAULT_BASE_DELAY_MS,
  sleep = defaultSleep,
}) {
  const resolvedContext = validateStatusContext(statusContext);
  const attemptsLimit = Number(maxAttempts);
  if (!Number.isInteger(attemptsLimit) || attemptsLimit < 1 || attemptsLimit > 5) {
    throw new Error('maxAttempts must be an integer between 1 and 5.');
  }

  const target = resolveTrustedTarget(context);
  const status = buildPytestEvidenceStatus({
    eventName: context.eventName,
    runAttempt,
    prBaseSha: target.prBaseSha,
    sameRepo: target.sameRepo,
    planResult,
    testResult,
    gateStatus,
    shardCount,
    releaseOnly,
    failureReason,
  });

  const payload = {
    owner: target.owner,
    repo: target.repo,
    sha: target.sha,
    state: status.state,
    context: resolvedContext,
    description: status.description,
    target_url: target.targetUrl,
  };

  let lastError;
  for (let attempt = 1; attempt <= attemptsLimit; attempt += 1) {
    try {
      await github.rest.repos.createCommitStatus(payload);
      return {
        ...payload,
        reusable: status.reusable,
        attempts: attempt,
      };
    } catch (error) {
      lastError = error;
      core?.warning?.(
        `createCommitStatus attempt ${attempt}/${attemptsLimit} failed: ${error?.message || String(error)}`,
      );
      if (attempt < attemptsLimit && isRetryableError(error)) {
        await sleep(attempt * baseDelayMs);
      } else {
        break;
      }
    }
  }
  throw lastError;
}

module.exports = {
  DEFAULT_BASE_DELAY_MS,
  DEFAULT_MAX_ATTEMPTS,
  isRetryableError,
  isSameRepositoryPullRequest,
  publishPytestEvidence,
  resolveTrustedTarget,
  validateStatusContext,
};
