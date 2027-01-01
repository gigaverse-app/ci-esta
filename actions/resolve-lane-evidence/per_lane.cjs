// Thin JavaScript boundary for per-lane input scoping and per-lane receipt resolution.
// Policy, config parsing, glob matching, and local Git hashing live in `per_lane_inputs.py`;
// this module owns only subprocess invocation, GitHub Git API fallback, and `resolveLanes` wiring.
const path = require('node:path');
const { spawn } = require('node:child_process');
const { inventoryIdentity, validationReceipt } = require('./inputs.cjs');
const { resolveLanes } = require('./lanes.cjs');
const { classifyEventEligibility, buildPreSearchDecisions } = require('./decisions.cjs');
const { proofTarget } = require('./merged.cjs');
const { evidenceSearch } = require('../resolve-incremental-pr-base/search.cjs');
const { resolveIncrementalPrBase } = require('../resolve-incremental-pr-base/resolve.cjs');
const { trustedPushProof } = require('./trusted.cjs');

const PYTHON_CMD = process.platform === 'win32' ? 'python' : 'python3';
const PYTHON_SCRIPT = path.join(__dirname, 'per_lane_inputs.py');
const PIN_FILES = ['uv.lock', 'pyproject.toml'];
const SUBPROCESS_TIMEOUT_MS = 15000;

function runPerLanePython(command, payload) {
  return new Promise((resolve) => {
    let stdout = '';
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    const child = spawn(PYTHON_CMD, ['-I', PYTHON_SCRIPT, command], {
      stdio: ['pipe', 'pipe', 'ignore'],
      windowsHide: true,
    });
    const timer = setTimeout(() => {
      child.kill();
      finish({ status: 'error', reason_code: 'per_lane_runtime_error', reason: `per-lane helper timed out (${command})` });
    }, SUBPROCESS_TIMEOUT_MS);
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    child.on('error', (error) => {
      clearTimeout(timer);
      finish({ status: 'error', reason_code: 'per_lane_runtime_error', reason: `per-lane helper failed: ${error.message}` });
    });
    child.on('close', (code) => {
      clearTimeout(timer);
      if (code !== 0) {
        return finish({
          status: 'error',
          reason_code: 'per_lane_runtime_error',
          reason: `per-lane helper exited with status ${code}`,
        });
      }
      try {
        const parsed = JSON.parse(stdout);
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          return finish({
            status: 'error',
            reason_code: 'per_lane_runtime_error',
            reason: 'per-lane helper returned non-object response',
          });
        }
        return finish(parsed);
      } catch (error) {
        return finish({
          status: 'error',
          reason_code: 'per_lane_runtime_error',
          reason: `per-lane helper returned invalid JSON (${error.message})`,
        });
      }
    });
    child.stdin.on('error', () => {});
    child.stdin.end(JSON.stringify(payload));
  });
}

async function validatePerLaneInputs({ lanesConfig, laneInputPaths }) {
  const trimmedConfig = String(lanesConfig || '').trim();
  const trimmedOverrides = String(laneInputPaths || '').trim();
  if (!trimmedConfig && !trimmedOverrides) {
    return { ok: true, perLane: false, lanesConfig: '' };
  }
  const result = await runPerLanePython('validate-inputs', {
    lanes_config: trimmedConfig,
    lane_input_paths: trimmedOverrides,
  });
  if (result.status !== 'ok') {
    return {
      ok: false,
      perLane: true,
      reasonCode: result.reason_code || 'invalid_lanes_config',
      reason: result.reason || 'invalid per-lane configuration',
    };
  }
  return {
    ok: true,
    perLane: Boolean(result.per_lane),
    lanesConfig: result.lanes_config || '',
  };
}

async function fetchRemoteTreeAndConfig({ github, repo, targetSha, lanesConfigPath }) {
  const { data: commit } = await github.rest.git.getCommit({ ...repo, commit_sha: targetSha });
  if (!commit?.tree?.sha) {
    throw new Error(`commit ${targetSha} has no tree`);
  }
  const seenTrees = new Map();
  const fetchTree = (treeSha, recursive) => {
    const key = `${treeSha}:${recursive ? '1' : '0'}`;
    if (!seenTrees.has(key)) {
      seenTrees.set(key, Promise.resolve().then(async () => {
        const params = recursive ? { ...repo, tree_sha: treeSha, recursive: '1' } : { ...repo, tree_sha: treeSha };
        const { data } = await github.rest.git.getTree(params);
        if (data.truncated) throw new Error(`repository tree ${treeSha} is truncated`);
        return data.tree || [];
      }));
    }
    return seenTrees.get(key);
  };

  const rootItems = await fetchTree(commit.tree.sha, true);
  const leaves = [];
  const subtrees = [];
  for (const item of rootItems) {
    if (item.type === 'tree') subtrees.push(item);
    else leaves.push({ path: item.path, mode: item.mode, sha: item.sha, type: item.type });
  }
  // If the GitHub client ignored `recursive: '1'` (for example a non-recursive test fake),
  // expand any tree entries that lack descendants in the returned listing in O(N) time.
  const expandedDirs = new Set();
  for (const item of rootItems) {
    let slash = item.path.indexOf('/');
    while (slash !== -1) {
      expandedDirs.add(item.path.slice(0, slash));
      slash = item.path.indexOf('/', slash + 1);
    }
  }
  const expandSubtree = async (treeSha, prefix) => {
    const children = await fetchTree(treeSha, false);
    const nested = [];
    for (const child of children) {
      const fullPath = prefix ? `${prefix}/${child.path}` : child.path;
      if (child.type === 'tree') nested.push(expandSubtree(child.sha, fullPath));
      else leaves.push({ path: fullPath, mode: child.mode, sha: child.sha, type: child.type });
    }
    if (nested.length) await Promise.all(nested);
  };
  const unexpanded = subtrees.filter((dir) => !expandedDirs.has(dir.path));
  if (unexpanded.length) {
    await Promise.all(unexpanded.map((dir) => expandSubtree(dir.sha, dir.path)));
  }

  let configText = null;
  if (lanesConfigPath) {
    const configEntry = leaves.find((entry) => entry.path === lanesConfigPath);
    if (!configEntry) {
      return {
        ok: false,
        reasonCode: 'missing_lanes_config',
        reason: `lanes-config '${lanesConfigPath}' not found in commit tree`,
      };
    }
    if (configEntry.mode === '120000' || configEntry.mode === '160000') {
      return {
        ok: false,
        reasonCode: 'invalid_lanes_config',
        reason: `lanes-config '${lanesConfigPath}' must be a regular file (mode ${configEntry.mode})`,
      };
    }
    const { data: blob } = await github.rest.git.getBlob({ ...repo, file_sha: configEntry.sha });
    const rawBytes = Buffer.from(blob.content || '', blob.encoding === 'base64' ? 'base64' : 'utf8');
    try {
      configText = new TextDecoder('utf-8', { fatal: true }).decode(rawBytes);
    } catch {
      return {
        ok: false,
        reasonCode: 'invalid_lanes_config',
        reason: `lanes-config '${lanesConfigPath}' is not valid UTF-8`,
      };
    }
  }
  return { ok: true, entries: leaves, configText };
}

async function resolvePerLaneReceipts({
  github,
  shared,
  repo,
  targetSha,
  lanes,
  laneKeys,
  inputPaths,
  lanesConfigPath,
  laneInputPaths,
  executionContext,
  workspace,
  core,
}) {
  const laneOrder = Object.keys(lanes);
  const basePayload = {
    lane_keys: laneOrder,
    planner_lane_keys: laneKeys,
    input_paths: inputPaths,
    lanes_config: lanesConfigPath,
    lane_input_paths: laneInputPaths,
  };
  let remoteSnapshot = null;
  const runResolve = async (normalizedBlobs) => {
    if (!remoteSnapshot) {
      const local = await runPerLanePython('resolve-local', {
        ...basePayload,
        workspace: workspace || '',
        target_sha: targetSha,
        normalized_blobs: normalizedBlobs,
      });
      if (local.status !== 'git_unavailable') return local;
      try {
        remoteSnapshot = await fetchRemoteTreeAndConfig({ github, repo, targetSha, lanesConfigPath });
      } catch (error) {
        return {
          status: 'error',
          reason_code: 'git_tree_unavailable',
          reason: `could not read repository tree for ${targetSha} (${error.message})`,
        };
      }
      if (!remoteSnapshot.ok) {
        return {
          status: 'error',
          reason_code: remoteSnapshot.reasonCode,
          reason: remoteSnapshot.reason,
        };
      }
    }
    return runPerLanePython('resolve-tree', {
      ...basePayload,
      entries: remoteSnapshot.entries,
      config_text: remoteSnapshot.configText,
      normalized_blobs: normalizedBlobs,
    });
  };

  let result = await runResolve({});
  if (result.status !== 'ok') {
    return {
      ok: false,
      reasonCode: result.reason_code || 'invalid_lanes_config',
      reason: result.reason || 'could not resolve per-lane inputs',
    };
  }

  // Reuse inputs.cjs pin normalization for uv.lock / pyproject.toml when dependency-token is provided.
  if (shared && Array.isArray(result.matched_pin_files) && result.matched_pin_files.length) {
    try {
      const normalizedBlobs = {};
      await Promise.all(
        result.matched_pin_files.map(async (pinFile) => {
          normalizedBlobs[pinFile] = await inventoryIdentity(github, shared, repo, targetSha, [pinFile]);
        }),
      );
      const normalizedResult = await runResolve(normalizedBlobs);
      if (normalizedResult.status === 'ok') result = normalizedResult;
    } catch (error) {
      core?.warning?.(`Could not normalize backend-common pins for per-lane receipts (${error.message}); pins are compared exactly.`);
    }
  }

  const identities = result.identities || {};
  const patterns = result.patterns || {};
  const failures = result.failures || {};
  const receipts = {};
  for (const key of laneOrder) {
    receipts[key] = identities[key] ? validationReceipt(identities[key], executionContext) : '';
  }

  const nonEmptyReceipts = Object.values(receipts).filter(Boolean);
  const uniqueReceipts = [...new Set(nonEmptyReceipts)];
  const allSucceeded = laneOrder.length > 0 && laneOrder.every((key) => Boolean(receipts[key]));
  const singleReceipt = allSucceeded && uniqueReceipts.length === 1 ? uniqueReceipts[0] : '';
  // When lanes use distinct receipts, every ReusedLane entry carries its own real receipt
  // so ci_observability/efficiency.py verifies each job against its actual step name.
  const measurementReceipt = singleReceipt || (uniqueReceipts.length > 0 ? 'per-lane' : '');

  return {
    ok: true,
    receipts,
    identities,
    patterns,
    failures,
    singleReceipt,
    measurementReceipt,
    validLaneCount: Object.keys(identities).length,
    usedLocalGit: !remoteSnapshot,
  };
}

function createPerLaneMatcher({ workspace, targetSha, patternsByLane, ignorePinFiles, evidenceCache }) {
  const validPatterns = Object.fromEntries(
    Object.entries(patternsByLane || {}).filter(([, pats]) => Array.isArray(pats) && pats.length > 0),
  );
  if (!workspace || !Object.keys(validPatterns).length) return () => null;
  return (laneKey) => {
    if (!validPatterns[laneKey]) return null;
    return async (candidateShas) => {
      const unique = [...new Set((candidateShas || []).filter(Boolean))].sort();
      if (!unique.length) return new Map();
      const cacheKey = `per-lane-local-match:${targetSha}:${unique.join(',')}`;
      if (!evidenceCache.has(cacheKey)) {
        evidenceCache.set(
          cacheKey,
          runPerLanePython('match-candidates', {
            workspace,
            target_sha: targetSha,
            lane_patterns: validPatterns,
            ignore_paths: ignorePinFiles ? PIN_FILES : [],
            candidates: unique,
          }).then((res) => (res.status === 'ok' && res.matches ? res.matches : null)),
        );
      }
      const allMatches = await evidenceCache.get(cacheKey);
      const laneMap = allMatches?.[laneKey];
      return laneMap && typeof laneMap === 'object' ? new Map(Object.entries(laneMap)) : null;
    };
  };
}

async function resolveAllPerLaneEvidence({
  lanes,
  receipts,
  failures,
  jobCompletions,
  checkPr,
  checkTrusted,
  core,
  maxAgeHours,
  nowMs,
  prNumber,
  releaseOnly,
  defaultBranch,
  prSkipDiagnostic,
  makeResolvePr,
  makeResolveTrusted,
}) {
  // Group valid lanes by (jobName, receipt) so identical pairs deduplicate while
  // preserving per-pair PR-before-trusted refusal ordering inside resolveLanes.
  const groups = new Map();
  for (const [key, jobName] of Object.entries(lanes)) {
    const laneReceipt = receipts[key];
    if (!laneReceipt) continue;
    const groupKey = JSON.stringify([jobName, laneReceipt]);
    if (!groups.has(groupKey)) {
      groups.set(groupKey, { jobName, receipt: laneReceipt, laneEntries: {} });
    }
    groups.get(groupKey).laneEntries[key] = jobName;
  }

  const groupResults = await Promise.all(
    [...groups.values()].map(async (group) => {
      const firstKey = Object.keys(group.laneEntries)[0];
      return resolveLanes({
        lanes: group.laneEntries,
        jobCompletions,
        checkPr,
        checkTrusted,
        core,
        receipt: group.receipt,
        maxAgeHours,
        nowMs,
        prNumber,
        releaseOnly,
        defaultBranch,
        prSkipDiagnostic,
        resolvePr: makeResolvePr(group.receipt),
        resolveTrusted: makeResolveTrusted(firstKey, group.receipt),
      });
    }),
  );

  const mergedReused = {};
  const mergedDecisions = {};
  const measuredByLane = new Map();
  for (const res of groupResults) {
    Object.assign(mergedReused, res.reused);
    Object.assign(mergedDecisions, res.decisions);
    for (const item of res.measuredLanes) {
      if (!measuredByLane.has(item.lane)) measuredByLane.set(item.lane, []);
      measuredByLane.get(item.lane).push(item);
    }
  }

  // Assemble outputs in exact declaration order of `lanes` for deterministic artifacts.
  const reused = {};
  const measuredLanes = [];
  const decisions = {};
  for (const [key, jobName] of Object.entries(lanes)) {
    if (mergedDecisions[key]) {
      decisions[key] = mergedDecisions[key];
    } else {
      const fail = failures[key] || {
        reason_code: 'missing_lane_inputs',
        reason: `lane '${key}' has no valid receipt`,
      };
      decisions[key] = {
        reused: false,
        decision: 'execute',
        job: jobName,
        reason_code: fail.reason_code,
        reason: fail.reason,
        max_age_hours: maxAgeHours,
      };
    }
    if (mergedReused[key] === true) {
      reused[key] = true;
      measuredLanes.push(...(measuredByLane.get(key) || []));
    }
  }
  return { reused, measuredLanes, decisions };
}

async function runPerLaneMode({
  github,
  shared,
  context,
  core,
  logWarn,
  actionPath,
  lanes,
  laneKeysRaw,
  inputPaths,
  lanesConfigPath,
  laneInputPathsRaw,
  executionContext,
  freshness,
  attempt,
  afterMerge,
  releaseVersion,
  testedMergeSha,
  workspace,
  evidenceCache,
  jobCompletions,
}) {
  let parsedLaneKeys = {};
  try { parsedLaneKeys = JSON.parse(laneKeysRaw || '{}'); } catch { parsedLaneKeys = {}; }
  const resolveForSha = (targetSha) => resolvePerLaneReceipts({
    github,
    shared,
    repo: context.repo,
    targetSha,
    lanes,
    laneKeys: parsedLaneKeys,
    inputPaths,
    lanesConfigPath,
    laneInputPaths: laneInputPathsRaw || '',
    executionContext,
    workspace: workspace || '',
    core,
  });

  const failClosed = (reasonCode, reason, releaseOnly = false) => {
    core.setOutput('release-only', releaseOnly);
    core.setOutput('receipt', '');
    core.setOutput('receipts', '{}');
    logWarn(`${reason}; executing all lanes fresh without reuse.`);
    return {
      earlyExit: true,
      decisions: buildPreSearchDecisions(lanes, {
        reasonCode,
        reason,
        maxAgeHours: freshness.ok ? freshness.hours : null,
      }),
    };
  };

  let target = { pr: context.payload.pull_request, sha: testedMergeSha, releaseOnly: false, prReason: null };
  let perLaneResolved;
  if (!releaseVersion) {
    perLaneResolved = await resolveForSha(testedMergeSha);
    if (!perLaneResolved.ok) {
      return failClosed(perLaneResolved.reasonCode, perLaneResolved.reason, false);
    }
    if (freshness.ok && perLaneResolved.validLaneCount > 0) {
      target = await proofTarget({
        github, context, core, paths: [], hasScopedInputs: true, evidenceCache, actionPath,
        sha: testedMergeSha, attempt, afterMerge, releaseVersion: false,
      });
    }
  } else {
    if (freshness.ok) {
      target = await proofTarget({
        github, context, core, paths: [], hasScopedInputs: true, evidenceCache, actionPath,
        sha: testedMergeSha, attempt, afterMerge, releaseVersion: true,
      });
    }
    perLaneResolved = await resolveForSha(target.sha);
    if (!perLaneResolved.ok) {
      return failClosed(perLaneResolved.reasonCode, perLaneResolved.reason, target.releaseOnly);
    }
  }

  core.setOutput('release-only', target.releaseOnly);
  core.setOutput('receipt', perLaneResolved.singleReceipt);
  core.setOutput('receipts', JSON.stringify(perLaneResolved.receipts));

  const pr = target.pr;
  const repoFullName = `${context.repo.owner}/${context.repo.repo}`;
  const eligibility = classifyEventEligibility({
    eventName: context.eventName,
    ref: context.ref,
    attempt,
    afterMerge,
    pathsCount: perLaneResolved.validLaneCount,
    pr,
    repoFullName,
  });

  if (!freshness.ok) {
    logWarn(`${freshness.reason}; executing fresh without reuse.`);
    return {
      earlyExit: false,
      reused: {},
      measuredLanes: [],
      measurementReceipt: perLaneResolved.measurementReceipt,
      decisions: buildPreSearchDecisions(lanes, {
        reasonCode: 'invalid_max_age_hours',
        reason: freshness.reason,
        maxAgeHours: null,
      }),
    };
  }
  if (!eligibility.eligible) {
    return {
      earlyExit: false,
      reused: {},
      measuredLanes: [],
      measurementReceipt: perLaneResolved.measurementReceipt,
      decisions: buildPreSearchDecisions(lanes, {
        reasonCode: eligibility.reasonCode,
        reason: eligibility.reason,
        maxAgeHours: freshness.hours,
      }),
    };
  }
  if (perLaneResolved.validLaneCount === 0) {
    const decisions = {};
    for (const [key, job] of Object.entries(lanes)) {
      const fail = perLaneResolved.failures[key] || {
        reason_code: 'missing_lane_inputs',
        reason: `lane '${key}' has no valid receipt`,
      };
      decisions[key] = {
        reused: false,
        decision: 'execute',
        job,
        reason_code: fail.reason_code,
        reason: fail.reason,
        max_age_hours: freshness.hours,
      };
    }
    return {
      earlyExit: false,
      reused: {},
      measuredLanes: [],
      measurementReceipt: perLaneResolved.measurementReceipt,
      decisions,
    };
  }

  const maxAgeHours = freshness.hours;
  const checkPr = Boolean(pr?.head?.repo?.full_name === repoFullName);
  const defaultBranch = context.payload.repository?.default_branch || null;
  const search = evidenceSearch(github, context, evidenceCache);
  const laneMatcher = perLaneResolved.usedLocalGit
    ? createPerLaneMatcher({
        workspace: workspace || '',
        targetSha: target.sha,
        patternsByLane: perLaneResolved.patterns,
        ignorePinFiles: Boolean(shared),
        evidenceCache,
      })
    : () => null;
  const resolved = await resolveAllPerLaneEvidence({
    lanes,
    receipts: perLaneResolved.receipts,
    failures: perLaneResolved.failures,
    jobCompletions,
    checkPr,
    checkTrusted: true,
    core,
    maxAgeHours,
    nowMs: search.nowMs,
    prNumber: pr?.number ?? null,
    releaseOnly: target.releaseOnly,
    defaultBranch,
    prSkipDiagnostic: target.prReason || {
      checked: false,
      reason_code: 'source_not_checked',
      detail: 'no same-repository pull request context available',
    },
    makeResolvePr: (laneReceipt) => (jobName, onReuse, onDecision) => resolveIncrementalPrBase({
      github, context, core, evidenceCache, fallbackBaseSha: pr.base.sha, headSha: pr.head.sha,
      headRef: pr.head.ref, pullRequestNumber: pr.number, pullRequestCreatedAt: pr.created_at,
      evidenceJobName: jobName, evidenceStepName: laneReceipt,
      sameHeadOnly: true, maxAgeHours,
      conservativeFailures: true,
      onReuse,
      onDecision,
    }),
    makeResolveTrusted: (laneKey, laneReceipt) => (jobName, onDecision) => trustedPushProof({
      github, context, core, jobName, receipt: laneReceipt, maxAgeHours,
      inputMatcher: laneMatcher(laneKey),
      cache: evidenceCache,
      onDecision,
    }),
  });
  search.audit(core, 'complete', Object.keys(lanes));
  return {
    earlyExit: false,
    reused: resolved.reused,
    measuredLanes: resolved.measuredLanes,
    measurementReceipt: perLaneResolved.measurementReceipt,
    decisions: resolved.decisions,
  };
}

module.exports = {
  validatePerLaneInputs,
  resolvePerLaneReceipts,
  createPerLaneMatcher,
  resolveAllPerLaneEvidence,
  runPerLaneMode,
};
