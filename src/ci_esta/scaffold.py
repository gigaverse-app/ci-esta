"""Generate CI-esta workflows and copy-paste snippets (`ci-esta init` / `ci-esta add`).

Invariants enforced in this module:
- I1 (observer concurrency): Every job in generated `observe-ci.yml` that invokes
  `actions/ci-observability` shares the exact same per-job `concurrency.group` with
  `cancel-in-progress: false` (enforced by `_observer_concurrency()`), so `adoption.py`
  emits zero `sticky-concurrency` warnings.
- I2 (PR evidence marker YAML safety): Generated `evidence-reuse` YAML double-quotes
  `name: "PR evidence #${{ ... }}"` (enforced by `_render_evidence_reuse()`), so `#`
  is never parsed as a YAML comment, and defaults to per-lane `lanes-config` + `receipts`
  with narrow `global_inputs` guidance so multi-lane reuse works out of the box.
- I3 (no silent overwrite): `write_scaffold()` uses exclusive creation (`open(..., "x")`)
  unless `force=True`, refusing to clobber existing files.
- I4 (DRY checkpoint generation): `weekly-checkpoint` delegates directly to
  `ci_esta.checkpoint.workflow_document()` instead of duplicating workflow YAML.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from ci_esta.adoption import AdoptionReport, primary_workflow
from ci_esta.adoption import inspect as inspect_adoption
from ci_esta.checkpoint import Checkpoint, parse_workflows, workflow_document
from ci_esta.ci_observability.waste.code_history import GitReader
from ci_esta.resources import parse_lanes_mapping
from ci_esta.workflow_contracts import PR_EVIDENCE_STEP_TEMPLATE

OBSERVER_DEFAULT_PATH = ".github/workflows/observe-ci.yml"
CHECKPOINT_DEFAULT_PATH = ".github/workflows/weekly-checkpoint.yml"
CARGO_DEFAULT_PATH = ".github/workflows/rust-ci.yml"
RUST_TOOLCHAIN_TAG_RE = re.compile(r"^(?:stable|beta|nightly|\d+\.\d+(?:\.\d+)?)$")
# Keyed on head_branch (falling back to run id) rather than pull_requests[0].number so
# workflow_run:requested and workflow_run:completed always share one concurrency group even
# when GitHub omits workflow_run.pull_requests on completed.
OBSERVER_CONCURRENCY_GROUP = (
    "ci-esta-publish-${{ github.repository }}-"
    "${{ github.event.workflow_run.head_branch || github.event.workflow_run.id }}"
)
PR_EVIDENCE_MARKER = PR_EVIDENCE_STEP_TEMPLATE
DEFAULT_CHECKPOINT_CRON = "17 3 * * 1"
JOB_ID_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
SAFE_BARE_SCALAR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")
YAML_KEYWORDS = frozenset({"true", "false", "yes", "no", "on", "off", "null", "~"})


class Feature(StrEnum):
    OBSERVER = "observer"
    EVIDENCE_REUSE = "evidence-reuse"
    LINT_CI_CODE = "lint-ci-code"
    MEASURE_RUNNER_CPU = "measure-runner-cpu"
    WEEKLY_CHECKPOINT = "weekly-checkpoint"
    CARGO = "cargo"


class ScaffoldResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    feature: Feature
    content: str
    default_path: str | None = None
    detected_workflow: str | None = None
    detected_gate: str | None = None
    notes: list[str] = Field(default_factory=list)


def _yaml_single_quote(value: str) -> str:
    """Safely encode a scalar for YAML without breaking expressions or quotes."""
    if "\n" in value or "\r" in value:
        return json.dumps(value)
    return "'" + value.replace("'", "''") + "'"


def _yaml_display_scalar(value: str) -> str:
    """Emit a bare scalar when unambiguously plain YAML, otherwise double-quote via JSON."""
    if SAFE_BARE_SCALAR.fullmatch(value) and value.lower() not in YAML_KEYWORDS:
        return value
    return json.dumps(value)


def _detect_observer_targets(report: AdoptionReport) -> tuple[str | None, str | None]:
    flow = primary_workflow(report)
    if flow is None:
        return None, None
    workflow_name = flow.name
    if flow.gates:
        return workflow_name, flow.gates[0].name
    if len(flow.jobs) == 1:
        return workflow_name, flow.jobs[0].name
    return workflow_name, None


def _detect_lane_map(report: AdoptionReport) -> dict[str, str]:
    flow = primary_workflow(report)
    if flow is None:
        return {"tests": "Tests"}
    lanes = {job.id: job.name for job in flow.jobs if not job.gate_candidate}
    return lanes or {"tests": "Tests"}


def _detect_checkpoint_workflows(report: AdoptionReport) -> list[str]:
    non_observers = [
        Path(flow.source).name
        for flow in report.workflows
        if "workflow_run" not in flow.triggers and "schedule" not in flow.triggers
    ]
    unique = list(dict.fromkeys(non_observers))
    return unique or ["ci.yml"]


def _render_observer(
    *,
    workflow_name: str,
    gate: str | None,
    sticky: bool,
) -> str:
    """Build `.github/workflows/observe-ci.yml` with shared per-job concurrency (Invariant I1)."""
    gates_payload = [{"kind": "actions_job", "job_name": gate}] if gate else []
    gates_json = _yaml_single_quote(json.dumps(gates_payload, separators=(",", ":")))
    workflows_yaml = f"[{json.dumps(workflow_name)}]"
    pull_requests_perm = "write" if sticky else "read"
    post_sticky_str = "'true'" if sticky else "'false'"

    lines = [
        "name: CI report",
        "",
        "on:",
        "  workflow_run:",
        f"    workflows: {workflows_yaml}",
        "    types: [requested, completed]",
        "",
        "permissions:",
        "  contents: read",
        "  actions: read",
        "  checks: read",
        f"  pull-requests: {pull_requests_perm}",
        "",
        "jobs:",
    ]

    if sticky:
        lines.extend([
            "  report-start:",
            "    name: CI report start",
            "    if: ${{ github.event.action == 'requested' && "
            "github.event.workflow_run.event == 'pull_request' }}",
            "    runs-on: ubuntu-latest",
            "    timeout-minutes: 5",
            "    continue-on-error: true",
            "    concurrency:",
            f"      group: {OBSERVER_CONCURRENCY_GROUP}",
            "      cancel-in-progress: false",
            "    steps:",
            "      - uses: gigaverse-app/ci-esta/actions/ci-observability@v1",
            "        with:",
            "          github-token: ${{ github.token }}",
            "          run-id: ${{ github.event.workflow_run.id }}",
            "          run-attempt: ${{ github.event.workflow_run.run_attempt }}",
            "          commit-sha: ${{ github.event.workflow_run.head_sha }}",
            "          pull-request-number: ${{ format('{0}', github.event.workflow_run.pull_requests[0].number || '') }}",
            f"          required-gates-json: {gates_json}",
            f"          post-sticky: {post_sticky_str}",
            "          append-summary: 'false'",
            "          sticky-phase: start",
            "",
        ])

    lines.extend([
        "  report:",
        "    name: CI report",
        "    if: ${{ github.event.action == 'completed' }}",
        "    runs-on: ubuntu-latest",
        "    timeout-minutes: 5",
        "    concurrency:",
        f"      group: {OBSERVER_CONCURRENCY_GROUP}",
        "      cancel-in-progress: false",
        "    steps:",
        "      - uses: gigaverse-app/ci-esta/actions/ci-observability@v1",
        "        with:",
        "          github-token: ${{ github.token }}",
        "          run-id: ${{ github.event.workflow_run.id }}",
        "          run-attempt: ${{ github.event.workflow_run.run_attempt }}",
        "          commit-sha: ${{ github.event.workflow_run.head_sha }}",
        "          pull-request-number: ${{ format('{0}', github.event.workflow_run.pull_requests[0].number || '') }}",
        f"          required-gates-json: {gates_json}",
        "          analyze-critical-path: 'true'",
        f"          post-sticky: {post_sticky_str}",
        "      - uses: actions/upload-artifact@v7",
        "        if: ${{ always() }}",
        "        with:",
        "          name: ci-report-${{ github.event.workflow_run.id }}-${{ github.event.workflow_run.run_attempt }}",
        "          path: |",
        "            ci-observability.json",
        "            ci-observability.md",
        "            ci-observability.prom",
        "          if-no-files-found: error",
        "          retention-days: 30",
    ])
    return "\n".join(lines) + "\n"


def _render_evidence_reuse(lanes: dict[str, str]) -> str:
    """Build a YAML-safe per-lane `resolve-lane-evidence@v1` snippet (Invariant I2)."""
    lanes_json = _yaml_single_quote(json.dumps(lanes, separators=(",", ":")))
    starter_config = {
        "global_inputs": [".github/ci-lanes.json", ".github/workflows/ci.yml"],
        "lanes": {key: {"inputs": [f"path/to/{key}/**"]} for key in lanes},
    }
    config_comment_lines = [
        "# Create .github/ci-lanes.json with narrow global_inputs (avoid '.github/**' or docs/README.md):",
        *(f"#   {line}" for line in json.dumps(starter_config, indent=2).splitlines()),
        "# Before merging, verify zero hidden historical failures with:",
        "#   ci-esta replay --root . --history runs.jsonl --lanes-config .github/ci-lanes.json --strict",
    ]
    lines = [
        *config_comment_lines,
        "permissions:",
        "  actions: read",
        "  checks: read",
        "  contents: read",
        "  pull-requests: read",
        "",
        "jobs:",
        "  plan:",
        "    name: Evidence plan",
        "    runs-on: ubuntu-latest",
        "    timeout-minutes: 5",
        "    outputs:",
        "      receipts: ${{ steps.evidence.outputs.receipts || '{}' }}",
        "      reused: ${{ steps.evidence.outputs.reused || '{}' }}",
        "    steps:",
        "      - uses: actions/checkout@v7",
        "        with:",
        "          fetch-depth: 0",
        f"      - name: {json.dumps(PR_EVIDENCE_MARKER)}",
        "        if: ${{ github.event_name == 'pull_request' }}",
        "        run: 'true'",
        "      - uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1",
        "        id: evidence",
        "        with:",
        "          planner-job: Evidence plan",
        f"          lanes: {lanes_json}",
        "          lanes-config: .github/ci-lanes.json",
        "          reuse-after-merge: 'true'",
    ]
    for lane_key, lane_name in lanes.items():
        lines.extend([
            "",
            f"  {lane_key}:",
            f"    name: {_yaml_display_scalar(lane_name)}",
            "    needs: plan",
            f"    if: ${{{{ !cancelled() && (needs.plan.result != 'success' || !fromJSON(needs.plan.outputs.reused || '{{}}').{lane_key}) }}}}",
            "    runs-on: ubuntu-latest",
            "    timeout-minutes: 20",
            "    steps:",
            "      - uses: actions/checkout@v7",
            "      # Run your lane's checks here before recording the completion receipt.",
            f"      - name: ${{{{ fromJSON(needs.plan.outputs.receipts || '{{}}').{lane_key} || 'Uncached validation completed' }}}}",
            "        run: 'true'",
        ])
    return "\n".join(lines) + "\n"


def _render_lint_ci_code() -> str:
    return (
        "jobs:\n"
        "  lint-ci-code:\n"
        "    name: Lint CI code\n"
        "    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 10\n"
        "    permissions:\n"
        "      contents: read\n"
        "    steps:\n"
        "      - uses: actions/checkout@v7\n"
        "        with:\n"
        "          fetch-depth: 0\n"
        "      - name: Collect changed CI files\n"
        "        id: ci-changes\n"
        "        uses: gigaverse-app/ci-esta/actions/collect-ci-changes@v1\n"
        "        with:\n"
        "          ci-paths: .github\n"
        "      - name: Lint changed CI workflows, actions, and shell scripts\n"
        "        if: ${{ steps.ci-changes.outputs.has-files == 'true' }}\n"
        "        uses: gigaverse-app/ci-esta/actions/lint-ci-code@v1\n"
        "        with:\n"
        "          action-files: ${{ steps.ci-changes.outputs.action-files }}\n"
        "          workflow-files: ${{ steps.ci-changes.outputs.workflow-files }}\n"
        "          shell-files: ${{ steps.ci-changes.outputs.shell-files }}\n"
        "          base-sha: ${{ steps.ci-changes.outputs.base-sha }}\n"
        "          head-sha: ${{ github.sha }}\n"
    )


def _render_measure_runner_cpu() -> str:
    return (
        "# Place this first in a GitHub-hosted or Jog Linux job to measure whole-job CPU time.\n"
        "steps:\n"
        "  - name: Measure runner CPU\n"
        "    uses: gigaverse-app/ci-esta/actions/measure-runner-cpu@v1\n"
    )


def _detect_rust_toolchain(root: Path) -> str | None:
    """Read `[toolchain].channel` from `rust-toolchain.toml` (or `rust-toolchain`) when present."""
    for name in ("rust-toolchain.toml", "rust-toolchain"):
        path = root / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            parsed = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            toolchain = parsed.get("toolchain")
            if isinstance(toolchain, dict):
                channel = toolchain.get("channel")
                if isinstance(channel, str) and channel.strip():
                    return channel.strip()
        if name == "rust-toolchain":
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if line and not line.startswith("#") and "=" not in line and not line.startswith("["):
                    return line
    return None


def _render_cargo_toolchain_step(channel: str | None) -> list[str]:
    if channel is None:
        return ["      - uses: dtolnay/rust-toolchain@stable"]
    if RUST_TOOLCHAIN_TAG_RE.fullmatch(channel):
        return [f"      - uses: dtolnay/rust-toolchain@{channel}"]
    return [
        "      - uses: dtolnay/rust-toolchain@master",
        "        with:",
        f"          toolchain: {_yaml_single_quote(channel)}",
    ]


def _detect_default_branch(root: Path) -> str:
    """Detect the repository's default branch from local Git metadata, falling back to `main`."""
    try:
        reader = GitReader(root)
        branch = reader.default_branch()
        if branch:
            return branch
        if reader.tip("master") and not reader.tip("main"):
            return "master"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return "main"


def _render_cargo(*, toolchain: str | None, locked: bool, default_branch: str) -> str:
    """Build `.github/workflows/rust-ci.yml` with plan-work, scoped check/test, and validation-gate."""
    toolchain_step = _render_cargo_toolchain_step(toolchain)
    locked_flag = " --locked" if locked else ""
    branch_yaml = _yaml_display_scalar(default_branch)
    save_ref = f"refs/heads/{default_branch}".replace("'", "''")
    lines = [
        "name: Rust CI",
        "",
        "on:",
        "  pull_request:",
        "  push:",
        f"    branches: [{branch_yaml}]",
        "  workflow_dispatch:",
        "",
        "permissions:",
        "  actions: read",
        "  contents: read",
        "",
        "concurrency:",
        "  group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}",
        "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
        "",
        "jobs:",
        "  plan:",
        "    name: Evidence plan",
        "    runs-on: ubuntu-latest",
        "    timeout-minutes: 10",
        "    outputs:",
        "      lanes: ${{ steps.plan.outputs.lanes || '{}' }}",
        "      selection-base: ${{ steps.plan.outputs.selection-base || '' }}",
        "      cargo-packages: ${{ steps.plan.outputs.cargo-packages || '{}' }}",
        "    steps:",
        "      - uses: actions/checkout@v7",
        "        with:",
        "          fetch-depth: 0",
        *toolchain_step,
        "      - id: plan",
        "        uses: gigaverse-app/ci-esta/actions/plan-work@v1",
        "        with:",
        "          install-cargo-selective: 'true'",
        "",
        "  check:",
        "    name: Cargo check",
        "    needs: [plan]",
        "    if: ${{ !cancelled() && (needs.plan.result != 'success' || "
        "toJSON(fromJSON(needs.plan.outputs.lanes || '{}').check) != 'false') }}",
        "    runs-on: ubuntu-latest",
        "    timeout-minutes: 20",
        "    steps:",
        "      - uses: actions/checkout@v7",
        *toolchain_step,
        "      - uses: Swatinem/rust-cache@v2",
        "        with:",
        "          shared-key: check",
        f"          save-if: ${{{{ github.ref == '{save_ref}' }}}}",
        "      - name: Check Cargo targets",
        f"        run: cargo check --all-targets{locked_flag} "
        "${{ fromJSON(needs.plan.outputs.cargo-packages || '{}').check || '--workspace' }}",
        "",
        "  test:",
        "    name: Cargo tests",
        "    needs: [plan]",
        "    if: ${{ !cancelled() && (needs.plan.result != 'success' || "
        "toJSON(fromJSON(needs.plan.outputs.lanes || '{}').test) != 'false') }}",
        "    runs-on: ubuntu-latest",
        "    timeout-minutes: 30",
        "    steps:",
        "      - uses: actions/checkout@v7",
        "        with:",
        "          fetch-depth: 0",
        *toolchain_step,
        "      - uses: Swatinem/rust-cache@v2",
        "        with:",
        "          shared-key: test",
        f"          save-if: ${{{{ github.ref == '{save_ref}' }}}}",
        "      - id: prev",
        "        uses: gigaverse-app/ci-esta/actions/resolve-previous-failures@v1",
        "        with:",
        "          artifact-pattern: cargo-test-results-*",
        "          test-files: nextest",
        "          output: ${{ runner.temp }}/previous-failures.txt",
        "      - id: cargo",
        "        uses: gigaverse-app/ci-esta/actions/run-cargo-tests@v1",
        "        with:",
        "          base: ${{ needs.plan.outputs.selection-base }}",
        "          install-cargo-selective: 'true'",
        "          previous-failures: ${{ steps.prev.outputs.failures-file }}",
        "          doctests: 'true'",
        "      - if: ${{ always() }}",
        "        uses: actions/upload-artifact@v7",
        "        with:",
        "          name: cargo-test-results-${{ github.run_attempt }}",
        "          path: ${{ runner.temp }}/cargo-test-selection/junit-*.xml",
        "          if-no-files-found: ignore",
        "      - if: ${{ always() }}",
        "        uses: actions/upload-artifact@v7",
        "        with:",
        "          name: cargo-work-selection",
        "          path: ${{ runner.temp }}/cargo-test-selection/ci-work-selection.json",
        "          if-no-files-found: ignore",
        "",
        "  validation-gate:",
        "    name: Validation gate",
        "    needs: [plan, check, test]",
        "    if: ${{ !cancelled() }}",
        "    runs-on: ubuntu-latest",
        "    timeout-minutes: 5",
        "    steps:",
        "      - uses: gigaverse-app/ci-esta/actions/validation-gate@v1",
        "        with:",
        "          needs: ${{ toJSON(needs) }}",
        "          planner: plan",
        "          lanes: ${{ needs.plan.outputs.lanes || '{}' }}",
        "          lane-jobs: '{\"check\":[\"check\"],\"test\":[\"test\"]}'",
    ]
    return "\n".join(lines) + "\n"


def generate(
    feature: Feature,
    *,
    root: Path = Path("."),
    workflow_name: str | None = None,
    gate: str | None = None,
    sticky: bool = True,
    lanes: dict[str, str] | None = None,
    workflows: list[str] | None = None,
    cron: str = DEFAULT_CHECKPOINT_CRON,
    ref: str = "",
) -> ScaffoldResult:
    """Generate workflow YAML or a copy-paste snippet for `feature`."""
    if feature is Feature.OBSERVER:
        report = inspect_adoption(root)
        detected_workflow, detected_gate = _detect_observer_targets(report)
        resolved_workflow = workflow_name if workflow_name is not None else (detected_workflow or "CI")
        resolved_gate = gate if gate is not None else detected_gate
        notes: list[str] = []
        if resolved_gate is None:
            notes.append(
                "No aggregate gate job was detected; pass --gate 'Job Name' to enable gate latency and predictions."
            )
        content = _render_observer(workflow_name=resolved_workflow, gate=resolved_gate, sticky=sticky)
        return ScaffoldResult(
            feature=feature,
            content=content,
            default_path=OBSERVER_DEFAULT_PATH,
            detected_workflow=resolved_workflow,
            detected_gate=resolved_gate,
            notes=notes,
        )

    if feature is Feature.EVIDENCE_REUSE:
        resolved_lanes = lanes if lanes is not None else _detect_lane_map(inspect_adoption(root))
        return ScaffoldResult(
            feature=feature,
            content=_render_evidence_reuse(resolved_lanes),
            default_path=None,
            notes=[
                "Create .github/ci-lanes.json with narrow global_inputs and per-lane inputs, then verify with "
                "`ci-esta replay --root . --history runs.jsonl --lanes-config .github/ci-lanes.json --strict` "
                "and `ci-esta check-repo --root . --strict`."
            ],
        )

    if feature is Feature.LINT_CI_CODE:
        return ScaffoldResult(feature=feature, content=_render_lint_ci_code(), default_path=None)

    if feature is Feature.MEASURE_RUNNER_CPU:
        return ScaffoldResult(feature=feature, content=_render_measure_runner_cpu(), default_path=None)

    if feature is Feature.WEEKLY_CHECKPOINT:
        target_workflows = workflows if workflows is not None else _detect_checkpoint_workflows(inspect_adoption(root))
        # Invariant I4: delegate directly to checkpoint.workflow_document().
        config = Checkpoint(workflows=target_workflows, ref=ref)
        content = yaml.safe_dump(workflow_document(config, cron), sort_keys=False)
        return ScaffoldResult(
            feature=feature,
            content=content,
            default_path=CHECKPOINT_DEFAULT_PATH,
        )

    if feature is Feature.CARGO:
        toolchain = _detect_rust_toolchain(root)
        locked = (root / "Cargo.lock").is_file()
        default_branch = ref.strip() or _detect_default_branch(root)
        notes = (
            [f"Detected Rust toolchain '{toolchain}' from rust-toolchain configuration."]
            if toolchain is not None
            else ["No rust-toolchain.toml detected; defaulting to dtolnay/rust-toolchain@stable."]
        )
        if not locked:
            notes.append("No Cargo.lock found at repository root; omitted --locked from cargo check.")
        return ScaffoldResult(
            feature=feature,
            content=_render_cargo(toolchain=toolchain, locked=locked, default_branch=default_branch),
            default_path=CARGO_DEFAULT_PATH,
            notes=notes,
        )

    raise ValueError(f"Unsupported feature: {feature}")


def write_scaffold(
    result: ScaffoldResult,
    *,
    root: Path = Path("."),
    output: Path | None = None,
    force: bool = False,
) -> Path:
    """Write a scaffolded file to disk, refusing to overwrite existing files without `force` (Invariant I3)."""
    if output is not None:
        target = output
    elif result.default_path is not None:
        target = root / result.default_path
    else:
        raise ValueError(
            f"Feature '{result.feature.value}' is a workflow snippet with no default file path; "
            "omit --write to print to stdout or pass --output PATH."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = "w" if force else "x"
    try:
        with target.open(mode, encoding="utf-8") as stream:
            stream.write(result.content)
    except FileExistsError as error:
        raise FileExistsError(
            f"{target} already exists; pass --force to overwrite it."
        ) from error
    return target


def build_parser(*, prog: str = "ci-esta init", require_feature: bool = False) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Generate CI-esta workflows and copy-paste snippets. Prints to stdout by default; "
            "pass --write or --output PATH to write a file (refuses to overwrite without --force)."
        ),
    )
    choices = [feature.value for feature in Feature]
    if require_feature:
        parser.add_argument("feature", choices=choices, help="CI-esta feature to scaffold")
    else:
        parser.add_argument(
            "feature",
            nargs="?",
            default=Feature.OBSERVER.value,
            choices=choices,
            help="CI-esta feature to scaffold (default: observer)",
        )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root used for auto-detection and --write")
    parser.add_argument("--workflow-name", default=None, help="Observed workflow name (observer; auto-detected when omitted)")
    parser.add_argument("--gate", default=None, help="Exact required gate job name (observer; auto-detected when omitted)")
    parser.add_argument(
        "--sticky",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Post/update PR sticky comments in observer workflow (default: --sticky, i.e. post-sticky: 'true')",
    )
    parser.add_argument(
        "--lanes",
        default=None,
        help="JSON object mapping lane keys to exact job names (evidence-reuse; auto-detected when omitted)",
    )
    parser.add_argument(
        "--workflows",
        default=None,
        help="Target workflow filenames as JSON array or comma-separated list (weekly-checkpoint)",
    )
    parser.add_argument("--cron", default=DEFAULT_CHECKPOINT_CRON, help="Schedule cron expression (weekly-checkpoint)")
    parser.add_argument("--ref", default="", help="Target branch or ref (weekly-checkpoint)")
    parser.add_argument("--write", action="store_true", help="Write the generated workflow to its default path under --root")
    parser.add_argument("--output", type=Path, default=None, help="Write the generated output to this explicit path")
    parser.add_argument("--dry-run", action="store_true", help="Print to stdout without writing any files (default)")
    parser.add_argument("--force", action="store_true", help="Overwrite an existing output file")
    return parser


def main(argv: list[str] | None = None, *, prog: str = "ci-esta init", require_feature: bool = False) -> int:
    args = build_parser(prog=prog, require_feature=require_feature).parse_args(argv)
    try:
        parsed_lanes = parse_lanes_mapping(args.lanes, key_pattern=JOB_ID_PATTERN) if args.lanes is not None else None
        parsed_workflows = parse_workflows(args.workflows) if args.workflows is not None else None
        result = generate(
            Feature(args.feature),
            root=args.root,
            workflow_name=args.workflow_name,
            gate=args.gate,
            sticky=args.sticky,
            lanes=parsed_lanes,
            workflows=parsed_workflows,
            cron=args.cron,
            ref=args.ref,
        )
        should_write = (args.write or args.output is not None) and not args.dry_run
        if should_write:
            written = write_scaffold(result, root=args.root, output=args.output, force=args.force)
            print(f"Wrote {written}")
            for note in result.notes:
                print(f"Note: {note}", file=sys.stderr)
            return 0
    except (FileExistsError, OSError, ValueError) as error:
        print(f"{prog}: {error}", file=sys.stderr)
        return 2

    print(result.content, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
