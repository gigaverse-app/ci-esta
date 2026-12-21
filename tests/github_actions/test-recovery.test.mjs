import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import TestRecoveryReporter, { classifyPlaywrightOutcome } from "../../actions/test-recovery/reporter.mjs";
import {
  SCHEMA_VERSION,
  buildStateObject,
  computeCaseId,
  escapeMarkdownCell,
  formatPlaywrightTestListEntry,
  parseStateObject,
  readStateFile,
  renderStepSummary,
} from "../../actions/test-recovery/state.mjs";

const ACTION_DIR = fileURLToPath(new URL("../../actions/test-recovery", import.meta.url));
const REPORTER_PATH = path.resolve(ACTION_DIR, "reporter.mjs");
const CLI_PATH = path.resolve(ACTION_DIR, "recover.py");

const REVISION_A = "a".repeat(40);
const REVISION_B = "b".repeat(40);
const TARGET_DEV = "https://dev.tapin.io";
const TARGET_STAGING = "https://stg.tapin.io";
const SECRET_CANARY = "SECRET_TOKEN_CANARY_9f8e7d6c5b4a";
const FIXED_TIME = "2026-12-21T19:00:00.000Z";

function makeTempDir(t, prefix = "test-recovery-") {
  const dir = mkdtempSync(path.join(tmpdir(), prefix));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function makeCase({
  project = "main",
  file = "smoke/app.spec.ts",
  titlePath = ["renders home"],
  outcome = "passed",
  durationMs = outcome === "unfinished" ? null : 120,
  retries = outcome === "flaky" ? 1 : 0,
  source = "current",
} = {}) {
  const id = computeCaseId({ project, file, titlePath });
  return {
    id,
    project,
    file,
    titlePath,
    title: titlePath.join(" \u203A "),
    outcome,
    durationMs,
    retries,
    source,
  };
}

function makeState({
  revision = REVISION_A,
  target = TARGET_DEV,
  runStatus = "passed",
  finishedAt = runStatus === "running" ? null : FIXED_TIME,
  cases = [makeCase()],
} = {}) {
  return buildStateObject({
    revision,
    target,
    startedAt: FIXED_TIME,
    updatedAt: FIXED_TIME,
    finishedAt,
    runStatus,
    cases,
  });
}

function runCliSubprocess(args, env = {}) {
  return spawnSync(process.platform === "win32" ? "python" : "python3", [CLI_PATH, ...args], {
    encoding: "utf8",
    env: {
      PATH: process.env.PATH,
      SystemRoot: process.env.SystemRoot,
      ...env,
    },
    timeout: 10000,
  });
}

function resolvePlaywrightInstallation() {
  const explicitCli = process.env.CI_ESTA_PLAYWRIGHT_CLI;
  if (explicitCli) {
    if (!existsSync(explicitCli)) {
      throw new Error(`CI_ESTA_PLAYWRIGHT_CLI points to missing file: ${explicitCli}`);
    }
    const pkgDir = path.dirname(explicitCli);
    const pkg = JSON.parse(readFileSync(path.join(pkgDir, "package.json"), "utf8"));
    return {
      cliPath: path.resolve(explicitCli),
      indexMjs: path.resolve(pkgDir, "index.mjs"),
      version: pkg.version,
    };
  }
  try {
    const require = createRequire(import.meta.url);
    const pkgJson = require.resolve("@playwright/test/package.json");
    const pkgDir = path.dirname(pkgJson);
    const pkg = JSON.parse(readFileSync(pkgJson, "utf8"));
    return {
      cliPath: path.resolve(pkgDir, "cli.js"),
      indexMjs: path.resolve(pkgDir, "index.mjs"),
      version: pkg.version,
    };
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------------------
// Core state invariants, validation, escaping, and CLI contract tests
// ---------------------------------------------------------------------------

test("I1: stable case IDs normalize Windows/POSIX paths and stay independent of formatting", () => {
  const winId = computeCaseId({ project: "main", file: "smoke\\nested\\login.spec.ts", titlePath: ["Auth", "logs in"] });
  const posixId = computeCaseId({ project: "main", file: "smoke/nested/login.spec.ts", titlePath: ["Auth", "logs in"] });
  const otherProjectId = computeCaseId({ project: "dev-live", file: "smoke/nested/login.spec.ts", titlePath: ["Auth", "logs in"] });
  assert.match(winId, /^tc_[0-9a-f]{16}$/);
  assert.equal(winId, posixId);
  assert.notEqual(winId, otherProjectId);
});

test("I3: parseStateObject fails closed on corrupt, tampered, or schema-mismatched evidence", () => {
  const valid = makeState({
    runStatus: "failed",
    cases: [
      makeCase({ titlePath: ["passes"], outcome: "passed" }),
      makeCase({ titlePath: ["fails"], outcome: "failed" }),
    ],
  });

  // Tampering complete=true when a failure remains must be rejected.
  assert.throws(
    () => parseStateObject({ ...valid, status: "passed", complete: true }),
    /status\/complete.*disagrees/,
  );

  // Tampering counts must be rejected.
  assert.throws(
    () => parseStateObject({ ...valid, counts: { ...valid.counts, failed: 0 } }),
    /counts\.failed.*disagrees/,
  );

  // Tampering a case ID so it disagrees with canonical (project, file, titlePath) must be rejected.
  assert.throws(
    () => parseStateObject({
      ...valid,
      cases: [{ ...valid.cases[0], id: "tc_0000000000000000" }, valid.cases[1]],
    }),
    /does not match canonical identity/,
  );

  // Duplicate case IDs must be rejected.
  assert.throws(
    () => parseStateObject({ ...valid, cases: [valid.cases[0], valid.cases[0]] }),
    /duplicate case ID/,
  );

  // Unsupported schemaVersion must be rejected.
  assert.throws(
    () => parseStateObject({ ...valid, schemaVersion: SCHEMA_VERSION + 1 }),
    /Unsupported.*schemaVersion/,
  );

  // Invalid revision SHA or target with control chars must be rejected.
  assert.throws(() => parseStateObject({ ...valid, revision: "main" }), /Invalid.*revision/);
  assert.throws(() => parseStateObject({ ...valid, target: "dev\nnewline" }), /Invalid.*target/);
});

test("I5: Playwright --test-list formatting preserves special chars and refuses unrepresentable tokens", () => {
  const tricky = makeCase({
    project: "main",
    file: "sub/[id].spec.ts",
    titlePath: ["Checkout [v2]", "price > $100", "applies (10% + $5) | promo *bold* #hash"],
  });
  assert.equal(
    formatPlaywrightTestListEntry(tricky),
    "[main] \u203A sub/[id].spec.ts \u203A Checkout [v2] \u203A price > $100 \u203A applies (10% + $5) | promo *bold* #hash",
  );

  const defaultProject = makeCase({ project: "", file: "[slug].spec.ts", titlePath: ["loads"] });
  assert.equal(formatPlaywrightTestListEntry(defaultProject), "[] \u203A [slug].spec.ts \u203A loads");

  // Unrepresentable tokens fail closed instead of silently writing a broken list.
  const delimiterInTitle = makeCase({ titlePath: [`contains ${"\u203A"} delimiter`] });
  assert.throws(() => formatPlaywrightTestListEntry(delimiterInTitle), /contains delimiter/);

  const newlineInTitle = makeCase({ titlePath: ["line1\nline2"] });
  assert.throws(() => formatPlaywrightTestListEntry(newlineInTitle), /contains a newline/);

  const paddedTitle = makeCase({ titlePath: [" padded "] });
  assert.throws(() => formatPlaywrightTestListEntry(paddedTitle), /leading or trailing whitespace/);

  const lineSuffixFile = makeCase({ file: "weird.spec.ts:42" });
  assert.throws(() => formatPlaywrightTestListEntry(lineSuffixFile), /ends with :line/);
});

test("Markdown summary escapes table delimiters, HTML, ANSI codes, and omits raw secrets", () => {
  const c1 = makeCase({
    project: "dev|main",
    file: "smoke/[id].spec.ts",
    titlePath: ["\u001b[31mprice > $100\u001b[0m", "handles <script>alert(1)</script> | `code` [x](y)"],
    outcome: "failed",
    durationMs: 250,
    retries: 1,
  });
  const state = makeState({ target: "https://dev.tapin.io|<bad>", runStatus: "failed", cases: [c1] });
  const md = renderStepSummary(state, { previousLoaded: true });

  assert.ok(md.includes(c1.id));
  assert.ok(!md.includes("<script>"));
  assert.ok(!md.includes("\u001b[31m"));
  assert.ok(md.includes("&lt;script&gt;"));
  assert.ok(md.includes("&#124;"));
  assert.ok(md.includes("Incomplete merged outcome"));
  assert.equal(escapeMarkdownCell("a\nb\tc"), "a b c");
});

test("classifyPlaywrightOutcome distinguishes genuine skips from interrupted and did-not-run cases", () => {
  const makePwTest = (outcome, expectedStatus, results) => ({
    outcome: () => outcome,
    expectedStatus,
    results,
  });

  assert.deepEqual(
    classifyPlaywrightOutcome(makePwTest("expected", "passed", [{ status: "passed", duration: 42.4, retry: 0 }])),
    { outcome: "passed", durationMs: 42, retries: 0 },
  );
  assert.deepEqual(
    classifyPlaywrightOutcome(
      makePwTest("flaky", "passed", [
        { status: "failed", duration: 30, retry: 0 },
        { status: "passed", duration: 25, retry: 1 },
      ]),
    ),
    { outcome: "flaky", durationMs: 55, retries: 1 },
  );
  assert.deepEqual(
    classifyPlaywrightOutcome(makePwTest("unexpected", "passed", [{ status: "timedOut", duration: 500, retry: 0 }])),
    { outcome: "timedOut", durationMs: 500, retries: 0 },
  );
  assert.deepEqual(
    classifyPlaywrightOutcome(makePwTest("skipped", "skipped", [{ status: "skipped", duration: 0, retry: 0 }])),
    { outcome: "skipped", durationMs: 0, retries: 0 },
  );
  // Playwright folds interrupted and serial did-not-run tests into outcome() === "skipped"; we must keep them unfinished.
  assert.deepEqual(
    classifyPlaywrightOutcome(makePwTest("skipped", "passed", [{ status: "interrupted", duration: 15, retry: 0 }])),
    { outcome: "unfinished", durationMs: 15, retries: 0 },
  );
  assert.deepEqual(
    classifyPlaywrightOutcome(makePwTest("skipped", "passed", [{ status: "skipped", duration: 0, retry: 0 }])),
    { outcome: "unfinished", durationMs: null, retries: 0 },
  );
  assert.deepEqual(
    classifyPlaywrightOutcome(makePwTest("skipped", "passed", [])),
    { outcome: "unfinished", durationMs: null, retries: 0 },
  );
});

test("CLI selection modes (failed, unfinished, resume, selected) and fail-closed controls", (t) => {
  const dir = makeTempDir(t);
  const cPass = makeCase({ titlePath: ["c-pass"], outcome: "passed" });
  const cFlaky = makeCase({ titlePath: ["c-flaky"], outcome: "flaky", retries: 1 });
  const cSkip = makeCase({ titlePath: ["c-skip"], outcome: "skipped", durationMs: 0 });
  const cFail = makeCase({ titlePath: ["c-fail"], outcome: "failed" });
  const cTimeout = makeCase({ titlePath: ["c-timeout"], outcome: "timedOut" });
  const cUnfinished = makeCase({ titlePath: ["c-unfinished"], outcome: "unfinished" });

  const state = makeState({
    runStatus: "running",
    finishedAt: null,
    cases: [cPass, cFlaky, cSkip, cFail, cTimeout, cUnfinished],
  });
  const prevPath = path.join(dir, "prev.json");
  writeFileSync(prevPath, JSON.stringify(state, null, 2));

  // CLI subprocess: valid resume writes list and exits 0 even for an interrupted (running) prior state.
  const listPath = path.join(dir, "resume.txt");
  const okRes = runCliSubprocess([
    "--previous", prevPath,
    "--output", listPath,
    "--mode", "resume",
    "--revision", REVISION_A,
    "--target", TARGET_DEV,
  ]);
  assert.equal(okRes.status, 0, okRes.stderr);
  const listLines = readFileSync(listPath, "utf8").trim().split("\n").filter((l) => !l.startsWith("#"));
  assert.equal(listLines.length, 3);

  // Wrong target refused before touching output.
  const blockedOut = path.join(dir, "blocked.txt");
  const wrongTarget = runCliSubprocess([
    "--previous", prevPath,
    "--output", blockedOut,
    "--mode", "resume",
    "--revision", REVISION_A,
    "--target", TARGET_STAGING,
  ]);
  assert.equal(wrongTarget.status, 1);
  assert.match(wrongTarget.stderr, /Context mismatch.*target/);
  assert.equal(existsSync(blockedOut), false);

  // Wrong revision via environment refused.
  const wrongRev = runCliSubprocess(
    ["--previous", prevPath, "--output", blockedOut, "--mode", "failed"],
    { CI_ESTA_TEST_REVISION: REVISION_B, CI_ESTA_TEST_TARGET: TARGET_DEV },
  );
  assert.equal(wrongRev.status, 1);
  assert.match(wrongRev.stderr, /Context mismatch.*revision/);

  // Missing or corrupt previous file refused.
  const missingRes = runCliSubprocess(["--previous", path.join(dir, "missing.json"), "--output", blockedOut, "--mode", "failed"]);
  assert.equal(missingRes.status, 1);
  assert.match(missingRes.stderr, /Cannot read/);

  const corruptPath = path.join(dir, "corrupt.json");
  writeFileSync(corruptPath, "{not-json");
  const corruptRes = runCliSubprocess(["--previous", corruptPath, "--output", blockedOut, "--mode", "failed"]);
  assert.equal(corruptRes.status, 1);
  assert.match(corruptRes.stderr, /Corrupt JSON/);

  // Unknown ID or --ids with non-selected mode refused.
  const unknownId = runCliSubprocess([
    "--previous", prevPath, "--output", blockedOut, "--mode", "selected", "--ids", "tc_deadbeefdeadbeef",
  ]);
  assert.equal(unknownId.status, 1);
  assert.match(unknownId.stderr, /Unknown testcase ID/);

  const badIdsFlag = runCliSubprocess([
    "--previous", prevPath, "--output", blockedOut, "--mode", "failed", "--ids", cFail.id,
  ]);
  assert.equal(badIdsFlag.status, 1);
  assert.match(badIdsFlag.stderr, /only allowed with --mode selected/);

  // --check fails on incomplete/running state and passes only on complete green state.
  const checkIncomplete = runCliSubprocess(["--check", prevPath]);
  assert.equal(checkIncomplete.status, 1);
  assert.match(checkIncomplete.stderr, /Incomplete merged test state/);

  const greenPath = path.join(dir, "green.json");
  writeFileSync(greenPath, JSON.stringify(makeState({ cases: [cPass, cFlaky, cSkip] }), null, 2));
  const checkGreen = runCliSubprocess(["--check", greenPath, "--revision", REVISION_A, "--target", TARGET_DEV]);
  assert.equal(checkGreen.status, 0, checkGreen.stderr);
  assert.match(checkGreen.stdout, /complete=true status=passed/);

  const checkWrongTarget = runCliSubprocess(["--check", greenPath, "--target", TARGET_STAGING]);
  assert.equal(checkWrongTarget.status, 1);
  assert.match(checkWrongTarget.stderr, /Context mismatch/);

  // Empty 0-case state is refused by both --check and --previous.
  const emptyPath = path.join(dir, "empty.json");
  writeFileSync(emptyPath, JSON.stringify(makeState({ cases: [] }), null, 2));
  assert.equal(runCliSubprocess(["--check", emptyPath]).status, 1);
  assert.equal(runCliSubprocess(["--previous", emptyPath, "--output", blockedOut, "--mode", "resume"]).status, 1);
});

test("Reporter constructor fails closed on missing/relative state path, bad context, or duplicate cases", (t) => {
  const dir = makeTempDir(t);
  assert.throws(
    () => new TestRecoveryReporter({ stateFile: "relative/state.json", revision: REVISION_A, target: TARGET_DEV }),
    /CI_ESTA_TEST_STATE is required and must be an absolute/,
  );
  assert.throws(
    () => new TestRecoveryReporter({ stateFile: path.join(dir, "s.json"), revision: "bad", target: TARGET_DEV }),
    /Invalid CI_ESTA_TEST_REVISION/,
  );
  assert.throws(
    () => new TestRecoveryReporter({ stateFile: path.join(dir, "s.json"), revision: REVISION_A, target: "" }),
    /Invalid CI_ESTA_TEST_TARGET/,
  );

  // List mode is a quiet no-op so `playwright test --list` never mutates state files.
  const listReporter = new TestRecoveryReporter({ _mode: "list" });
  assert.equal(listReporter.printsToStdio(), false);
  assert.equal(listReporter.onEnd({ status: "passed" }), undefined);

  // Duplicate canonical ID in onBegin causes onEnd to fail rather than writing complete=true.
  const dupStateFile = path.join(dir, "dup.json");
  const dupReporter = new TestRecoveryReporter({
    stateFile: dupStateFile,
    revision: REVISION_A,
    target: TARGET_DEV,
  });
  const dupTest = {
    title: "same",
    location: { file: path.join(dir, "a.spec.ts") },
    titlePath: () => ["", "main", "a.spec.ts", "same"],
  };
  dupReporter.onBegin({ rootDir: dir }, { allTests: () => [dupTest, dupTest] });
  const endOverride = dupReporter.onEnd({ status: "passed" });
  assert.deepEqual(endOverride, { status: "failed" });
  assert.equal(readStateFile(dupStateFile).complete, false);
});

// ---------------------------------------------------------------------------
// Real Playwright 1.63 end-to-end integration tests
// ---------------------------------------------------------------------------

const PLAYWRIGHT = resolvePlaywrightInstallation();

function writePlaywrightFixtureProject(dir, indexMjs) {
  const pwImport = pathToFileURL(indexMjs).href;
  const testsDir = path.join(dir, "tests");
  mkdirSync(path.join(testsDir, "escaped"), { recursive: true });

  // Config appends the shared CI-esta reporter to existing reporters, mirroring web adoption.
  writeFileSync(
    path.join(dir, "playwright.config.mjs"),
    `export default {
  testDir: "./tests",
  workers: 1,
  fullyParallel: false,
  retries: 1,
  timeout: 15000,
  reporter: [
    ["line"],
    ...(process.env.CI_ESTA_TEST_RECOVERY_REPORTER ? [[process.env.CI_ESTA_TEST_RECOVERY_REPORTER]] : []),
  ],
  projects: [
    { name: "main" },
  ],
};
`,
  );

  // 16-task suite:
  // - 11 standard passing tasks (task 01..11)
  // - 1 flaky task (fails attempt 0, passes attempt 1)
  // - 1 escaped-title / bracket-filename task (passes, verifies Playwright --test-list & Markdown escaping)
  // - 1 timeout task (times out until FIX_TIMEOUT=1)
  // - 1 persistent fail task (fails until FIX_PERSISTENT=1, logs SECRET_CANARY to verify no log leakage)
  // - 1 post-failure task (stays unfinished when run stops early via --max-failures, passes on resume)
  writeFileSync(
    path.join(testsDir, "suite-16.spec.mjs"),
    `import { appendFileSync, readFileSync, writeFileSync } from "node:fs";
import { test, expect } from ${JSON.stringify(pwImport)};

function recordExecution(label) {
  if (process.env.EXECUTION_LOG) {
    appendFileSync(process.env.EXECUTION_LOG, label + "\\n");
  }
}

for (let i = 1; i <= 11; i += 1) {
  const label = "task-" + String(i).padStart(2, "0");
  test(label + " passes cleanly", async () => {
    recordExecution(label);
    if (i === 5 && process.env.MIDRUN_SNAPSHOT && process.env.CI_ESTA_TEST_STATE) {
      // Snapshot the live state file mid-run to prove atomic incremental persistence (I6).
      writeFileSync(process.env.MIDRUN_SNAPSHOT, readFileSync(process.env.CI_ESTA_TEST_STATE, "utf8"));
    }
    expect(i).toBeGreaterThan(0);
  });
}

test("task-12 flaky recovers on retry", async ({}, testInfo) => {
  recordExecution("task-12:retry-" + testInfo.retry);
  if (testInfo.retry === 0) {
    console.log("flaky attempt log " + ${JSON.stringify(SECRET_CANARY)});
    expect(false).toBe(true);
  }
  expect(true).toBe(true);
});

test("task-13 per-test timeout", async () => {
  test.setTimeout(250);
  recordExecution("task-13");
  if (process.env.FIX_TIMEOUT !== "1") {
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
  expect(true).toBe(true);
});

test("task-14 persistent failure", async () => {
  recordExecution("task-14");
  if (process.env.FIX_PERSISTENT !== "1") {
    console.error("secret failure stderr " + ${JSON.stringify(SECRET_CANARY)});
    throw new Error("boom with " + ${JSON.stringify(SECRET_CANARY)});
  }
  expect(true).toBe(true);
});

test("task-15 trailing task after max-failures", async () => {
  recordExecution("task-15");
  expect(true).toBe(true);
});
`,
  );

  // 16th task lives in a bracketed filename with nested describe + special chars (`>`, `|`, `<tag>`, `[v2]`, `(10%+5)`).
  writeFileSync(
    path.join(testsDir, "escaped", "[item].spec.mjs"),
    `import { appendFileSync } from "node:fs";
import { test, expect } from ${JSON.stringify(pwImport)};

test.describe("Checkout [v2]", () => {
  test.describe("price > $100", () => {
    test("task-16 applies (10% + $5) | <promo> \`code\` *bold*", async () => {
      if (process.env.EXECUTION_LOG) {
        appendFileSync(process.env.EXECUTION_LOG, "task-16\\n");
      }
      if (process.env.FAIL_ESCAPED === "1") {
        expect("red").toBe("green");
      }
      expect(true).toBe(true);
    });
  });
});
`,
  );
}

function runPlaywright(cwd, playwrightCli, extraArgs, env) {
  return spawnSync(process.execPath, [playwrightCli, "test", ...extraArgs], {
    cwd,
    encoding: "utf8",
    env: {
      PATH: process.env.PATH,
      SystemRoot: process.env.SystemRoot,
      TEMP: process.env.TEMP,
      TMP: process.env.TMP,
      HOME: process.env.HOME,
      USERPROFILE: process.env.USERPROFILE,
      CI: "1",
      CI_ESTA_TEST_RECOVERY_REPORTER: REPORTER_PATH,
      ...env,
    },
    timeout: 60000,
  });
}

test(
  "Real Playwright 1.63 E2E: 16 tasks (flaky, persistent fail, timeout, unfinished, escaping, wrong target, no false green, full recovery)",
  {
    skip: PLAYWRIGHT
      ? false
      : "@playwright/test not installed; set CI_ESTA_PLAYWRIGHT_CLI to run real Playwright 1.63 integration tests",
  },
  (t) => {
    assert.match(PLAYWRIGHT.version, /^1\.63\./, `expected Playwright 1.63.x, got ${PLAYWRIGHT.version}`);
    const dir = makeTempDir(t, "pw-recovery-e2e-");
    writePlaywrightFixtureProject(dir, PLAYWRIGHT.indexMjs);

    // 1. Initial run with --max-failures=2 so task-13 (timeout) + task-14 (persistent fail) fail
    //    and task-15 remains unfinished while task-01..11 pass, task-12 is flaky, and task-16 fails (escaping check).
    const state1Path = path.join(dir, "state-1.json");
    const summary1Path = path.join(dir, "summary-1.md");
    const execLog1 = path.join(dir, "exec-1.log");
    const midRunSnapshotPath = path.join(dir, "midrun-snapshot.json");

    // With --max-failures=3, escaped/[item].spec.mjs runs alphabetically BEFORE suite-16.spec.mjs!
    // So task-16 fails (failure #1), task-01..11 pass, task-12 flaky passes on retry,
    // task-13 times out (failure #2), task-14 persistently fails (failure #3 -> hits max-failures!),
    // and task-15 NEVER starts (unfinished!). Every single condition in ONE 16-task suite!
    const run1 = runPlaywright(dir, PLAYWRIGHT.cliPath, ["--max-failures=3"], {
      CI_ESTA_TEST_STATE: state1Path,
      CI_ESTA_TEST_REVISION: REVISION_A,
      CI_ESTA_TEST_TARGET: TARGET_DEV,
      GITHUB_STEP_SUMMARY: summary1Path,
      EXECUTION_LOG: execLog1,
      MIDRUN_SNAPSHOT: midRunSnapshotPath,
      FAIL_ESCAPED: "1",
    });
    assert.notEqual(run1.status, 0, "initial run with failures must exit non-zero");

    // Verify incremental mid-run state snapshot captured during task-05 is valid schema-v1 JSON (I6).
    const midRun = readStateFile(midRunSnapshotPath);
    assert.equal(midRun.runStatus, "running");
    assert.equal(midRun.finishedAt, null);
    assert.equal(midRun.complete, false);
    assert.equal(midRun.counts.total, 16);
    assert.ok(midRun.counts.passed >= 4, "tasks 01..04 must already be persisted mid-run");
    assert.ok(midRun.counts.unfinished >= 11, "not-yet-finished tasks must be persisted as unfinished");

    // Verify no temp files left beside state file (I6).
    const leftoverTmp = readdirSync(dir).filter((name) => name.endsWith(".tmp"));
    assert.deepEqual(leftoverTmp, []);

    const state1 = readStateFile(state1Path);
    assert.equal(state1.counts.total, 16);
    assert.equal(state1.counts.passed, 11);
    assert.equal(state1.counts.flaky, 1);
    assert.equal(state1.counts.timedOut, 1);
    assert.equal(state1.counts.failed, 2); // task-14 persistent + task-16 escaped
    assert.equal(state1.counts.unfinished, 1); // task-15 never started due to --max-failures=3
    assert.equal(state1.complete, false);
    assert.equal(state1.status, "failed");

    const byPrefix = (prefix) => state1.cases.find((c) => c.title.includes(prefix));
    const caseFlaky = byPrefix("task-12");
    const caseTimeout = byPrefix("task-13");
    const casePersistent = byPrefix("task-14");
    const caseUnfinished = byPrefix("task-15");
    const caseEscaped = byPrefix("task-16");

    assert.equal(caseFlaky.outcome, "flaky");
    assert.equal(caseFlaky.retries, 1);
    assert.ok(caseFlaky.durationMs >= 0);

    assert.equal(caseTimeout.outcome, "timedOut");
    assert.equal(caseTimeout.retries, 1);

    assert.equal(casePersistent.outcome, "failed");
    assert.equal(casePersistent.retries, 1);

    assert.equal(caseUnfinished.outcome, "unfinished");
    assert.equal(caseUnfinished.durationMs, null);

    assert.equal(caseEscaped.outcome, "failed");
    assert.equal(caseEscaped.file, "escaped/[item].spec.mjs");

    // Verify ZERO raw logs / secret canary leaked into state JSON or Markdown summary!
    const state1Raw = readFileSync(state1Path, "utf8");
    const summary1Raw = readFileSync(summary1Path, "utf8");
    assert.equal(state1Raw.includes(SECRET_CANARY), false, "secret canary must never appear in state JSON");
    assert.equal(summary1Raw.includes(SECRET_CANARY), false, "secret canary must never appear in step summary");
    for (const c of state1.cases) {
      assert.ok(summary1Raw.includes(c.id), `summary must include ID ${c.id}`);
    }
    assert.equal(summary1Raw.includes("<promo>"), false, "raw HTML tag must be escaped in summary");
    assert.ok(summary1Raw.includes("&lt;promo&gt;"));

    // --check must exit non-zero on state1.
    assert.equal(runCliSubprocess(["--check", state1Path]).status, 1);

    // 2. Controls: wrong target, wrong revision, and corrupt previous evidence all abort BEFORE running tests.
    const wrongTargetExec = path.join(dir, "exec-wrong-target.log");
    const wrongTargetState = path.join(dir, "state-wrong-target.json");
    const wrongTargetRun = runPlaywright(dir, PLAYWRIGHT.cliPath, [], {
      CI_ESTA_TEST_STATE: wrongTargetState,
      CI_ESTA_TEST_REVISION: REVISION_A,
      CI_ESTA_TEST_TARGET: TARGET_STAGING,
      CI_ESTA_TEST_PREVIOUS: state1Path,
      EXECUTION_LOG: wrongTargetExec,
    });
    assert.notEqual(wrongTargetRun.status, 0);
    assert.match(`${wrongTargetRun.stdout}\n${wrongTargetRun.stderr}`, /Context mismatch.*target/);
    assert.equal(existsSync(wrongTargetExec), false, "no tests may run when CI_ESTA_TEST_PREVIOUS target mismatches");
    assert.equal(existsSync(wrongTargetState), false, "no state file written when constructor refuses context");

    const wrongRevRun = runPlaywright(dir, PLAYWRIGHT.cliPath, [], {
      CI_ESTA_TEST_STATE: path.join(dir, "state-wrong-rev.json"),
      CI_ESTA_TEST_REVISION: REVISION_B,
      CI_ESTA_TEST_TARGET: TARGET_DEV,
      CI_ESTA_TEST_PREVIOUS: state1Path,
      EXECUTION_LOG: wrongTargetExec,
    });
    assert.notEqual(wrongRevRun.status, 0);
    assert.match(`${wrongRevRun.stdout}\n${wrongRevRun.stderr}`, /Context mismatch.*revision/);
    assert.equal(existsSync(wrongTargetExec), false);

    const corruptPrevPath = path.join(dir, "corrupt-prev.json");
    writeFileSync(corruptPrevPath, "{truncated");
    const corruptPrevRun = runPlaywright(dir, PLAYWRIGHT.cliPath, [], {
      CI_ESTA_TEST_STATE: path.join(dir, "state-corrupt-prev.json"),
      CI_ESTA_TEST_REVISION: REVISION_A,
      CI_ESTA_TEST_TARGET: TARGET_DEV,
      CI_ESTA_TEST_PREVIOUS: corruptPrevPath,
      EXECUTION_LOG: wrongTargetExec,
    });
    assert.notEqual(corruptPrevRun.status, 0);
    assert.match(`${corruptPrevRun.stdout}\n${corruptPrevRun.stderr}`, /Corrupt JSON/);
    assert.equal(existsSync(wrongTargetExec), false);

    // 3. Verify CLI mode lists: failed (3) vs unfinished (1) vs resume (4) vs selected (2).
    const failedList = path.join(dir, "failed.txt");
    const unfinishedList = path.join(dir, "unfinished.txt");
    const selectedList = path.join(dir, "selected.txt");

    assert.equal(
      runCliSubprocess([
        "--previous", state1Path, "--output", failedList, "--mode", "failed",
        "--revision", REVISION_A, "--target", TARGET_DEV,
      ]).status,
      0,
    );
    assert.equal(
      readFileSync(failedList, "utf8").trim().split("\n").filter((l) => !l.startsWith("#")).length,
      3,
    );

    assert.equal(
      runCliSubprocess([
        "--previous", state1Path, "--output", unfinishedList, "--mode", "unfinished",
        "--revision", REVISION_A, "--target", TARGET_DEV,
      ]).status,
      0,
    );
    assert.equal(
      readFileSync(unfinishedList, "utf8").trim().split("\n").filter((l) => !l.startsWith("#")).length,
      1,
    );

    // 4. Anti-false-green test: run ONLY --mode selected for task-13 (timeout) + task-16 (escaped),
    //    both fixed so the Playwright subset itself PASSES 2/2 — while task-14 (failed) & task-15 (unfinished) remain!
    assert.equal(
      runCliSubprocess([
        "--previous", state1Path,
        "--output", selectedList,
        "--mode", "selected",
        "--ids", `${caseTimeout.id},${caseEscaped.id}`,
        "--revision", REVISION_A,
        "--target", TARGET_DEV,
      ]).status,
      0,
    );

    const state2Path = path.join(dir, "state-2.json");
    const summary2Path = path.join(dir, "summary-2.md");
    const execLog2 = path.join(dir, "exec-2.log");
    const run2 = runPlaywright(dir, PLAYWRIGHT.cliPath, ["--test-list", selectedList], {
      CI_ESTA_TEST_STATE: state2Path,
      CI_ESTA_TEST_REVISION: REVISION_A,
      CI_ESTA_TEST_TARGET: TARGET_DEV,
      CI_ESTA_TEST_PREVIOUS: state1Path,
      GITHUB_STEP_SUMMARY: summary2Path,
      EXECUTION_LOG: execLog2,
      FIX_TIMEOUT: "1",
      FAIL_ESCAPED: "0",
    });

    // Playwright MUST exit non-zero despite the 2 selected tests passing (no false green!).
    assert.notEqual(run2.status, 0, "must refuse green when unselected failed/unfinished cases remain");

    // Verify ONLY the 2 selected tests ran (proving escaping in --test-list matched task-16 and prior passes were NOT re-run!).
    const executedInRun2 = readFileSync(execLog2, "utf8").trim().split("\n").sort();
    assert.deepEqual(executedInRun2, ["task-13", "task-16"]);

    const state2 = readStateFile(state2Path);
    assert.equal(state2.counts.total, 16);
    assert.equal(state2.counts.passed, 13); // 11 preserved + task-13 + task-16
    assert.equal(state2.counts.flaky, 1); // preserved from run1
    assert.equal(state2.counts.timedOut, 0);
    assert.equal(state2.counts.failed, 1); // task-14 still failed!
    assert.equal(state2.counts.unfinished, 1); // task-15 still unfinished!
    assert.equal(state2.complete, false);
    assert.equal(state2.status, "failed");
    assert.equal(state2.cases.find((c) => c.id === caseFlaky.id).source, "previous");
    assert.equal(state2.cases.find((c) => c.id === caseEscaped.id).source, "current");
    assert.equal(state2.cases.find((c) => c.id === caseEscaped.id).outcome, "passed");

    // --check MUST fail on state2 as well.
    const check2 = runCliSubprocess(["--check", state2Path, "--revision", REVISION_A, "--target", TARGET_DEV]);
    assert.equal(check2.status, 1);
    assert.match(check2.stderr, new RegExp(casePersistent.id));
    assert.match(check2.stderr, new RegExp(caseUnfinished.id));

    // 5. Anti-false-green with 0 selected tests: fix task-14 via --mode failed (leaving ONLY task-15 unfinished),
    //    then re-run --mode failed (which emits 0 tests) and verify Playwright STILL refuses green!
    const failedOnlyList = path.join(dir, "failed-only.txt");
    assert.equal(
      runCliSubprocess([
        "--previous", state2Path, "--output", failedOnlyList, "--mode", "failed",
        "--revision", REVISION_A, "--target", TARGET_DEV,
      ]).status,
      0,
    );
    const state2bPath = path.join(dir, "state-2b.json");
    const run2b = runPlaywright(dir, PLAYWRIGHT.cliPath, ["--test-list", failedOnlyList], {
      CI_ESTA_TEST_STATE: state2bPath,
      CI_ESTA_TEST_REVISION: REVISION_A,
      CI_ESTA_TEST_TARGET: TARGET_DEV,
      CI_ESTA_TEST_PREVIOUS: state2Path,
      FIX_PERSISTENT: "1",
    });
    assert.notEqual(run2b.status, 0, "must still refuse green while task-15 remains unfinished");
    const state2b = readStateFile(state2bPath);
    assert.equal(state2b.counts.failed, 0);
    assert.equal(state2b.counts.unfinished, 1);
    assert.equal(state2b.status, "incomplete");
    assert.equal(state2b.complete, false);

    // Running --mode failed now produces a 0-test list; Playwright executes 0 tests but MUST still refuse green!
    const emptyFailedList = path.join(dir, "empty-failed.txt");
    assert.equal(
      runCliSubprocess([
        "--previous", state2bPath, "--output", emptyFailedList, "--mode", "failed",
        "--revision", REVISION_A, "--target", TARGET_DEV,
      ]).status,
      0,
    );
    const zeroExecLog = path.join(dir, "exec-zero.log");
    const runZero = runPlaywright(dir, PLAYWRIGHT.cliPath, ["--test-list", emptyFailedList], {
      CI_ESTA_TEST_STATE: state2bPath, // also exercises in-place resume (STATE === PREVIOUS)!
      CI_ESTA_TEST_REVISION: REVISION_A,
      CI_ESTA_TEST_TARGET: TARGET_DEV,
      CI_ESTA_TEST_PREVIOUS: state2bPath,
      EXECUTION_LOG: zeroExecLog,
    });
    assert.notEqual(runZero.status, 0, "0-test Playwright run must NOT turn incomplete merged state green");
    assert.equal(existsSync(zeroExecLog), false);

    // 6. Final recovery via --mode resume (in-place on state2bPath): runs ONLY task-15 (15 prior passes preserved!).
    const resumeList = path.join(dir, "resume.txt");
    assert.equal(
      runCliSubprocess([
        "--previous", state2bPath,
        "--output", resumeList,
        "--mode", "resume",
        "--revision", REVISION_A,
        "--target", TARGET_DEV,
      ]).status,
      0,
    );

    const summary3Path = path.join(dir, "nested-summary", "summary-3.md");
    const execLog3 = path.join(dir, "exec-3.log");
    const run3 = runPlaywright(dir, PLAYWRIGHT.cliPath, ["--test-list", resumeList], {
      CI_ESTA_TEST_STATE: state2bPath,
      CI_ESTA_TEST_REVISION: REVISION_A,
      CI_ESTA_TEST_TARGET: TARGET_DEV,
      CI_ESTA_TEST_PREVIOUS: state2bPath,
      GITHUB_STEP_SUMMARY: summary3Path,
      EXECUTION_LOG: execLog3,
    });

    assert.equal(run3.status, 0, `final resume run should exit 0:\n${run3.stdout}\n${run3.stderr}`);
    const executedInRun3 = readFileSync(execLog3, "utf8").trim().split("\n").sort();
    assert.deepEqual(executedInRun3, ["task-15"]);

    const state3 = readStateFile(state2bPath);
    assert.equal(state3.counts.total, 16);
    assert.equal(state3.counts.passed, 15);
    assert.equal(state3.counts.flaky, 1);
    assert.equal(state3.counts.failed, 0);
    assert.equal(state3.counts.timedOut, 0);
    assert.equal(state3.counts.unfinished, 0);
    assert.equal(state3.complete, true);
    assert.equal(state3.status, "passed");

    const check3 = runCliSubprocess(["--check", state2bPath, "--revision", REVISION_A, "--target", TARGET_DEV]);
    assert.equal(check3.status, 0, check3.stderr);
    assert.match(check3.stdout, /complete=true status=passed total=16 passed=15 flaky=1 skipped=0/);

    const summary3Raw = readFileSync(summary3Path, "utf8");
    assert.match(summary3Raw, /Test Recovery Summary · Passed/);
    assert.match(summary3Raw, /Preserved prior passes:\*\* 15/);
  },
);

test(
  "Real Playwright 1.63 E2E: multi-project --test-list isolation executes only the selected project's case",
  {
    skip: PLAYWRIGHT
      ? false
      : "@playwright/test not installed; set CI_ESTA_PLAYWRIGHT_CLI to run real Playwright 1.63 integration tests",
  },
  (t) => {
    const dir = makeTempDir(t, "pw-recovery-multiproj-");
    const testsDir = path.join(dir, "tests");
    mkdirSync(testsDir, { recursive: true });
    const pwImport = pathToFileURL(PLAYWRIGHT.indexMjs).href;
    writeFileSync(
      path.join(dir, "playwright.config.mjs"),
      `export default {
  testDir: "./tests",
  workers: 1,
  retries: 0,
  reporter: [
    ["line"],
    [process.env.CI_ESTA_TEST_RECOVERY_REPORTER],
  ],
  projects: [
    { name: "main" },
    { name: "secondary" },
  ],
};
`,
    );
    writeFileSync(
      path.join(testsDir, "shared.spec.mjs"),
      `import { appendFileSync } from "node:fs";
import { test, expect } from ${JSON.stringify(pwImport)};

test("shared title > check", async ({}, testInfo) => {
  if (process.env.EXECUTION_LOG) {
    appendFileSync(process.env.EXECUTION_LOG, testInfo.project.name + "\\n");
  }
  if (testInfo.project.name === "main" && process.env.FIX_MAIN !== "1") {
    expect(false).toBe(true);
  }
  expect(true).toBe(true);
});
`,
    );

    const statePath = path.join(dir, "state.json");
    const run1 = runPlaywright(dir, PLAYWRIGHT.cliPath, [], {
      CI_ESTA_TEST_STATE: statePath,
      CI_ESTA_TEST_REVISION: REVISION_A,
      CI_ESTA_TEST_TARGET: TARGET_DEV,
    });
    assert.notEqual(run1.status, 0);
    const state1 = readStateFile(statePath);
    assert.equal(state1.counts.total, 2);
    assert.equal(state1.counts.passed, 1);
    assert.equal(state1.counts.failed, 1);

    const listPath = path.join(dir, "failed.txt");
    assert.equal(
      runCliSubprocess([
        "--previous", statePath, "--output", listPath, "--mode", "failed",
        "--revision", REVISION_A, "--target", TARGET_DEV,
      ]).status,
      0,
    );

    const execLog2 = path.join(dir, "exec2.log");
    const run2 = runPlaywright(dir, PLAYWRIGHT.cliPath, ["--test-list", listPath], {
      CI_ESTA_TEST_STATE: statePath,
      CI_ESTA_TEST_REVISION: REVISION_A,
      CI_ESTA_TEST_TARGET: TARGET_DEV,
      CI_ESTA_TEST_PREVIOUS: statePath,
      EXECUTION_LOG: execLog2,
      FIX_MAIN: "1",
    });
    assert.equal(run2.status, 0, `${run2.stdout}\n${run2.stderr}`);
    assert.deepEqual(readFileSync(execLog2, "utf8").trim().split("\n"), ["main"]);
    const state2 = readStateFile(statePath);
    assert.equal(state2.complete, true);
    assert.equal(state2.cases.find((c) => c.project === "secondary").source, "previous");
    assert.equal(state2.cases.find((c) => c.project === "main").source, "current");
  },
);

test("a skipped retry cannot turn a previous failure into a pass", (t) => {
  const dir = makeTempDir(t);
  const stateFile = path.join(dir, "current.json");
  const previousStateFile = path.join(dir, "previous.json");
  const item = makeCase({ outcome: "failed" });
  writeFileSync(previousStateFile, JSON.stringify(makeState({ cases: [item], runStatus: "failed" })));
  const reporter = new TestRecoveryReporter({ stateFile, previousStateFile, revision: REVISION_A, target: TARGET_DEV });
  const entry = {
    titlePath: () => ["", item.project, item.file, ...item.titlePath],
    location: { file: path.join(dir, item.file) },
    expectedStatus: "skipped", outcome: () => "skipped",
  };
  reporter.onBegin({ rootDir: dir }, { allTests: () => [entry] });
  reporter.onTestBegin(entry);
  reporter.onTestEnd(entry, {status: "skipped", duration: 0});
  assert.deepEqual(reporter.onEnd({status:"passed"}), {status:"failed"});
  assert.equal(readStateFile(stateFile).complete, false);
});

// Each attempt lists the case's Playwright result statuses; null means the runner died mid-test.
for (const [label, attempts, expected] of [
  ["failure then skip on the automatic retry", [["failed", "skipped"]], "failed"],
  ["skip, then skip", [["failed", "failed"], ["skipped"], ["skipped"]], "failed"],
  ["fail then skip within the rerun", [["failed", "failed"], ["failed", "skipped"]], "failed"],
  ["killed rerun, then skip", [["timedOut", "timedOut"], null, ["skipped"]], "timedOut"],
  ["interrupted automatic retry, then skip", [["failed", "interrupted"], ["skipped"]], "failed"],
  ["control: a later pass clears it", [["failed", "failed"], ["skipped"], ["passed"]], "passed"],
  ["control: a case that never failed may skip", [["interrupted"], ["skipped"]], "skipped"],
]) {
  test(`a recorded failure survives until it passes: ${label}`, (t) => {
    const dir = makeTempDir(t);
    let previousStateFile;
    for (const [index, statuses] of attempts.entries()) {
      const stateFile = path.join(dir, `state-${index}.json`);
      const reporter = new TestRecoveryReporter({ stateFile, previousStateFile, revision: REVISION_A, target: TARGET_DEV });
      const entry = {
        titlePath: () => ["", "main", "a.spec.ts", "case"],
        location: { file: path.join(dir, "a.spec.ts") },
        expectedStatus: statuses?.at(-1) === "skipped" ? "skipped" : "passed",
        results: [],
        // Mirrors Playwright 1.63 computeTestCaseOutcome for these sequences.
        outcome() {
          const seen = this.results.map((item) => item.status).filter((status) => status !== "interrupted");
          const failed = seen.some((status) => status === "failed" || status === "timedOut");
          if (!failed) return seen.includes("passed") ? "expected" : "skipped";
          return seen.some((status) => status === "passed" || status === "skipped") ? "flaky" : "unexpected";
        },
      };
      reporter.onBegin({ rootDir: dir }, { allTests: () => [entry] });
      reporter.onTestBegin(entry);
      for (const [retry, status] of (statuses ?? []).entries()) {
        entry.results.push({ status, retry, duration: 1 });
        reporter.onTestEnd(entry, entry.results.at(-1));
      }
      if (statuses) reporter.onEnd({ status: "passed" });
      previousStateFile = stateFile;
    }
    const state = readStateFile(previousStateFile);
    assert.equal(state.cases[0].outcome, expected);
    assert.equal(state.complete, ["passed", "skipped"].includes(expected));
  });
}
