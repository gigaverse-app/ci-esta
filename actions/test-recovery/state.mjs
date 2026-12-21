import { createHash, randomBytes } from "node:crypto";
import { mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";

export const SCHEMA_VERSION = 1;
export const TEST_LIST_DELIMITER = "\u203A";

export const PASSING_OUTCOMES = Object.freeze(new Set(["passed", "flaky", "skipped"]));
export const FAILED_OUTCOMES = Object.freeze(new Set(["failed", "timedOut"]));
export const UNFINISHED_OUTCOMES = Object.freeze(new Set(["unfinished"]));
export const ALL_OUTCOMES = Object.freeze(
  new Set([...PASSING_OUTCOMES, ...FAILED_OUTCOMES, ...UNFINISHED_OUTCOMES]),
);
export const RUN_STATUSES = Object.freeze(new Set(["running", "passed", "failed", "timedout", "interrupted"]));
export const SUITE_STATUSES = Object.freeze(new Set(["passed", "failed", "incomplete"]));
export const CASE_SOURCES = Object.freeze(new Set(["current", "previous"]));

const SHA_PATTERN = /^[0-9a-f]{40}(?:[0-9a-f]{24})?$/;
const CASE_ID_PATTERN = /^tc_[0-9a-f]{16}$/;
const LOCATION_SUFFIX_PATTERN = /:(\d+)(?::(\d+))?$/;
const ANSI_ESCAPE_PATTERN = /\u001b\[[0-9;?]*[ -/]*[@-~]/g;
const CONTROL_CHAR_PATTERN = /[\u0000-\u001F\u007F-\u009F]/;
const CONTROL_CHARS_GLOBAL = /[\u0000-\u001F\u007F-\u009F]/g;
const PLAYWRIGHT_WHITESPACE_TRIM_ERROR = "leading or trailing whitespace";

export function toPosixPath(filePath) {
  return String(filePath).replace(/\\/g, "/");
}

export function validateRevision(value, label = "revision") {
  if (typeof value !== "string" || !SHA_PATTERN.test(value)) {
    throw new Error(`Invalid ${label}: expected a 40- or 64-character lowercase hexadecimal Git SHA`);
  }
  return value;
}

export function validateTarget(value, label = "target") {
  if (typeof value !== "string") {
    throw new Error(`Invalid ${label}: expected a non-empty deployment target string`);
  }
  const trimmed = value.trim();
  if (!trimmed || trimmed !== value || CONTROL_CHAR_PATTERN.test(trimmed)) {
    throw new Error(
      `Invalid ${label}: expected a non-empty single-line string without control characters or surrounding whitespace`,
    );
  }
  return trimmed;
}

/**
 * Invariant I1 (stable case ID): derived solely from canonical (project, POSIX file, titlePath),
 * never from line numbers or runner-internal IDs, so IDs stay identical across OSes and recovery runs.
 */
export function computeCaseId({ project, file, titlePath }) {
  if (typeof project !== "string" || typeof file !== "string" || !Array.isArray(titlePath) || titlePath.length === 0) {
    throw new Error("Cannot compute case ID: project, file, and non-empty titlePath are required");
  }
  const canonical = JSON.stringify([project, toPosixPath(file), titlePath]);
  const digest = createHash("sha256").update(canonical).digest("hex").slice(0, 16);
  return `tc_${digest}`;
}

export function countCases(cases) {
  const counts = {
    total: cases.length,
    passed: 0,
    flaky: 0,
    skipped: 0,
    failed: 0,
    timedOut: 0,
    unfinished: 0,
  };
  for (const item of cases) {
    counts[item.outcome] += 1;
  }
  return counts;
}

/**
 * Invariant I2 (no false green): merged outcome is complete/passed ONLY when at least one case exists,
 * the current runner finished with status "passed", and zero failed, timedOut, or unfinished cases remain.
 */
export function deriveSuiteOutcome(cases, runStatus) {
  const counts = countCases(cases);
  const hasFailures = counts.failed > 0 || counts.timedOut > 0;
  const hasUnfinished = counts.unfinished > 0;
  if (runStatus === "passed" && counts.total > 0 && !hasFailures && !hasUnfinished) {
    return { status: "passed", complete: true, counts };
  }
  if (hasFailures || runStatus === "failed") {
    return { status: "failed", complete: false, counts };
  }
  return { status: "incomplete", complete: false, counts };
}

export function sortCases(cases) {
  return [...cases].sort((a, b) => {
    return (
      a.file.localeCompare(b.file) ||
      a.project.localeCompare(b.project) ||
      a.title.localeCompare(b.title) ||
      a.id.localeCompare(b.id)
    );
  });
}

export function buildStateObject({
  revision,
  target,
  startedAt,
  updatedAt,
  finishedAt,
  runStatus,
  cases,
}) {
  const validRevision = validateRevision(revision);
  const validTarget = validateTarget(target);
  if (!RUN_STATUSES.has(runStatus)) {
    throw new Error(`Invalid runStatus: ${String(runStatus)}`);
  }
  const ordered = sortCases(cases);
  const { status, complete, counts } = deriveSuiteOutcome(ordered, runStatus);
  return {
    schemaVersion: SCHEMA_VERSION,
    revision: validRevision,
    target: validTarget,
    status,
    complete,
    startedAt,
    updatedAt,
    finishedAt,
    runStatus,
    counts,
    cases: ordered,
  };
}

function validateCaseEntry(entry, index) {
  if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
    throw new Error(`Corrupt state: cases[${index}] must be an object`);
  }
  const { id, project, file, titlePath, title, outcome, durationMs, retries, source } = entry;
  if (typeof id !== "string" || !CASE_ID_PATTERN.test(id)) {
    throw new Error(`Corrupt state: cases[${index}].id is missing or invalid`);
  }
  if (typeof project !== "string") {
    throw new Error(`Corrupt state: cases[${index}].project must be a string`);
  }
  if (typeof file !== "string" || !file) {
    throw new Error(`Corrupt state: cases[${index}].file must be a non-empty string`);
  }
  if (!Array.isArray(titlePath) || titlePath.length === 0 || !titlePath.every((part) => typeof part === "string")) {
    throw new Error(`Corrupt state: cases[${index}].titlePath must be a non-empty string array`);
  }
  if (typeof title !== "string" || title !== titlePath.join(` ${TEST_LIST_DELIMITER} `)) {
    throw new Error(`Corrupt state: cases[${index}].title does not match titlePath`);
  }
  if (!ALL_OUTCOMES.has(outcome)) {
    throw new Error(`Corrupt state: cases[${index}].outcome is invalid (${String(outcome)})`);
  }
  if (durationMs !== null && (!Number.isInteger(durationMs) || durationMs < 0)) {
    throw new Error(`Corrupt state: cases[${index}].durationMs must be null or a non-negative integer`);
  }
  if (!Number.isInteger(retries) || retries < 0) {
    throw new Error(`Corrupt state: cases[${index}].retries must be a non-negative integer`);
  }
  if (!CASE_SOURCES.has(source)) {
    throw new Error(`Corrupt state: cases[${index}].source is invalid (${String(source)})`);
  }
  const normalizedFile = toPosixPath(file);
  if (normalizedFile !== file) {
    throw new Error(`Corrupt state: cases[${index}].file must use POSIX '/' separators`);
  }
  const expectedId = computeCaseId({ project, file, titlePath });
  if (id !== expectedId) {
    throw new Error(`Corrupt state: cases[${index}].id (${id}) does not match canonical identity (${expectedId})`);
  }
  return {
    id,
    project,
    file,
    titlePath: [...titlePath],
    title,
    outcome,
    durationMs,
    retries,
    source,
  };
}

function assertValidTimestamp(value, fieldName, { nullable = false } = {}) {
  if (nullable && value === null) return null;
  if (typeof value !== "string" || !value || Number.isNaN(Date.parse(value))) {
    throw new Error(`Corrupt state: ${fieldName} must be a valid ISO timestamp${nullable ? " or null" : ""}`);
  }
  return value;
}

/**
 * Invariant I3 (fail-closed evidence parsing): rejects missing fields, unknown schema versions,
 * tampered counts/completeness flags, mismatched case IDs, and duplicate case IDs.
 */
export function parseStateObject(raw, sourceLabel = "state") {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new Error(`Corrupt ${sourceLabel}: expected a JSON object`);
  }
  if (raw.schemaVersion !== SCHEMA_VERSION) {
    throw new Error(
      `Unsupported ${sourceLabel} schemaVersion: expected ${SCHEMA_VERSION}, got ${String(raw.schemaVersion)}`,
    );
  }
  const revision = validateRevision(raw.revision, `${sourceLabel} revision`);
  const target = validateTarget(raw.target, `${sourceLabel} target`);
  if (!RUN_STATUSES.has(raw.runStatus)) {
    throw new Error(`Corrupt ${sourceLabel}: invalid runStatus (${String(raw.runStatus)})`);
  }
  if (!SUITE_STATUSES.has(raw.status)) {
    throw new Error(`Corrupt ${sourceLabel}: invalid status (${String(raw.status)})`);
  }
  if (typeof raw.complete !== "boolean") {
    throw new Error(`Corrupt ${sourceLabel}: complete must be a boolean`);
  }
  const startedAt = assertValidTimestamp(raw.startedAt, `${sourceLabel}.startedAt`);
  const updatedAt = assertValidTimestamp(raw.updatedAt, `${sourceLabel}.updatedAt`);
  const finishedAt = assertValidTimestamp(raw.finishedAt, `${sourceLabel}.finishedAt`, {
    nullable: raw.runStatus === "running",
  });
  if (raw.runStatus === "running" && finishedAt !== null) {
    throw new Error(`Corrupt ${sourceLabel}: finishedAt must be null while runStatus is running`);
  }
  if (!Array.isArray(raw.cases)) {
    throw new Error(`Corrupt ${sourceLabel}: cases must be an array`);
  }

  const seenIds = new Set();
  const cases = raw.cases.map((entry, index) => {
    const validated = validateCaseEntry(entry, index);
    if (seenIds.has(validated.id)) {
      throw new Error(`Corrupt ${sourceLabel}: duplicate case ID ${validated.id}`);
    }
    seenIds.add(validated.id);
    return validated;
  });

  const derived = deriveSuiteOutcome(cases, raw.runStatus);
  if (!raw.counts || typeof raw.counts !== "object" || Array.isArray(raw.counts)) {
    throw new Error(`Corrupt ${sourceLabel}: counts must be an object`);
  }
  for (const [key, expectedValue] of Object.entries(derived.counts)) {
    if (raw.counts[key] !== expectedValue) {
      throw new Error(
        `Corrupt ${sourceLabel}: counts.${key} (${String(raw.counts[key])}) disagrees with cases (${expectedValue})`,
      );
    }
  }
  if (raw.status !== derived.status || raw.complete !== derived.complete) {
    throw new Error(
      `Corrupt ${sourceLabel}: status/complete (${raw.status}/${raw.complete}) disagrees with cases and runStatus (${derived.status}/${derived.complete})`,
    );
  }

  return {
    schemaVersion: SCHEMA_VERSION,
    revision,
    target,
    status: raw.status,
    complete: raw.complete,
    startedAt,
    updatedAt,
    finishedAt,
    runStatus: raw.runStatus,
    counts: derived.counts,
    cases,
  };
}

export function readStateFile(filePath, label = "state file") {
  if (typeof filePath !== "string" || !filePath.trim()) {
    throw new Error(`Missing ${label} path`);
  }
  let text;
  try {
    text = readFileSync(filePath, "utf8");
  } catch (error) {
    throw new Error(`Cannot read ${label} (${filePath}): ${error.message}`);
  }
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch (error) {
    throw new Error(`Corrupt JSON in ${label} (${filePath}): ${error.message}`);
  }
  return parseStateObject(parsed, label);
}

/**
 * Invariant I4 (context binding): recovery and verification refuse evidence from a different
 * revision SHA or deployment target rather than mixing passes across builds or environments.
 */
export function assertContextMatches(state, { revision, target } = {}, label = "previous state") {
  if (revision !== undefined && revision !== "") {
    const expectedRevision = validateRevision(revision, "expected revision");
    if (state.revision !== expectedRevision) {
      throw new Error(
        `Context mismatch in ${label}: revision ${state.revision} does not match expected ${expectedRevision}`,
      );
    }
  }
  if (target !== undefined && target !== "") {
    const expectedTarget = validateTarget(target, "expected target");
    if (state.target !== expectedTarget) {
      throw new Error(
        `Context mismatch in ${label}: target "${state.target}" does not match expected "${expectedTarget}"`,
      );
    }
  }
}

export function checkStateCompleteness(state) {
  const reasons = [];
  if (state.runStatus === "running" || state.finishedAt === null) {
    reasons.push("test run did not finish (runStatus=running)");
  } else if (state.runStatus !== "passed") {
    reasons.push(`test runner exited with status "${state.runStatus}"`);
  }
  if (state.cases.length === 0) {
    reasons.push("no test cases were recorded");
  }
  const remainingFailed = state.cases.filter((item) => FAILED_OUTCOMES.has(item.outcome));
  const remainingUnfinished = state.cases.filter((item) => UNFINISHED_OUTCOMES.has(item.outcome));
  if (remainingFailed.length > 0) {
    reasons.push(
      `${remainingFailed.length} failed/timedOut case(s) remain (${remainingFailed.map((c) => c.id).join(", ")})`,
    );
  }
  if (remainingUnfinished.length > 0) {
    reasons.push(
      `${remainingUnfinished.length} unfinished case(s) remain (${remainingUnfinished.map((c) => c.id).join(", ")})`,
    );
  }
  return {
    ok: reasons.length === 0 && state.complete === true && state.status === "passed",
    reasons,
    remainingFailed,
    remainingUnfinished,
  };
}

function assertRepresentableToken(value, fieldName, caseId, { allowEdgeWhitespace = false } = {}) {
  if (value.includes("\n") || value.includes("\r")) {
    throw new Error(`Cannot emit Playwright --test-list entry for ${caseId}: ${fieldName} contains a newline`);
  }
  if (value.includes(TEST_LIST_DELIMITER)) {
    throw new Error(
      `Cannot emit Playwright --test-list entry for ${caseId}: ${fieldName} contains delimiter '${TEST_LIST_DELIMITER}'`,
    );
  }
  if (!allowEdgeWhitespace && value !== value.trim()) {
    throw new Error(
      `Cannot emit Playwright --test-list entry for ${caseId}: ${fieldName} has ${PLAYWRIGHT_WHITESPACE_TRIM_ERROR}`,
    );
  }
}

/**
 * Invariant I5 (lossless Playwright --test-list formatting): always emits an explicit `[project]`
 * prefix and uses `›` (\u203A) as delimiter so `>` in titles and `[` in filenames remain intact,
 * and refuses any token that Playwright's loadTestList() cannot parse back identically.
 */
export function formatPlaywrightTestListEntry(testCase) {
  const { id, project, file, titlePath } = testCase;
  assertRepresentableToken(project, "project", id, { allowEdgeWhitespace: true });
  assertRepresentableToken(file, "file", id);
  if (LOCATION_SUFFIX_PATTERN.test(file)) {
    throw new Error(
      `Cannot emit Playwright --test-list entry for ${id}: file "${file}" ends with :line[:col] which Playwright strips`,
    );
  }
  for (let i = 0; i < titlePath.length; i += 1) {
    assertRepresentableToken(titlePath[i], `titlePath[${i}]`, id);
  }
  const tokens = [`[${project}]`, file, ...titlePath];
  return tokens.join(` ${TEST_LIST_DELIMITER} `);
}

/**
 * Invariant I6 (atomic persistence): writes to a sibling temporary file and atomically renames
 * over the target path so a mid-run crash or SIGKILL never leaves a truncated state or list file.
 */
export function atomicWriteFileSync(filePath, content) {
  const dir = path.dirname(filePath);
  mkdirSync(dir, { recursive: true });
  const tempPath = path.join(dir, `.${path.basename(filePath)}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`);
  try {
    writeFileSync(tempPath, content, "utf8");
    let lastError;
    for (let attempt = 0; attempt < 4; attempt += 1) {
      try {
        renameSync(tempPath, filePath);
        return;
      } catch (error) {
        lastError = error;
        if (process.platform !== "win32" || (error.code !== "EPERM" && error.code !== "EBUSY")) {
          throw error;
        }
      }
    }
    throw lastError;
  } finally {
    rmSync(tempPath, { force: true });
  }
}

export function escapeMarkdownCell(value) {
  return String(value)
    .replace(ANSI_ESCAPE_PATTERN, "")
    .replace(/\r\n|\r|\n|\t/g, " ")
    .replace(CONTROL_CHARS_GLOBAL, "")
    .replace(/\\/g, "\\\\")
    .replace(/\|/g, "&#124;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/`/g, "\\`")
    .replace(/\[/g, "\\[")
    .replace(/\]/g, "\\]")
    .replace(/\*/g, "\\*")
    .replace(/_/g, "\\_")
    .replace(/~/g, "\\~");
}

export function renderStepSummary(state, { previousLoaded = false } = {}) {
  const check = checkStateCompleteness(state);
  const preservedPasses = state.cases.filter(
    (item) => item.source === "previous" && ["passed", "flaky"].includes(item.outcome),
  ).length;
  const headingStatus = state.complete ? "Passed" : state.status === "failed" ? "Failed" : "Incomplete";
  const lines = [
    `### Test Recovery Summary · ${headingStatus}`,
    "",
    `- **Status:** \`${state.status}\` (complete: \`${state.complete}\`, runner: \`${state.runStatus}\`)`,
    `- **Revision:** \`${state.revision}\``,
    `- **Target:** ${escapeMarkdownCell(state.target)}`,
    `- **Counts:** ${state.counts.total} total | ${state.counts.passed} passed | ${state.counts.flaky} flaky | ${state.counts.skipped} skipped | ${state.counts.failed} failed | ${state.counts.timedOut} timedOut | ${state.counts.unfinished} unfinished`,
  ];
  if (previousLoaded) {
    lines.push(`- **Preserved prior passes:** ${preservedPasses}`);
  }
  if (!check.ok) {
    lines.push("", `> **Incomplete merged outcome:** ${escapeMarkdownCell(check.reasons.join("; "))}`);
  }
  lines.push(
    "",
    "| ID | Outcome | Source | Project | File | Title | Duration (ms) | Retries |",
    "| --- | --- | --- | --- | --- | --- | ---: | ---: |",
  );
  for (const item of state.cases) {
    const projectLabel = item.project ? escapeMarkdownCell(item.project) : "(default)";
    const durationLabel = item.durationMs === null ? "—" : String(item.durationMs);
    lines.push(
      `| \`${item.id}\` | \`${item.outcome}\` | ${item.source} | ${projectLabel} | ${escapeMarkdownCell(item.file)} | ${escapeMarkdownCell(item.title)} | ${durationLabel} | ${item.retries} |`,
    );
  }
  const nonPassing = state.cases.filter((item) => !PASSING_OUTCOMES.has(item.outcome));
  if (nonPassing.length > 0) {
    lines.push("", `Non-passing IDs: \`${nonPassing.map((item) => item.id).join(",")}\``);
  }
  lines.push("");
  return `${lines.join("\n")}\n`;
}
