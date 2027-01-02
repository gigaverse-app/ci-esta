"""Adoption advice reads actual workflow wiring without executing consumer code."""

import json
import subprocess
import sys
from pathlib import Path

import pytest


def audit(root: Path, *args: str) -> dict:
    result = subprocess.run(
        [sys.executable, "-m", "ci_esta.cli", "adoption", "--root", str(root), "--json", *args],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def write(root: Path, path: str, content: str) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)


@pytest.mark.parametrize("matrix", [
    {"os": ["linux", "windows"], "exclude": [{"os": "macos"}]},
    {"os": ["linux", "windows"], "include": [{"os": "linux", "extra": True}]},
])
def test_adoption_counts_expanded_matrix_jobs_not_include_exclude_entries(tmp_path, matrix):
    write(tmp_path, ".github/workflows/ci.yml", json.dumps({
        "jobs": {"tests": {"strategy": {"matrix": matrix}, "steps": [{"run": "pytest"}]}},
    }))
    assert audit(tmp_path)["workflows"][0]["jobs"][0]["matrix_size"] == 2


def test_adoption_detects_cargo_projects_and_suggests_nextest_selection_and_rust_cache(tmp_path):
    write(tmp_path, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\n')
    write(
        tmp_path,
        ".github/workflows/ci.yml",
        """
on: [pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - run: cargo test --workspace
""",
    )
    report = audit(tmp_path)
    assert "Cargo.toml" in report["project_files"]
    assert "cargo test" in report["workflows"][0]["jobs"][0]["test_commands"]
    ids = {item["id"] for item in report["suggestions"]}
    assert {"cargo-nextest", "cargo-selection", "rust-cache"} <= ids

    # Adopting Swatinem/rust-cache + run-cargo-tests clears all three Rust suggestions.
    write(
        tmp_path,
        ".github/workflows/ci.yml",
        """
on: [pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: Swatinem/rust-cache@v2
      - uses: gigaverse-app/ci-esta/actions/run-cargo-tests@v1
        with:
          previous-failures: prev.txt
""",
    )
    adopted = audit(tmp_path)
    adopted_ids = {item["id"] for item in adopted["suggestions"]}
    assert not ({"cargo-nextest", "cargo-selection", "rust-cache"} & adopted_ids)


def test_report_discovers_missing_feedback_and_does_not_enable_retention(tmp_path):
    write(tmp_path, ".github/workflows/tests.yml", """
jobs:
  tests:
    steps:
      - uses: gigaverse-app/pytest-selective/actions/test-impact@v1
        with:
          full: "${{ github.event_name == 'schedule' }}"
      - uses: gigaverse-app/ci-esta/actions/learn-test-timings@v1
      - run: pytest -q
""")
    before = list(tmp_path.rglob("*"))
    report = audit(tmp_path)
    assert {item["id"] for item in report["suggestions"]} >= {"checkpoint-policy", "timing-feedback", "reporting"}
    assert report["retention"] == "no shared history-key found"
    assert list(tmp_path.rglob("*")) == before
    rendered = subprocess.run([sys.executable, "-m", "ci_esta.cli", "adoption", "--root", str(tmp_path)],
                              capture_output=True, text=True, check=True).stdout
    # The text readers see first says what a history-key is and that only timing-balanced shards need one.
    assert "timing retention: no shared history-key found (a history-key keeps learned test timings" in rendered
    assert all(item["evidence"] for item in report["suggestions"])


def test_local_composite_and_reusable_workflow_are_followed_once(tmp_path):
    write(tmp_path, ".github/workflows/tests.yml", """
jobs:
  local:
    steps:
      - uses: ./.github/actions/shared
  external:
    uses: other/project/.github/workflows/tests.yml@v1
  report:
    uses: gigaverse-app/ci-esta/.github/workflows/report.yml@v1
""")
    write(tmp_path, ".github/actions/shared/action.yml", """
runs:
  using: composite
  steps:
    - uses: ./.github/actions/shared
    - uses: gigaverse-app/pytest-selective/actions/test-impact@v1
    - uses: gigaverse-app/ci-esta/actions/restore-test-timings@v1
      with:
        history-key: lane-v1
    - uses: gigaverse-app/ci-esta/actions/learn-test-timings@v1
      with:
        history-key: lane-v1
""")
    report = audit(tmp_path)
    assert report["retention"] == "configured; verify lane keys and trusted writers"
    assert "timing-feedback" not in {item["id"] for item in report["suggestions"]}
    assert any("other/project" in item for item in report["limitations"])
    assert len(report["files"]) == 2


def test_incomplete_history_pair_is_actionable_and_ignore_only_suppresses_advice(tmp_path):
    write(tmp_path, ".github/workflows/tests.yml", """
jobs:
  tests:
    steps:
      - uses: gigaverse-app/ci-esta/actions/learn-test-timings@v1
        with:
          history-key: lane-v1
""")
    report = audit(tmp_path)
    assert "history-restore" in {item["id"] for item in report["suggestions"]}
    assert "merged-pr-timing-promotion" in {item["id"] for item in report["suggestions"]}
    ignored = audit(tmp_path, "--ignore", "history-restore")
    assert "history-restore" not in {item["id"] for item in ignored["suggestions"]}
    assert ignored["actions"] == report["actions"]


def test_collector_is_a_shared_writer_and_satisfies_default_promotion_advice(tmp_path):
    write(tmp_path, ".github/workflows/history.yml", """
jobs:
  timings:
    steps:
      - uses: gigaverse-app/ci-esta/actions/restore-test-timings@v1
        with:
          history-key: unit
      - uses: gigaverse-app/ci-esta/actions/promote-merged-pr-timings@v1
        with:
          history-key: unit
""")
    report = audit(tmp_path)
    assert report["retention"] == "configured; verify lane keys and trusted writers"
    assert not {"history-writer", "merged-pr-timing-promotion"}.intersection(
        item["id"] for item in report["suggestions"])


def test_invalid_yaml_and_missing_local_action_are_reported_as_unknown(tmp_path):
    write(tmp_path, ".github/workflows/invalid.yml", "jobs: [broken")
    write(tmp_path, ".github/workflows/local.yml", "jobs: {test: {steps: [{uses: './missing'}]}}")
    report = audit(tmp_path)
    assert len(report["limitations"]) >= 2
    assert report["files"]


def test_bun_consumer_is_not_told_to_adopt_python_selection(tmp_path):
    write(tmp_path, ".github/workflows/test.yml", "jobs: {test: {steps: [{run: 'bun test'}]}}")
    report = audit(tmp_path)
    assert "python-selection" not in {item["id"] for item in report["suggestions"]}
    assert "bun-reporting" in {item["id"] for item in report["suggestions"]}


def test_plan_work_counts_as_python_selection(tmp_path):
    """The shape of dry-lint's ci.yml: plan-work selects whole lanes and the pytest job runs when its lane does."""
    write(tmp_path, ".github/workflows/ci.yml", """
jobs:
  plan:
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  test:
    needs: plan
    if: fromJSON(needs.plan.outputs.lanes).test
    steps:
      - run: uv run --no-sync pytest -q --cov --cov-report=term-missing --cov-fail-under=100
""")
    assert "python-selection" not in {item["id"] for item in audit(tmp_path)["suggestions"]}
    # A second workflow runs pytest with no selector of its own; plan-work in ci.yml does not select its jobs.
    write(tmp_path, ".github/workflows/dryer.yml", "jobs: {dryer: {steps: [{run: 'uv run --no-sync pytest -q'}]}}")
    (advice,) = [item for item in audit(tmp_path)["suggestions"] if item["id"] == "python-selection"]
    assert advice["evidence"] == [".github/workflows/dryer.yml"]


def test_inventory_does_not_publish_arbitrary_action_inputs(tmp_path):
    write(tmp_path, ".github/workflows/test.yml", """
jobs:
  test:
    steps:
      - uses: gigaverse-app/ci-esta/actions/restore-test-timings@v1
        with:
          history-key: lane-v1
          token: fake-secret-that-must-not-be-published
""")
    report = audit(tmp_path)
    assert "fake-secret" not in json.dumps(report)
    assert report["actions"][0]["inputs"]["history-key"] == "lane-v1"


def test_bun_copied_checkpoint_policy_is_discoverable(tmp_path):
    write(tmp_path, ".github/workflows/test.yml", """
jobs:
  test:
    steps:
      - uses: gigaverse-app/ci-esta/actions/run-bun-tests@v1
        with:
          full: "${{ github.run_attempt > 1 }}"
""")
    report = audit(tmp_path)
    assert "checkpoint-policy" in {item["id"] for item in report["suggestions"]}
    assert "python-selection" not in {item["id"] for item in report["suggestions"]}


SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
TOX_CI = f"""
name: CI
on:
  pull_request:
  push:
    branches: [main]
jobs:
  build:
    name: Build
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@{SHA} # v7.0.1
  tests:
    name: Tests on ${{{{ matrix.python-version }}}}
    needs: build
    strategy:
      matrix:
        python-version: ${{{{ fromJson(needs.build.outputs.versions) }}}}
    steps:
      - uses: actions/setup-python@{SHA} # v7.1.0
      - run: uvx --with tox-uv tox run -f py-tests
  coverage:
    needs: tests
    if: always()
    steps:
      - run: coverage report --fail-under=100
  lint:
    needs: build
    strategy:
      matrix:
        os: [ubuntu-latest, windows-latest]
        tool: [ruff, mypy]
        exclude:
          - {{os: windows-latest, tool: mypy}}
    steps:
      - run: nox -s lint
  required:
    name: All required checks
    if: always()
    needs: [coverage, lint]
    steps:
      - uses: re-actors/alls-green@{SHA} # v1.3.0
        with:
          jobs: ${{{{ toJSON(needs) }}}}
  colors:
    needs: build
    steps:
      - run: tox run -f color
"""


def test_report_names_the_gate_its_blind_spots_and_the_measurement_to_run(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", TOX_CI)
    write(tmp_path, ".github/workflows/docs.yml", "name: Docs\non: push\njobs: {docs: {steps: [{run: make html}]}}")
    write(tmp_path, "tox.ini", "[tox]\n")
    report = audit(tmp_path)
    ci = next(flow for flow in report["workflows"] if flow["source"] == ".github/workflows/ci.yml")
    assert ci["triggers"] == ["pull_request", "push"]
    jobs = {job["id"]: job for job in ci["jobs"]}
    assert [job_id for job_id, job in jobs.items() if job["gate_candidate"]] == ["required"]
    assert jobs["tests"]["matrix"] and jobs["tests"]["matrix_size"] is None
    assert jobs["lint"]["matrix_size"] == 3
    assert jobs["tests"]["test_commands"] == ["tox"] and jobs["lint"]["test_commands"] == ["nox"]
    assert ci["outside_gate"] == ["colors"]
    suggestions = {item["id"]: item for item in report["suggestions"]}
    # coverage runs after failures, so a failing test job reaches the gate only through a job that can still pass.
    assert "tests" in suggestions["gate-indirect"]["advice"]
    assert suggestions["matrix-setup"]["evidence"] == [".github/workflows/ci.yml"]
    assert suggestions["reporting"]["evidence"] == [".github/workflows/ci.yml"]
    assert report["pinning"].startswith("all 3 external references are commit SHAs")
    assert "uv.lock" not in report["project_files"] and "tox.ini" in report["project_files"]
    measure = report["next_steps"][-1]
    assert "--workflow ci.yml" in measure and "--gate 'All required checks'" in measure


PACKED = """
name: Tests
on: [pull_request]
jobs:
  plan:
    outputs:
      pools: ${{ steps.pools.outputs.pools }}
    steps:
      - id: pools
        uses: gigaverse-app/ci-esta/actions/plan-runner-pools@v1
        with: {shards: '4', shards-per-runner: '2'}
  tests-linux:
    name: ${{ join(matrix.pool.versions, ', ') }}
    needs: %s
    strategy:
      matrix:
        pool: ${{ fromJSON(needs.%s.outputs.pools) }}
    steps:
      - run: uv run --locked tox run-parallel -e "$ENVS"
"""


def test_matrix_already_packed_by_plan_runner_pools_is_not_told_to_pack(tmp_path):
    write(tmp_path, ".github/workflows/tests.yaml", PACKED % ("plan", "plan"))
    report = audit(tmp_path)
    job = next(job for job in report["workflows"][0]["jobs"] if job["id"] == "tests-linux")
    assert job["packed_by"] == "plan"
    assert "matrix-setup" not in {item["id"] for item in report["suggestions"]}
    text = subprocess.run([sys.executable, "-m", "ci_esta.cli", "adoption", "--root", str(tmp_path)],
                          capture_output=True, text=True).stdout
    assert "tests-linux: run-time matrix; packed by 'plan'; runs tox" in text


def test_matrix_from_an_unrelated_job_output_is_still_a_packing_candidate(tmp_path):
    workflow = (PACKED % ("[plan, versions]", "versions")).replace("jobs:\n", "jobs:\n  versions: {}\n", 1)
    write(tmp_path, ".github/workflows/tests.yaml", workflow)
    report = audit(tmp_path)
    assert "matrix-setup" in {item["id"] for item in report["suggestions"]}


def test_sha_pinned_actions_keep_the_v1_default_unless_zizmor_rejects_tags(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", TOX_CI)
    assert "use `@v1` for CI-esta actions unless" in audit(tmp_path)["pinning"]
    write(tmp_path, ".pre-commit-config.yaml", "repos:\n  - repo: https://github.com/zizmorcore/zizmor-pre-commit\n")
    pinning = audit(tmp_path)["pinning"]
    assert ".pre-commit-config.yaml runs zizmor" in pinning and "@<sha> # vX.Y.Z" in pinning


def test_gate_that_needs_its_test_jobs_directly_has_no_blind_spot(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", TOX_CI.replace("needs: [coverage, lint]", "needs: [tests, coverage, lint]"))
    report = audit(tmp_path)
    assert "gate-indirect" not in {item["id"] for item in report["suggestions"]}


def test_text_output_lists_each_workflow_and_next_step(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", TOX_CI)
    result = subprocess.run([sys.executable, "-m", "ci_esta.cli", "adoption", "--root", str(tmp_path)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert ".github/workflows/ci.yml (CI; pull_request, push): 6 jobs; aggregate gate: 'All required checks'" in result.stdout
    assert "not behind the gate: colors" in result.stdout
    assert "ci-esta report --repository OWNER/REPO" in result.stdout


REUSE_PLANNER = """
jobs:
  plan:
    outputs:
      receipt: ${{ steps.evidence.outputs.receipt }}
    steps:
%s
      - id: evidence
        uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
        with:
          lanes: '{"tests":"Tests"}'
          input-paths: '["src","tests"]'
          reuse-after-merge: 'true'
  tests:
    name: Tests
    needs: plan
    steps:
      - run: pytest -q
%s
"""
MARKER = """      - name: "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}"
        if: github.event_name == 'pull_request'
        run: 'true'"""
RECEIPT = """      - name: ${{ needs.plan.outputs.receipt || 'No execution receipt' }}
        if: ${{ needs.plan.outputs.receipt != '' }}
        run: 'true'"""


def reuse_suggestions(tmp_path: Path, marker: str, receipt: str) -> set[str]:
    write(tmp_path, ".github/workflows/ci.yml", REUSE_PLANNER % (marker, receipt))
    return {item["id"] for item in audit(tmp_path)["suggestions"]}


def test_reuse_after_merge_without_ownership_marker_is_flagged(tmp_path):
    # pytest-quint-connect #34: every PR run lacked pull_requests metadata, so the push after each merge
    # rejected them as "not associated with PR" and reran all lanes until the marker was added (#37).
    assert "reuse-ownership-marker" in reuse_suggestions(tmp_path, "", RECEIPT)
    assert "reuse-ownership-marker" not in reuse_suggestions(tmp_path, MARKER, RECEIPT)


def test_marker_inside_a_composite_action_does_not_count(tmp_path):
    write(tmp_path, ".github/actions/mark/action.yml", "runs:\n  using: composite\n  steps:\n" + MARKER.replace("      -", "    -"))
    write(tmp_path, ".github/workflows/ci.yml", REUSE_PLANNER % ("      - uses: ./.github/actions/mark", RECEIPT))
    assert "reuse-ownership-marker" in {item["id"] for item in audit(tmp_path)["suggestions"]}


def test_lane_evidence_without_a_receipt_step_is_flagged(tmp_path):
    assert "reuse-receipt" in reuse_suggestions(tmp_path, MARKER, "")
    assert "reuse-receipt" not in reuse_suggestions(tmp_path, MARKER, RECEIPT)
    # A receipt published under another output name, like pytest-selective's contract-receipt, still counts.
    named = RECEIPT.replace("outputs.receipt", "outputs.contract-receipt")
    assert "reuse-receipt" not in reuse_suggestions(tmp_path, MARKER, named)
    # A reusable workflow names the step after the receipt its caller passes as an input.
    passed = RECEIPT.replace("needs.plan.outputs.receipt", "inputs.validation-receipt")
    assert "reuse-receipt" not in reuse_suggestions(tmp_path, MARKER, passed)


def test_reuse_without_merge_reuse_needs_no_marker(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", (REUSE_PLANNER % ("", RECEIPT)).replace("reuse-after-merge: 'true'", "reuse-after-merge: 'false'"))
    assert "reuse-ownership-marker" not in {item["id"] for item in audit(tmp_path)["suggestions"]}


RELEASE_PLEASE = """
on:
%s
jobs:
  release-please:
    steps:
      - uses: googleapis/release-please-action@v4
"""
ON_PUSH = "  push:\n    branches: [main]"
AFTER_CI = "  workflow_run:\n    workflows: [CI]\n    branches: [main]\n    types: [completed]"


def release_suggestions(
    tmp_path: Path, trigger: str, version_only: bool = True, action: str = "googleapis/release-please-action@v4"
) -> set[str]:
    planner = REUSE_PLANNER % (MARKER, RECEIPT)
    if version_only:
        planner = planner.replace("reuse-after-merge: 'true'", "reuse-after-merge: 'true'\n          reuse-version-only-release: 'true'")
    write(tmp_path, ".github/workflows/ci.yml", planner)
    write(tmp_path, ".github/workflows/release-please.yml",
          (RELEASE_PLEASE % trigger).replace("googleapis/release-please-action@v4", action))
    return {item["id"] for item in audit(tmp_path)["suggestions"]}


@pytest.mark.parametrize("action", ["googleapis/release-please-action@v4", "gigaverse-app/ci-esta/actions/release-please@v1"])
def test_version_only_reuse_with_release_please_on_push_is_flagged(tmp_path, action):
    # pytest-quint-connect #36 refreshed the release PR on every push to main. Its CI then raced main's CI on the
    # same code, found no receipt, and the 1.2.1 release PR reran all seven test jobs that main proved minutes later.
    assert "release-refresh-timing" in release_suggestions(tmp_path, ON_PUSH, action=action)


def test_release_please_after_main_ci_needs_nothing(tmp_path):
    assert "release-refresh-timing" not in release_suggestions(tmp_path, AFTER_CI)


def test_release_please_on_push_without_version_only_reuse_is_fine(tmp_path):
    assert "release-refresh-timing" not in release_suggestions(tmp_path, ON_PUSH, version_only=False)


def test_existing_timing_pair_does_not_need_an_additional_collector(tmp_path):
    write(tmp_path, ".github/workflows/tests.yml", """
jobs:
  timings:
    steps:
      - uses: gigaverse-app/ci-esta/actions/restore-test-timings@v1
        with:
          history-key: unit
      - uses: gigaverse-app/ci-esta/actions/learn-test-timings@v1
        with:
          history-key: unit
          complete-files: 'true'
""")
    report = audit(tmp_path)
    assert not {"history-writer", "history-restore", "merged-pr-timing-promotion"}.intersection(
        item["id"] for item in report["suggestions"])


def test_bun_action_execution_and_history_are_visible_to_adopters(tmp_path):
    write(tmp_path, '.github/workflows/test.yml', '''
name: Native tests
jobs:
  unit:
    steps:
      - uses: gigaverse-app/ci-esta/actions/run-bun-tests@v1
        with:
          timing-history: ${{ runner.temp }}/bun-history/unit.json
  gate:
    needs: unit
    steps:
      - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
''')
    report = audit(tmp_path)
    assert report['workflows'][0]['jobs'][0]['test_commands'] == ['bun test']
    assert any('--workflow test.yml' in step for step in report['next_steps'])
    assert 'Bun timing-history configured' in report['retention']
    assert 'verify persistence' in report['retention']
    assert 'python-selection' not in {item['id'] for item in report['suggestions']}


def test_bun_report_action_does_not_claim_test_execution(tmp_path):
    write(tmp_path, '.github/workflows/report.yml', '''
jobs:
  report:
    steps:
      - uses: gigaverse-app/ci-esta/actions/report-bun-tests@v1
''')
    report = audit(tmp_path)
    assert report['workflows'][0]['jobs'][0]['test_commands'] == []
    assert report['retention'] == 'no shared history-key found'


DEVICE_CHAIN = """
name: Device measurement
on: [workflow_dispatch]
jobs:
  prepare: {steps: [{run: echo plan}]}
  baseline-1: {needs: prepare, uses: ./.github/workflows/measure.yml}
  baseline-2: {needs: [prepare, baseline-1], if: always(), uses: ./.github/workflows/measure.yml}
  baseline-report:
    needs: [prepare, baseline-1, baseline-2]
    if: always()
    steps:
      - run: test "${{ needs.baseline-1.result }}" = success
  load:
    needs: [prepare, baseline-report]
    if: always()
    uses: ./.github/workflows/measure.yml
  verdict:
    needs: [prepare, load]
    if: always()
    steps:
      - uses: actions/download-artifact@v4
      - run: node publish-verdicts.js
"""


def test_ordered_reusable_work_and_artifact_verdicts_are_not_told_to_widen_needs(tmp_path):
    # Sequential device measurements use always() to keep one device busy in turn; they do work, not aggregate.
    write(tmp_path, ".github/workflows/device.yml", DEVICE_CHAIN)
    write(tmp_path, ".github/workflows/measure.yml", "on: workflow_call\njobs: {run: {steps: [{run: measure}]}}")
    report = audit(tmp_path)
    jobs = {job["id"]: job for job in next(f for f in report["workflows"] if f["source"].endswith("device.yml"))["jobs"]}
    assert not jobs["load"]["gate_candidate"] and not jobs["baseline-2"]["gate_candidate"]
    assert jobs["baseline-report"]["judges_results"] and not jobs["verdict"]["judges_results"]
    # The verdict reads artifacts, so adding jobs to its `needs` would not change what it reports.
    assert "gate-indirect" not in {item["id"] for item in report["suggestions"]}


def test_a_step_env_reading_results_makes_a_gate_that_needs_direct_prerequisites(tmp_path):
    workflow = DEVICE_CHAIN.replace(
        "      - run: node publish-verdicts.js",
        "      - run: node publish-verdicts.js\n        env:\n          RESULTS: ${{ needs.load.result }}")
    write(tmp_path, ".github/workflows/device.yml", workflow)
    write(tmp_path, ".github/workflows/measure.yml", "on: workflow_call\njobs: {run: {steps: [{run: measure}]}}")
    advice = {item["id"]: item["advice"] for item in audit(tmp_path)["suggestions"]}
    assert "gate 'verdict' reaches baseline-report only through 'load'" in advice["gate-indirect"]


def test_test_lanes_and_admission_conditions_are_work_not_gates(tmp_path):
    workflow = """
name: CI
on: [push]
jobs:
  base: {steps: [{run: echo base}]}
  plan: {steps: [{run: echo plan}]}
  unit:
    needs: [base, plan]
    if: ${{ !cancelled() && needs.base.result == 'success' }}
    steps: [{run: bun test}]
  gate:
    needs: [base, plan, unit]
    if: always()
    steps:
      - run: test "${{ needs.unit.result }}" = success
"""
    write(tmp_path, ".github/workflows/ci.yml", workflow)
    jobs = {job["id"]: job for job in audit(tmp_path)["workflows"][0]["jobs"]}
    assert [job_id for job_id, job in jobs.items() if job["gate_candidate"]] == ["gate"]
    assert not jobs["unit"]["judges_results"]


REVIEWED = """reviewed:
  - suggestion: gate-indirect
    evidence: .github/workflows/device.yml
    match: "gate 'verdict'"
    reason: The verdict reports the load measurement only; baselines are graded separately by design.
  - suggestion: matrix-setup
    evidence: .github/workflows/gone.yml
    reason: Removed workflow.
"""


def test_reviewed_decisions_move_findings_out_of_open_suggestions_and_flag_stale_ones(tmp_path):
    workflow = DEVICE_CHAIN.replace(
        "      - run: node publish-verdicts.js",
        "      - run: node publish-verdicts.js\n        env:\n          RESULTS: ${{ needs.load.result }}")
    write(tmp_path, ".github/workflows/device.yml", workflow)
    write(tmp_path, ".github/workflows/measure.yml", "on: workflow_call\njobs: {run: {steps: [{run: measure}]}}")
    write(tmp_path, ".github/ci-esta-reviewed.yaml", REVIEWED)
    report = audit(tmp_path)
    assert "gate-indirect" not in {item["id"] for item in report["suggestions"]}
    assert [entry["suggestion"]["id"] for entry in report["reviewed"]] == ["gate-indirect"]
    assert report["reviewed"][0]["decision"]["reason"].startswith("The verdict reports")
    assert [entry["evidence"] for entry in report["stale_reviews"]] == [".github/workflows/gone.yml"]
    text = subprocess.run([sys.executable, "-m", "ci_esta.cli", "adoption", "--root", str(tmp_path)],
                          capture_output=True, text=True).stdout
    assert "Reviewed in .github/ci-esta-reviewed.yaml (1):" in text and "Stale entries" in text


@pytest.mark.parametrize("content", [
    "reviewed:\n  - suggestion: gate-indirect\n    evidence: x.yml\n",  # no reason
    "reviewed:\n  - suggestion: gate-indirect\n    evidence: x.yml\n    reason: ''\n",
    "reviewed:\n  - suggestion: gate-indirect\n    evidence: x.yml\n    reason: r\n    because: typo\n",
    "reviewed: []\n",
])
def test_a_decision_without_a_reason_or_with_unknown_keys_fails_loudly(tmp_path, content):
    write(tmp_path, ".github/ci-esta-reviewed.yaml", content)
    result = subprocess.run([sys.executable, "-m", "ci_esta.cli", "adoption", "--root", str(tmp_path)],
                            capture_output=True, text=True)
    assert result.returncode == 2 and "ci-esta-reviewed.yaml" in result.stderr


BUN_LANE = """
name: Tests
on: [pull_request]
jobs:
  unit:
    steps:
%s      - uses: gigaverse-app/ci-esta/actions/run-bun-tests@v1
        with:
          inventory: inventory.json
%s
"""
RESOLVE = """      - id: failures
        uses: gigaverse-app/ci-esta/actions/resolve-previous-failures@v1
        with: {artifact-pattern: 'bun-test-*', test-files: bun}
"""


@pytest.mark.parametrize(("resolve", "fed", "advised"), [
    ("", "", True),
    (RESOLVE, "", True),  # resolved but never handed to the runner
    (RESOLVE, "          previous-failures: ${{ steps.failures.outputs.failures-file }}", False),
])
def test_failed_first_is_advised_until_the_runner_gets_previous_failures(tmp_path, resolve, fed, advised):
    write(tmp_path, ".github/workflows/tests.yml", BUN_LANE % (resolve, fed))
    suggestions = {item["id"]: item for item in audit(tmp_path)["suggestions"]}
    assert ("failed-first" in suggestions) is advised
    if advised:
        assert suggestions["failed-first"]["evidence"] == [".github/workflows/tests.yml"]
        assert suggestions["failed-first"]["guide"].endswith("/docs/failed-first/")


def test_failed_first_opt_out_is_a_recorded_decision(tmp_path):
    write(tmp_path, ".github/workflows/tests.yml", BUN_LANE % ("", ""))
    write(tmp_path, ".github/ci-esta-reviewed.yaml",
          "reviewed:\n  - suggestion: failed-first\n    evidence: .github/workflows/tests.yml\n"
          "    reason: Every run is full and takes under a minute.\n")
    report = audit(tmp_path)
    assert "failed-first" not in {item["id"] for item in report["suggestions"]}
    assert [entry["suggestion"]["id"] for entry in report["reviewed"]] == ["failed-first"]


def test_lake_build_identifies_the_proof_workflow(tmp_path):
    for workflow, command in [("proof", "set -o pipefail\nlake build 2>&1 | tee build.log"),
                              ("notes", "echo 'lake build'")]:
        write(tmp_path, f".github/workflows/{workflow}.yml", json.dumps({
            "on": "pull_request", "jobs": {"check": {"steps": [{"run": command}]}},
        }))
    report = audit(tmp_path)
    assert [flow["jobs"][0]["test_commands"] for flow in report["workflows"]] == [[], ["lake build"]]
    assert any("--workflow proof.yml" in step for step in report["next_steps"])


@pytest.mark.parametrize(("step", "expected"), [
    ({"uses": "leanprover/lean-action@v1"}, ["lake build"]),
    ({"uses": "leanprover/lean-action@v1", "with": {"build": False, "lint": True}}, []),
    ({"run": "lake exe cache get && lake build"}, ["lake build"]),
    ({"run": '"$HOME/.elan/bin/lake" build'}, ["lake build"]),
    ({"run": "time lake build"}, ["lake build"]),
    ({"run": "LAKE_CACHE_DIR=cache lake --wfail build Mathlib"}, ["lake build"]),
    ({"run": "echo run lake build locally"}, []),
    ({"run": "snowflake build"}, []),
    ({"run": "lake exe cache get"}, []),
    # lean-action builds when `build` is "true", or when `auto-config` is on and `build` is not "false".
    ({"uses": "Leanprover/Lean-Action@v1"}, ["lake build"]),
    ({"uses": "leanprover/lean-action@v1", "with": {"auto-config": False, "lint": True}}, []),
    ({"uses": "leanprover/lean-action@v1", "with": {"auto-config": "false", "test": "true"}}, []),
    ({"uses": "leanprover/lean-action@v1", "with": {"auto-config": False, "build": True}}, ["lake build"]),
    ({"uses": "leanprover/lean-action@v1", "with": {"build": "default"}}, ["lake build"]),
    # Text that mentions the command without running it.
    ({"run": "echo 'next step; lake build'"}, []),
    ({"run": "# to reproduce: lake exe cache get && lake build"}, []),
    ({"run": "lake exe cache get  # then lake build\necho done"}, []),
    ({"run": "echo \"don't\" # isn't run: lake build"}, []),
    ({"run": "lake build-release"}, []),
    ({"run": "lake -d build test"}, []),
    ({"run": "bash build.sh lake build"}, []),
    # The command behind the wrappers and separators a shell allows.
    ({"run": "if ! lake build; then exit 1; fi"}, ["lake build"]),
    ({"run": "lake -d proof build"}, ["lake build"]),
    ({"run": "env LEAN_ABORT_ON_PANIC=1 lake build"}, ["lake build"]),
    ({"run": "lake exe cache get | tee log; nice lake build"}, ["lake build"]),
    ({"run": "nice -n 10 timeout 30m lake build"}, ["lake build"]),
    ({"run": "elan run stable lake build"}, ["lake build"]),
    ({"run": "elan run --install leanprover/lean4:v4.37.0 lake build --wfail"}, ["lake build"]),
    ({"run": "bash -c 'lake build'"}, ["lake build"]),
    ({"run": "bash -euo pipefail -c 'cd proof && lake build'"}, ["lake build"]),
    ({"run": "( cd proof && lake build )"}, ["lake build"]),
    ({"run": "cd proof\nlake build | tee out.log"}, ["lake build"]),
    ({"run": "lake update && lake exe cache get &&\n  lake build --wfail"}, ["lake build"]),
    ({"run": "lake build\\\n  Mathlib"}, ["lake build"]),
    ({"run": "lake exe cache get & lake build"}, ["lake build"]),
    ({"run": "echo 'two\nlines'\nlake build"}, ["lake build"]),
])
def test_lake_build_is_found_however_lean_projects_usually_run_it(tmp_path, step, expected):
    write(tmp_path, ".github/workflows/ci.yml", json.dumps({
        "on": "pull_request", "jobs": {"check": {"steps": [step]}},
    }))
    assert audit(tmp_path)["workflows"][0]["jobs"][0]["test_commands"] == expected


@pytest.mark.parametrize(("start", "finish", "flagged"), [
    ("", "", True), ("concurrency: comment-${{ github.ref }}", "", True),
    ("concurrency: one", "concurrency: {group: two}", True),
    ("concurrency: comment-${{ github.ref }}", "concurrency: {group: 'comment-${{ github.ref }}', cancel-in-progress: false}", False)])
def test_staged_comments_without_one_shared_concurrency_group_are_flagged(tmp_path, start, finish, flagged):
    report = "gigaverse-app/ci-esta/actions/ci-observability@v1"
    write(tmp_path, ".github/workflows/ci.yml", f"""on: pull_request
jobs:
  start:
    {start}
    steps: [{{uses: {report}, with: {{sticky-phase: start}}}}]
  finish:
    {finish}
    steps: [{{uses: {report}}}]
""")
    found = [item for item in audit(tmp_path)["suggestions"] if item["id"] == "sticky-concurrency"]
    assert bool(found) is flagged
    assert not found or found[0]["evidence"] == [".github/workflows/ci.yml"] and "start, finish" in found[0]["advice"]


def test_a_single_report_at_the_end_needs_no_concurrency_group(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", """on: pull_request
jobs:
  finish:
    steps: [{uses: gigaverse-app/ci-esta/actions/ci-observability@v1}]
""")
    assert "sticky-concurrency" not in {item["id"] for item in audit(tmp_path)["suggestions"]}


def test_waste_in_the_workflow_file_joins_the_suggestions_and_can_be_reviewed(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", """
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: npm ci
      - run: npm test
""")
    waste = {"no-cancel-rule", "push-and-pull-request", "no-time-limit", "install-without-cache"}
    suggestions = {item["id"]: item for item in audit(tmp_path)["suggestions"]}
    assert waste <= suggestions.keys()
    assert suggestions["no-time-limit"]["evidence"] == [".github/workflows/ci.yml"]
    write(tmp_path, ".github/ci-esta-reviewed.yaml", """reviewed:
  - suggestion: no-time-limit
    evidence: .github/workflows/ci.yml
    reason: The runner stops every job after ten minutes.
""")
    report = audit(tmp_path, "--ignore", "no-cancel-rule")
    assert waste & {item["id"] for item in report["suggestions"]} == {"push-and-pull-request", "install-without-cache"}
    assert [entry["suggestion"]["id"] for entry in report["reviewed"]] == ["no-time-limit"]


def test_explicit_gate_ignores_downstream_reporting_and_receipt_helpers_for_gate_indirect(tmp_path):
    """Reporting jobs and receipt helpers alongside an explicit validation-gate must not trigger gate-indirect."""
    write(tmp_path, ".github/workflows/ci.yml", """
name: CI
on: [pull_request]
jobs:
  guard:
    steps: [{run: echo guard}]
  plan:
    needs: guard
    if: ${{ !cancelled() }}
    steps: [{run: echo plan}]
  test:
    needs: [guard, plan]
    if: ${{ !cancelled() }}
    steps: [{run: pytest -q}]
  obligation-report:
    name: Explain test guarantees
    needs: [plan, test]
    if: ${{ !cancelled() && needs.plan.result == 'success' }}
    steps:
      - uses: gigaverse-app/pytest-obligation/report@v1
        with:
          test-result: ${{ needs.test.result }}
  test-receipt:
    name: Test pool receipt
    needs: [plan, test]
    if: ${{ !cancelled() && needs.plan.result == 'success' }}
    steps:
      - run: test "${{ needs.test.result }}" = success
  gate:
    name: Validation gate
    needs: [guard, plan, test]
    if: ${{ always() && !cancelled() }}
    steps:
      - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
        with:
          needs: ${{ toJSON(needs) }}
  ci-report:
    name: Publish final CI report
    needs: [plan, test, gate]
    if: ${{ always() && !cancelled() }}
    steps:
      - uses: gigaverse-app/ci-esta/actions/ci-observability-enrichment@v1
        env:
          TEST_RESULT: ${{ needs.test.result }}
      - uses: gigaverse-app/ci-esta/actions/ci-observability@v1
        with:
          github-token: ${{ github.token }}
""")
    report = audit(tmp_path)
    jobs = {job["id"]: job for job in report["workflows"][0]["jobs"]}
    assert jobs["gate"]["explicit_gate"] is True
    assert jobs["gate"]["gate_candidate"] is True
    assert jobs["obligation-report"]["explicit_gate"] is False
    assert jobs["obligation-report"]["gate_candidate"] is False
    assert jobs["ci-report"]["explicit_gate"] is False
    assert jobs["ci-report"]["gate_candidate"] is False
    assert jobs["test-receipt"]["explicit_gate"] is False
    assert "gate-indirect" not in {item["id"] for item in report["suggestions"]}


def test_explicit_gate_with_real_indirect_failure_path_still_flags_gate_indirect(tmp_path):
    """Positive control: an explicit validation-gate missing a prerequisite behind a failure-tolerant job is caught."""
    write(tmp_path, ".github/workflows/ci.yml", """
name: CI
on: [pull_request]
jobs:
  guard:
    steps: [{run: echo guard}]
  plan:
    needs: guard
    if: ${{ !cancelled() }}
    steps: [{run: echo plan}]
  test:
    needs: plan
    if: ${{ !cancelled() }}
    steps: [{run: pytest -q}]
  gate:
    name: Validation gate
    needs: [plan, test]
    if: ${{ !cancelled() }}
    steps:
      - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
        with:
          needs: ${{ toJSON(needs) }}
""")
    findings = [item for item in audit(tmp_path)["suggestions"] if item["id"] == "gate-indirect"]
    assert len(findings) == 1
    assert "gate 'Validation gate' reaches guard only through 'plan'" in findings[0]["advice"]


def test_custom_script_gate_without_explicit_gate_still_flags_gate_indirect(tmp_path):
    """Positive control: custom bash gate with no explicit gate action still flags indirect failure paths."""
    write(tmp_path, ".github/workflows/ci.yml", """
name: CI
on: [pull_request]
jobs:
  guard:
    steps: [{run: echo guard}]
  plan:
    needs: guard
    if: ${{ always() }}
    steps: [{run: echo plan}]
  test:
    needs: [guard, plan]
    steps: [{run: pytest -q}]
  custom-gate:
    name: Custom gate
    needs: [plan, test]
    if: ${{ always() }}
    steps:
      - run: test "${{ needs.test.result }}" = success
""")
    findings = [item for item in audit(tmp_path)["suggestions"] if item["id"] == "gate-indirect"]
    assert len(findings) == 1
    assert "gate 'Custom gate' reaches guard only through 'plan'" in findings[0]["advice"]


@pytest.mark.parametrize(
    "reporting_uses",
    [
        "gigaverse-app/ci-esta/actions/ci-observability@v1",
        "gigaverse-app/ci-esta/actions/ci-observability-enrichment@v1",
        "gigaverse-app/pytest-obligation/report@v1",
    ],
)
def test_reporting_jobs_without_explicit_gate_are_not_flagged_as_gate_indirect(tmp_path, reporting_uses):
    """Negative control: reporting jobs in a workflow without an explicit gate are never heuristic gates."""
    write(tmp_path, ".github/workflows/ci.yml", f"""
name: CI
on: [pull_request]
jobs:
  guard:
    steps: [{{run: echo guard}}]
  plan:
    needs: guard
    if: ${{{{ !cancelled() }}}}
    steps: [{{run: echo plan}}]
  test:
    needs: plan
    if: ${{{{ !cancelled() }}}}
    steps: [{{run: pytest -q}}]
  report:
    name: Publish CI report
    needs: [plan, test]
    if: ${{{{ always() && !cancelled() }}}}
    steps:
      - uses: {reporting_uses}
        env:
          TEST_RESULT: ${{{{ needs.test.result }}}}
""")
    report = audit(tmp_path)
    jobs = {job["id"]: job for job in report["workflows"][0]["jobs"]}
    assert jobs["report"]["gate_candidate"] is False
    assert "gate-indirect" not in {item["id"] for item in report["suggestions"]}


def test_local_validation_gate_and_transitive_post_gate_dependents_are_classified_cleanly(tmp_path):
    """Local ./actions/validation-gate is an explicit gate and transitive post-gate jobs are never heuristic gates."""
    write(tmp_path, ".github/workflows/ci.yml", """
name: CI
on: [pull_request]
jobs:
  guard:
    steps: [{run: echo guard}]
  plan:
    needs: guard
    if: ${{ !cancelled() }}
    steps: [{run: echo plan}]
  test:
    needs: [guard, plan]
    if: ${{ !cancelled() }}
    steps: [{run: pytest -q}]
  gate:
    name: Validation gate
    needs: [guard, plan, test]
    if: ${{ !cancelled() }}
    steps:
      - uses: ./actions/validation-gate
        with:
          needs: ${{ toJSON(needs) }}
  post-gate:
    needs: gate
    if: ${{ always() && !cancelled() }}
    steps: [{run: echo post-gate}]
  notify:
    needs: [plan, post-gate]
    if: ${{ always() && !cancelled() }}
    steps:
      - run: echo "${{ needs.plan.result }}"
""")
    report = audit(tmp_path)
    jobs = {job["id"]: job for job in report["workflows"][0]["jobs"]}
    assert jobs["gate"]["explicit_gate"] is True
    assert jobs["gate"]["gate_candidate"] is True
    assert jobs["notify"]["explicit_gate"] is False
    assert jobs["notify"]["gate_candidate"] is False
    assert "gate-indirect" not in {item["id"] for item in report["suggestions"]}


def test_adoption_excludes_cargo_doctests_from_nextest_and_unrelated_cache_from_rust_cache(tmp_path):
    write(tmp_path, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n')
    write(
        tmp_path,
        ".github/workflows/doctests.yml",
        """on: pull_request
jobs:
  doc:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/cache@v5
        with:
          path: ~/.npm
          key: npm-1
      - run: cargo test --workspace --doc
""",
    )
    ids = {item["id"] for item in audit(tmp_path)["suggestions"]}
    assert "cargo-nextest" not in ids

    write(
        tmp_path,
        ".github/workflows/nextest.yml",
        """on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/cache@v5
        with:
          path: ~/.npm
          key: npm-1
      - run: cargo nextest run --workspace
""",
    )
    ids_with_npm_cache = {item["id"] for item in audit(tmp_path)["suggestions"]}
    assert "rust-cache" in ids_with_npm_cache

    write(
        tmp_path,
        ".github/workflows/nextest.yml",
        """on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: Swatinem/rust-cache@v2
      - run: cargo nextest run --workspace
""",
    )
    ids_with_rust_cache = {item["id"] for item in audit(tmp_path)["suggestions"]}
    assert "rust-cache" not in ids_with_rust_cache


def test_adoption_recognizes_local_resolve_previous_failures_action(tmp_path):
    write(
        tmp_path,
        ".github/workflows/ci.yml",
        """on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: ./actions/resolve-previous-failures
      - run: pytest -q
""",
    )
    ids = {item["id"] for item in audit(tmp_path)["suggestions"]}
    assert "failed-first" not in ids
