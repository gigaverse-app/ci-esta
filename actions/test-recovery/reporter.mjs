import { appendFileSync, mkdirSync } from "node:fs";
import path from "node:path";
import {
  FAILED_OUTCOMES,
  TEST_LIST_DELIMITER,
  assertContextMatches,
  atomicWriteFileSync,
  buildStateObject,
  checkStateCompleteness,
  computeCaseId,
  readStateFile,
  renderStepSummary,
  toPosixPath,
  validateRevision,
  validateTarget,
} from "./state.mjs";

function extractCaseIdentity(test, rootDir) {
  const fullPath = test.titlePath();
  const project = fullPath.length >= 2 ? fullPath[1] : "";
  const relativeFile = test.location?.file
    ? toPosixPath(path.relative(rootDir, test.location.file))
    : toPosixPath(fullPath[2] || "");
  const titlePath = fullPath.length >= 4 ? fullPath.slice(3) : [test.title];
  const normalizedTitlePath = titlePath.length > 0 ? titlePath : [test.title];
  const id = computeCaseId({ project, file: relativeFile, titlePath: normalizedTitlePath });
  return {
    id,
    project,
    file: relativeFile,
    titlePath: normalizedTitlePath,
    title: normalizedTitlePath.join(` ${TEST_LIST_DELIMITER} `),
  };
}

/**
 * Maps Playwright's TestCase + TestResult history onto our closed recovery outcome enum.
 * Explicitly distinguishes genuine skips (expectedStatus === "skipped") from interrupted or
 * did-not-run cases that Playwright's own test.outcome() folds into "skipped".
 */
export function classifyPlaywrightOutcome(test, latestResult) {
  const results = Array.isArray(test.results) && test.results.length > 0
    ? test.results
    : latestResult
      ? [latestResult]
      : [];
  if (results.length === 0) {
    return { outcome: "unfinished", durationMs: null, retries: 0 };
  }
  const finalResult = latestResult ?? results[results.length - 1];
  const retries = Math.max(
    0,
    Number.isInteger(finalResult.retry) ? finalResult.retry : results.length - 1,
  );
  const totalDuration = results.reduce(
    (sum, item) => sum + (Number.isFinite(item.duration) && item.duration >= 0 ? item.duration : 0),
    0,
  );
  const durationMs = Math.max(0, Math.round(totalDuration));

  if (finalResult.status === "interrupted") {
    return { outcome: "unfinished", durationMs, retries };
  }

  const pwOutcome = typeof test.outcome === "function" ? test.outcome() : "unexpected";
  if (pwOutcome === "expected") {
    return { outcome: "passed", durationMs, retries };
  }
  if (pwOutcome === "flaky") {
    return { outcome: "flaky", durationMs, retries };
  }
  if (pwOutcome === "skipped") {
    if (test.expectedStatus === "skipped" && finalResult.status === "skipped") {
      return { outcome: "skipped", durationMs, retries };
    }
    return { outcome: "unfinished", durationMs: null, retries };
  }
  if (finalResult.status === "timedOut") {
    return { outcome: "timedOut", durationMs, retries };
  }
  return { outcome: "failed", durationMs, retries };
}

function resolveReporterConfig(options = {}, env = process.env) {
  const listMode = options._mode === "list";
  const stateFile = options.stateFile ?? env.CI_ESTA_TEST_STATE ?? "";
  const revisionRaw = options.revision ?? env.CI_ESTA_TEST_REVISION ?? "";
  const targetRaw = options.target ?? env.CI_ESTA_TEST_TARGET ?? "";
  const previousFile = options.previousStateFile ?? env.CI_ESTA_TEST_PREVIOUS ?? "";
  const summaryFile = options.summaryFile ?? env.GITHUB_STEP_SUMMARY ?? "";

  if (listMode) {
    return { listMode: true };
  }

  if (typeof stateFile !== "string" || !stateFile.trim() || !path.isAbsolute(stateFile)) {
    throw new Error("CI_ESTA_TEST_STATE is required and must be an absolute JSON output path");
  }
  const revision = validateRevision(revisionRaw.trim(), "CI_ESTA_TEST_REVISION");
  const target = validateTarget(targetRaw.trim(), "CI_ESTA_TEST_TARGET");

  let previousState = null;
  if (typeof previousFile === "string" && previousFile.trim()) {
    previousState = readStateFile(previousFile.trim(), "CI_ESTA_TEST_PREVIOUS");
    assertContextMatches(previousState, { revision, target }, "CI_ESTA_TEST_PREVIOUS");
    if (previousState.cases.length === 0) {
      throw new Error("CI_ESTA_TEST_PREVIOUS contains zero test cases; refusing empty prior evidence");
    }
  }

  return {
    listMode: false,
    stateFile,
    revision,
    target,
    previousState,
    summaryFile: typeof summaryFile === "string" ? summaryFile.trim() : "",
  };
}

export default class TestRecoveryReporter {
  constructor(options = {}) {
    // Validated eagerly in constructor: Playwright does not swallow constructor errors,
    // so missing/mismatched context or corrupt prior state aborts before any test runs.
    this._config = resolveReporterConfig(options);
    this._rootDir = process.cwd();
    this._startedAt = new Date().toISOString();
    this._cases = new Map();
    this._fatalError = null;
    this._priorFailures = new Set();

    if (!this._config.listMode && this._config.previousState) {
      for (const item of this._config.previousState.cases) {
        if (FAILED_OUTCOMES.has(item.outcome)) this._priorFailures.add(item.id);
        this._cases.set(item.id, { ...item, titlePath: [...item.titlePath], source: "previous" });
      }
    }
  }

  printsToStdio() {
    return false;
  }

  _persist(runStatus, finishedAt = null) {
    if (this._config.listMode) return null;
    const now = new Date().toISOString();
    const state = buildStateObject({
      revision: this._config.revision,
      target: this._config.target,
      startedAt: this._startedAt,
      updatedAt: now,
      finishedAt,
      runStatus,
      cases: [...this._cases.values()],
    });
    atomicWriteFileSync(this._config.stateFile, `${JSON.stringify(state, null, 2)}\n`);
    return state;
  }

  _handleError(phase, error) {
    if (!this._fatalError) {
      this._fatalError = error;
    }
    console.error(`[ci-esta/test-recovery] ${phase} failed: ${error.message}`);
  }

  onBegin(config, suite) {
    if (this._config.listMode) return;
    try {
      this._rootDir = config?.rootDir || process.cwd();
      this._startedAt = new Date().toISOString();
      const seenInRun = new Set();
      for (const test of suite.allTests()) {
        const identity = extractCaseIdentity(test, this._rootDir);
        if (seenInRun.has(identity.id)) {
          throw new Error(
            `Duplicate canonical test case ID ${identity.id} (${identity.project} / ${identity.file} / ${identity.title})`,
          );
        }
        seenInRun.add(identity.id);
        if (this._config.previousState && !this._cases.has(identity.id)) {
          throw new Error("Selected case is absent from the prior plan: " + identity.id);
        }
        if (!this._cases.has(identity.id)) {
          this._cases.set(identity.id, {
            ...identity,
            outcome: "unfinished",
            durationMs: null,
            retries: 0,
            source: "current",
          });
        }
      }
      this._persist("running", null);
    } catch (error) {
      this._handleError("onBegin", error);
    }
  }

  onTestBegin(test) {
    if (this._config.listMode || this._fatalError) return;
    try {
      const identity = extractCaseIdentity(test, this._rootDir);
      const existing = this._cases.get(identity.id);
      // Only mark unfinished when a previously passed case is explicitly re-executed
      // so an abrupt crash mid-rerun cannot masquerade as a fresh pass.
      if (!existing || existing.source === "previous") {
        this._cases.set(identity.id, {
          ...identity,
          outcome: "unfinished",
          durationMs: null,
          retries: 0,
          source: "current",
        });
        this._persist("running", null);
      }
    } catch (error) {
      this._handleError("onTestBegin", error);
    }
  }

  onTestEnd(test, result) {
    if (this._config.listMode || this._fatalError) return;
    try {
      const identity = extractCaseIdentity(test, this._rootDir);
      const classified = classifyPlaywrightOutcome(test, result);
      // A new skip is no evidence that the previously failing assertion now passes.
      if (classified.outcome === "skipped" && this._priorFailures.has(identity.id)) {
        classified.outcome = "unfinished";
      }
      this._cases.set(identity.id, {
        ...identity,
        ...classified,
        source: "current",
      });
      this._persist("running", null);
    } catch (error) {
      this._handleError("onTestEnd", error);
    }
  }

  onEnd(result) {
    if (this._config.listMode) return undefined;
    try {
      const runStatus = this._fatalError ? "failed" : result?.status || "failed";
      const finishedAt = new Date().toISOString();
      const state = this._persist(runStatus, finishedAt);
      if (this._config.summaryFile && state) {
        mkdirSync(path.dirname(this._config.summaryFile), { recursive: true });
        appendFileSync(
          this._config.summaryFile,
          renderStepSummary(state, { previousLoaded: Boolean(this._config.previousState) }),
          "utf8",
        );
      }
      if (this._fatalError) {
        return { status: "failed" };
      }
      const check = checkStateCompleteness(state);
      if (!check.ok && runStatus === "passed") {
        console.error(
          `[ci-esta/test-recovery] Refusing green outcome: ${check.reasons.join("; ")}`,
        );
        return { status: "failed" };
      }
      return undefined;
    } catch (error) {
      this._handleError("onEnd", error);
      return { status: "failed" };
    }
  }
}
