"""Read-only, advisory inventory of checked-in CI adoption.

This inventories literal wiring, not execution or correctness. Remote reusable
workflows and arbitrary scripts are opaque; successful adoption needs real runs.
The output names what it found (workflows, gate candidates, matrices, pinning) so
the next step is a concrete measurement, not a generic suggestion.
"""
from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ci_esta.ci_observability.providers.jog_catalog import JOG_RATES
from ci_esta.workflow_graph import matrix_combinations, prerequisites

Scalar = str | bool | int | float | None
GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/tutorials/adoption-checklist/"
PACKING_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/pack-matrix-jobs/"
GATE_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/selected-gates/"
FAILED_FIRST_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/failed-first/"
JOG_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/jog/"
JOG_EXPR_LABEL = re.compile(r"""['"](jog(?:-max)?(?:-(?:2|4|8|16|32)vcpu)?)['"]""")
JOG_AUTO_PACKAGE_CACHE_PATHS = frozenset({
    "~/.npm",
    "$home/.npm",
    "~/.cache/pip",
    "$home/.cache/pip",
    "~/.cargo/registry",
    "$home/.cargo/registry",
    "~/.cargo/git",
    "$home/.cargo/git",
    "~/.hex",
    "$home/.hex",
    "/var/cache/apt",
})
CUSTOM_REGISTRY_ENV = frozenset({
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "NPM_CONFIG_REGISTRY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "SCCACHE_DIR",
})
PYTHON_TESTS = re.compile(r"\b(pytest|tox|nox)(?:\s|$)")
BUN_TESTS = re.compile(r"\bbun\s+test\b")
# Words a shell or a wrapper program puts in front of the command it runs, as in `if ! nice lake build`.
COMMAND_PREFIXES = frozenset({"!", "{", "if", "then", "elif", "else", "while", "until", "do",
                              "time", "exec", "command", "env", "nice", "nohup", "sudo", "timeout"})
# What may follow such a word before the command: its options, `NAME=value`, and a priority or duration.
PREFIX_ARGUMENT = re.compile(r"-.*|\w+=.*|\d+[smhd]?")
SHELLS = frozenset({"bash", "sh", "dash", "zsh"})
# Lake options that take their value as the next word, as in `lake -d proof build`.
LAKE_VALUE_OPTIONS = frozenset({"-d", "--dir", "-f", "--file", "-K", "--packages", "--log-level", "--fail-level"})
# The Lean community's standard action, which GitHub resolves whatever the letter case.
LEAN_ACTION = "leanprover/lean-action"
BUN_RUNNER = "gigaverse-app/ci-esta/actions/run-bun-tests"
# Jobs that still run after a failed prerequisite; a gate reached only through one can miss that failure.
RUNS_AFTER_FAILURE = re.compile(r"always\(\)|!\s*cancelled\(\)|failure\(\)")
GATE_ACTIONS = ("re-actors/alls-green", "gigaverse-app/ci-esta/actions/validation-gate")
#: An expression that reads prerequisites' outcomes: what makes a job a gate rather than ordered work.
JUDGES_RESULTS = re.compile(r"needs\.(?:\*|[\w-]+)\.result|toJSON\(\s*needs\s*\)")
# Planners whose output decides which entries share a runner; a matrix read from one is already packed.
PACKING_ACTIONS = ("gigaverse-app/ci-esta/actions/plan-runner-pools", "gigaverse-app/ci-esta/actions/plan-pytest-shards")
SHA_REF = re.compile(r"@[0-9a-f]{40}$")


class _Step(BaseModel):
    name: str = ""
    uses: str = ""
    run: str = ""
    inputs: dict[str, Scalar] = Field(default_factory=dict, alias="with")
    env: dict[str, Scalar] = Field(default_factory=dict)


class _Strategy(BaseModel):
    matrix: dict[str, object] | str | None = None


class _Job(_Step):
    name: str = ""
    runs_on: Scalar | list[Scalar] | dict[str, Scalar] = Field(default=None, alias="runs-on")
    needs: list[str] | str = Field(default_factory=list)
    condition: Scalar = Field(default=None, alias="if")
    strategy: _Strategy | None = None
    steps: list[_Step] = Field(default_factory=list)


class _Runs(BaseModel):
    steps: list[_Step] = Field(default_factory=list)


class _Source(BaseModel):
    name: str = ""
    jobs: dict[str, _Job] = Field(default_factory=dict)
    runs: _Runs = Field(default_factory=_Runs)


class ActionUse(BaseModel):
    """Public inventory exposes only adoption knobs, never arbitrary action inputs."""
    source: str
    uses: str
    inputs: dict[str, Scalar] = Field(default_factory=dict)


class Suggestion(BaseModel):
    id: str
    advice: str
    evidence: list[str]
    guide: str = GUIDE


class JobSummary(BaseModel):
    id: str
    #: The check name GitHub shows, which `--gate` and `required-gates-json` take.
    name: str
    needs: list[str] = Field(default_factory=list)
    #: Concrete matrix combinations, or None when the matrix is computed at run time.
    matrix_size: int | None = None
    matrix: bool = False
    test_commands: list[str] = Field(default_factory=list)
    #: The job whose plan-runner-pools or plan-pytest-shards output builds this job's matrix, if any.
    packed_by: str | None = None
    #: `if: always()`, `!cancelled()` or `failure()`: the job runs, and can succeed, after a prerequisite failed.
    runs_after_failure: bool = False
    gate_candidate: bool = False
    #: Its steps read prerequisites' results; adding a job to `needs` is what a gap fix needs then.
    judges_results: bool = False
    #: Official Jog runner labels referenced by this job's runs-on.
    jog_runners: list[str] = Field(default_factory=list)


class WorkflowSummary(BaseModel):
    source: str
    name: str
    triggers: list[str] = Field(default_factory=list)
    jobs: list[JobSummary] = Field(default_factory=list)
    #: Job IDs neither the gate nor anything it needs depends on: a failure there cannot fail the gate.
    outside_gate: list[str] = Field(default_factory=list)

    @property
    def gates(self) -> list[JobSummary]:
        return [job for job in self.jobs if job.gate_candidate]

    @property
    def runs_tests(self) -> bool:
        return any(job.test_commands for job in self.jobs)


NO_RETENTION = "no shared history-key found"
# The rendered line explains the term: the inventory is often the first CI-esta output a reader sees.
RETENTION_HELP = (
    "a history-key keeps learned test timings across runs for timing-balanced pytest shards;"
    " nothing else needs one"
)


REVIEWED_FILE = ".github/ci-esta-reviewed.yaml"


class ReviewedDecision(BaseModel):
    """A suggestion the repository reviewed and decided against, with the reason a reader needs."""

    model_config = ConfigDict(extra="forbid")
    suggestion: str = Field(min_length=1)
    evidence: str = Field(min_length=1)
    #: Text the advice must contain, to pin one finding (a gate's name) among several in one file.
    match: str = ""
    reason: str = Field(min_length=1)

    def covers(self, item: "Suggestion") -> bool:
        return item.id == self.suggestion and self.evidence in item.evidence and self.match in item.advice


class ReviewedFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewed: list[ReviewedDecision] = Field(min_length=1)


class Reviewed(BaseModel):
    """A current finding and the recorded decision that covers it."""

    suggestion: Suggestion
    decision: ReviewedDecision


class AdoptionReport(BaseModel):
    files: list[str] = Field(default_factory=list)
    actions: list[ActionUse] = Field(default_factory=list)
    workflows: list[WorkflowSummary] = Field(default_factory=list)
    suggestions: list[Suggestion] = Field(default_factory=list)
    #: Suggestions the repository's REVIEWED_FILE records as decided, with its reasons.
    reviewed: list[Reviewed] = Field(default_factory=list)
    #: Recorded decisions no current suggestion matches: the finding is gone, so delete them.
    stale_reviews: list[ReviewedDecision] = Field(default_factory=list)
    retention: str = NO_RETENTION
    pinning: str = "no external actions found"
    project_files: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


def _shell_commands(script: str) -> Iterator[list[str]]:
    """Each simple command of a shell script as its words, with quotes resolved and comments dropped."""
    pending = ""
    # A backslash before a line end continues the command on the next line.
    for line in script.replace("\\\n", "").splitlines():
        lexer = shlex.shlex(pending + line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            # A quotation still open at the line end runs on, so read it together with the next line.
            pending += line + "\n"
            continue
        pending = ""
        words: list[str] = []
        for token in [*tokens, ";"]:
            if not token.strip(lexer.punctuation_chars):
                if words:
                    yield words
                words = []
            else:
                words.append(token)


def _runs_lake_build(script: str) -> bool:
    """Whether a shell script runs `lake build`, rather than naming it in an argument, a string or a comment."""
    for words in _shell_commands(script):
        while words:
            if words[0] in COMMAND_PREFIXES:
                words = words[1:]
                while words and PREFIX_ARGUMENT.fullmatch(words[0]):
                    words = words[1:]
            elif re.fullmatch(r"\w+=.*", words[0]):
                words = words[1:]
            elif words[:2] == ["elan", "run"]:
                words = words[2:]  # `elan run [options] <toolchain> <command>`
                while words and words[0].startswith("-"):
                    words = words[1:]
                words = words[1:]
            else:
                break
        if not words:
            continue
        program, arguments = PurePosixPath(words[0]).name, words[1:]
        if program in SHELLS:
            # `bash -c '<script>'`, also spelled `-ec` or after other options.
            inline = next((position for position, word in enumerate(arguments)
                           if re.fullmatch(r"-[a-z]*c", word)), None)
            if inline is not None and _runs_lake_build(" ".join(arguments[inline + 1:inline + 2])):
                return True
        elif program == "lake":
            while arguments and arguments[0].startswith("-"):
                arguments = arguments[2 if arguments[0] in LAKE_VALUE_OPTIONS else 1:]
            if arguments[:1] == ["build"]:
                return True
    return False


def _lean_action_builds(step: _Step) -> bool:
    """lean-action runs `lake build` when `build` is true, or when `auto-config` is on and `build` is not false."""
    if step.uses.split("@", 1)[0].lower() != LEAN_ACTION:
        return False
    build, auto_config = (str(step.inputs.get(name, default)).lower()
                          for name, default in (("build", "default"), ("auto-config", "true")))
    return build == "true" or (auto_config == "true" and build != "false")


def _triggers(raw: dict) -> list[str]:
    # YAML 1.1 reads the bare key `on` as boolean true.
    events = raw.get("on", raw.get(True))
    if isinstance(events, str):
        return [events]
    return [str(event) for event in events] if isinstance(events, (list, dict)) else []


def _matrix_size(matrix: dict[str, object] | str | None) -> int | None:
    combinations = matrix_combinations(matrix)
    return len(combinations) if combinations is not None else None


def _job_jog_labels(runs_on: Scalar | list[Scalar] | dict[str, Scalar]) -> tuple[list[str], bool]:
    """Return (jog_labels, has_multiple_labels_with_jog) for a job's runs-on field."""
    if isinstance(runs_on, str):
        stripped = runs_on.strip()
        if stripped in JOG_RATES:
            return [stripped], False
        found = sorted({match for match in JOG_EXPR_LABEL.findall(stripped) if match in JOG_RATES})
        return found, False
    if isinstance(runs_on, list):
        literals = [item.strip() for item in runs_on if isinstance(item, str)]
        found = sorted({item for item in literals if item in JOG_RATES})
        return found, bool(found) and len(runs_on) > 1
    return [], False


def _jog_job_findings(source: str, job_id: str, job: _Job, jog_labels: list[str], multi_label: bool) -> list[Suggestion]:
    if not jog_labels:
        return []
    findings: list[Suggestion] = []
    if multi_label:
        findings.append(Suggestion(
            id="jog-single-label",
            advice=(f"{source}: '{job_id}' combines a Jog label ({', '.join(jog_labels)}) with other runs-on labels. "
                    "Jog requires exactly one Jog label per job (for example `runs-on: jog`); extra labels such as "
                    "`self-hosted` leave the job queued."),
            evidence=[source],
            guide=JOG_GUIDE,
        ))

    buildx_steps = [step for step in job.steps if step.uses.split("@", 1)[0] == "docker/setup-buildx-action"]
    bypass_auto_docker = False
    has_container_driver = False
    for step in buildx_steps:
        driver = str(step.inputs.get("driver", "")).strip()
        driver_opts = str(step.inputs.get("driver-opts", ""))
        pinned_version = str(step.inputs.get("version", "")).strip()
        if driver in {"remote", "kubernetes"} or "image=" in driver_opts or pinned_version:
            bypass_auto_docker = True
        if driver == "docker-container" and "image=" not in driver_opts:
            has_container_driver = True

    docker_builds = [
        step for step in job.steps
        if step.uses.split("@", 1)[0] in {"docker/build-push-action", "docker/bake-action"}
    ]
    needs_multiplatform = any(
        "," in str(step.inputs.get("platforms", ""))
        or any(arch in str(step.inputs.get("platforms", "")).lower() for arch in ("arm64", "arm/", "386", "ppc64", "s390x"))
        for step in docker_builds
    )
    if has_container_driver and not needs_multiplatform and not bypass_auto_docker:
        findings.append(Suggestion(
            id="jog-docker-container-driver",
            advice=(f"{source}: '{job_id}' runs on Jog and configures docker/setup-buildx-action with "
                    "`driver: docker-container` without multi-platform builds. Keep the default Docker driver so "
                    "Jog's automatic Docker BuildKit layer cache applies directly."),
            evidence=[source],
            guide=JOG_GUIDE,
        ))
    if not bypass_auto_docker and any(
        "type=gha" in str(step.inputs.get("cache-from", "")) or "type=gha" in str(step.inputs.get("cache-to", ""))
        for step in docker_builds
    ):
        findings.append(Suggestion(
            id="jog-docker-gha-cache",
            advice=(f"{source}: '{job_id}' runs on Jog and sets `type=gha` Docker cache on a default builder. "
                    "Jog caches Docker BuildKit layers automatically; remove `cache-from: type=gha` and "
                    "`cache-to: type=gha` to avoid duplicate layer uploads and fallback lookups."),
            evidence=[source],
            guide=JOG_GUIDE,
        ))

    job_env_keys = set(job.env)
    for step in job.steps:
        action_name = step.uses.split("@", 1)[0]
        if action_name not in {"actions/cache", "actions/cache/restore"}:
            continue
        if (job_env_keys | set(step.env)) & CUSTOM_REGISTRY_ENV:
            continue
        raw_path = str(step.inputs.get("path", ""))
        paths = [
            line.strip().rstrip("/").lower()
            for line in raw_path.splitlines()
            if line.strip() and not line.strip().startswith("!")
        ]
        if paths and all(path in JOG_AUTO_PACKAGE_CACHE_PATHS for path in paths):
            findings.append(Suggestion(
                id="jog-redundant-package-cache",
                advice=(f"{source}: '{job_id}' manually caches global package download paths ({', '.join(paths)}) "
                        "on a Jog runner. Jog accelerates public npm/pip/Cargo/Hex/apt downloads automatically; "
                        "keep manual caches focused on project build outputs or validated virtualenvs."),
                evidence=[source],
                guide=JOG_GUIDE,
            ))
            break
    return findings


def _summarize(source: str, parsed: _Source, raw: dict) -> tuple[WorkflowSummary, list[Suggestion]]:
    jobs = []
    jog_findings: list[Suggestion] = []
    planners = {job_id for job_id, job in parsed.jobs.items()
                if any(step.uses.startswith(PACKING_ACTIONS) for step in job.steps)}
    for job_id, job in parsed.jobs.items():
        needs = [job.needs] if isinstance(job.needs, str) else list(job.needs)
        commands = [command for step in job.steps if step.run for command in PYTHON_TESTS.findall(step.run)]
        commands += ["bun test" for step in job.steps
                     if BUN_TESTS.search(step.run) or step.uses.split("@", 1)[0] == BUN_RUNNER]
        commands += ["lake build" for step in job.steps if _runs_lake_build(step.run) or _lean_action_builds(step)]
        aggregates = any(step.uses.startswith(GATE_ACTIONS) for step in job.steps)
        after_failure = bool(RUNS_AFTER_FAILURE.search(str(job.condition or "")))
        # A reusable-workflow call does work of its own; `always()` there orders it (one device, one tunnel),
        # it does not aggregate.
        reusable_call = bool(job.uses) and not job.steps
        # Steps, not `if`: a condition that reads results decides whether the job runs, not its verdict.
        expressions = [text for step in job.steps
                       for text in (step.run, *map(str, step.env.values()), *map(str, step.inputs.values()))]
        matrix = job.strategy.matrix if job.strategy else None
        packed_by = next((need for need in needs if need in planners
                          and re.search(rf"needs\.{re.escape(need)}\.outputs\.", str(matrix))), None)
        jog_labels, multi_label = _job_jog_labels(job.runs_on)
        jog_findings.extend(_jog_job_findings(source, job_id, job, jog_labels, multi_label))
        jobs.append(JobSummary(
            id=job_id, name=job.name or job_id, needs=needs, matrix=matrix is not None, packed_by=packed_by,
            matrix_size=_matrix_size(matrix), test_commands=sorted(set(commands)), runs_after_failure=after_failure,
            gate_candidate=aggregates or (after_failure and len(needs) >= 2 and not reusable_call and not commands),
            judges_results=aggregates or any(JUDGES_RESULTS.search(text) for text in expressions),
            jog_runners=jog_labels,
        ))
    summary = WorkflowSummary(source=source, name=parsed.name or source, triggers=_triggers(raw), jobs=jobs)
    if summary.gates:
        reached = prerequisites({job.id: job.needs for job in jobs}, [gate.id for gate in summary.gates])
        summary.outside_gate = [job.id for job in jobs if job.id not in reached]
    return summary, jog_findings


def _inventory(root: Path) -> tuple[AdoptionReport, list[tuple[str, str]], list[tuple[str, str]], list[Suggestion]]:
    root = root.resolve()
    report = AdoptionReport()
    commands: list[tuple[str, str]] = []
    # Top-level job step names only: the jobs API, which evidence reuse reads, does not expose composite steps.
    job_steps: list[tuple[str, str]] = []
    jog_findings: list[Suggestion] = []
    visited: set[Path] = set()

    def visit(path: Path, workflow: bool) -> None:
        path = path.resolve()
        if not path.is_relative_to(root):
            report.limitations.append("Local reference outside the repository was not followed")
            return
        if path in visited:
            return
        visited.add(path)
        source = path.relative_to(root).as_posix()
        report.files.append(source)
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            parsed = _Source.model_validate(raw)
        except (OSError, ValueError, yaml.YAMLError, ValidationError):
            report.limitations.append(f"Could not inspect {source}; review it manually")
            return
        if workflow:
            summary, findings = _summarize(source, parsed, raw)
            report.workflows.append(summary)
            jog_findings.extend(findings)
        steps = [*parsed.runs.steps]
        for job in parsed.jobs.values():
            steps.extend([job, *job.steps])
            job_steps.extend((source, step.name) for step in job.steps if step.name)
        for step in steps:
            if step.run:
                commands.append((source, step.run))
            if not step.uses:
                continue
            report.actions.append(ActionUse(source=source, uses=step.uses, inputs={
                name: value for name, value in step.inputs.items()
                if name in {"full", "config", "history-key", "durations", "reuse-after-merge", "reuse-version-only-release", "timing-history",
                            "previous-failures"}
            }))
            if step.uses.startswith(("./", "$/")):
                local = root / step.uses[2:]
                if local.suffix not in {".yml", ".yaml"}:
                    local = local / ("action.yaml" if (local / "action.yaml").is_file() else "action.yml")
                visit(local, workflow=local.parent == root / ".github/workflows")
            elif "/.github/workflows/" in step.uses and not step.uses.startswith("gigaverse-app/ci-esta/"):
                report.limitations.append(f"Remote workflow not expanded: {step.uses}")

    workflows = root / ".github/workflows"
    for path in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        visit(path, workflow=True)
    if not report.files:
        report.limitations.append("No .github/workflows/*.yml or *.yaml files found")
    report.project_files = [
        name for name in ("uv.lock", "tox.ini", "noxfile.py", "pyproject.toml", "package.json", "bun.lock")
        if (root / name).is_file()
    ]
    return report, commands, job_steps, jog_findings


def _pinning(actions: list[ActionUse], enforcers: list[str]) -> str:
    external = [item.uses for item in actions if not item.uses.startswith(("./", "$/", "docker://"))]
    if not external:
        return "no external actions found; use `@v1` for CI-esta actions"
    pinned = sum(bool(SHA_REF.search(uses)) for uses in external)
    # Tags are the default so releases reach adopters; a SHA pin is needed only where tooling rejects tags.
    sha_pin = ("pin CI-esta actions as `OWNER/REPO@<sha> # vX.Y.Z` "
               "(sha from `gh api repos/OWNER/REPO/commits/TAG --jq .sha`)")
    if enforcers:
        policy = f"{', '.join(enforcers)} runs zizmor, which rejects tag references by default: {sha_pin}"
    else:
        policy = (f"use `@v1` for CI-esta actions unless the repository's CI rejects tags; then {sha_pin}. "
                  "Copy existing references for third-party actions")
    if pinned == len(external):
        return f"all {pinned} external references are commit SHAs; {policy}"
    if pinned:
        return f"{pinned} of {len(external)} external references are commit SHAs; {policy}"
    return f"{len(external)} external references use tags; use `@v1` for CI-esta actions"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _next_steps(report: AdoptionReport) -> list[str]:
    candidates = [flow for flow in report.workflows if "pull_request" in flow.triggers and flow.runs_tests] or [
        flow for flow in report.workflows if flow.runs_tests]
    steps = ["Confirm the required checks: `gh api repos/OWNER/REPO/rules/branches/DEFAULT --jq "
             "'.[] | select(.type == \"required_status_checks\")'` (rulesets) or "
             "`gh api repos/OWNER/REPO/branches/DEFAULT/protection/required_status_checks --jq .contexts`."]
    if not candidates:
        steps.append("No workflow runs pytest, tox, nox, bun test or lake build; measure your main workflow's latest run.")
        return steps
    flow = max(candidates, key=lambda item: (bool(item.gates), len(item.jobs)))
    gate = f" --gate '{flow.gates[0].name}'" if flow.gates else ""
    steps.append(
        f"Measure the latest successful run of {flow.source} (export GH_TOKEN=\"$(gh auth token)\"): "
        f"`gh run list --repo OWNER/REPO --workflow {Path(flow.source).name} --status success --limit 1 "
        f"--json databaseId --jq '.[0].databaseId'`, then "
        f"`ci-esta report --repository OWNER/REPO --run-id RUN_ID{gate} --critical-path --output-dir ci-esta-report`."
    )
    if not flow.gates:
        steps.append(f"{flow.source} has no aggregate job; name the required job with --gate, or add a "
                     "validation gate before optimizing so skipped or failed work cannot pass.")
    if any(job.jog_runners for wf in report.workflows for job in wf.jobs):
        steps.append("Jog runners detected: set `JOG_TOKEN` (read-only advice PAT) for per-job CPU/memory/disk/I/O "
                     "telemetry in reports, or run `ci-esta jog advice --repository OWNER/REPO` for 30-day right-sizing.")
    return steps


def inspect(root: Path, *, ignore: set[str] | None = None) -> AdoptionReport:
    report, commands, job_steps, jog_findings = _inventory(root)

    def uses(*names: str) -> list[ActionUse]:
        return [item for item in report.actions if item.uses.split("@", 1)[0] in names]

    def ci(*names: str) -> list[ActionUse]:
        return uses(*(f"gigaverse-app/ci-esta/actions/{name}" for name in names))

    def advise(id: str, advice: str, sources: list[str], guide: str = GUIDE) -> None:
        if id not in (ignore or set()):
            report.suggestions.append(Suggestion(id=id, advice=advice, evidence=sorted(set(sources)), guide=guide))

    for finding in jog_findings:
        if finding.id not in (ignore or set()):
            report.suggestions.append(finding)

    file_selectors = uses("gigaverse-app/pytest-selective", "gigaverse-app/pytest-selective/actions/test-impact",
                          "gigaverse-app/ci-esta/actions/test-impact")
    selectors = [*file_selectors, *uses("gigaverse-app/pytest-selective/actions/plan-lanes")]
    copied = [item.source for item in [*selectors, *ci("run-bun-tests")] if "github." in str(item.inputs.get("full", ""))]
    if copied:
        advise("checkpoint-policy", "Review the copied full-run policy. Prefer the selector's auto default when equivalent; preserve coverage or manual-experiment overrides.", copied)
    python = [path for path, command in commands if PYTHON_TESTS.search(command)]
    bun = [path for path, command in commands if BUN_TESTS.search(command)]
    # plan-work is CI-esta's own lane selector, with the same `lanes` output as plan-lanes. It selects the
    # jobs of the workflow that calls it, so the pytest runs of other workflows are still unselected.
    planned = {item.source for item in ci("plan-work")}
    unselected = [path for path in python if path not in planned]
    if unselected and not selectors:
        advise("python-selection", "No shared Python selector call found. Consider file selection before collection or whole-lane selection before provisioning services; inspect existing scripts first. Measure first: selection pays only when tests, not setup, dominate the critical path.", unselected)
    runners = [path for path, command in commands if PYTHON_TESTS.search(command) or BUN_TESTS.search(command)]
    bun_runs = ci("run-bun-tests")
    if runners or bun_runs:
        recheck = ci("resolve-previous-failures", "pytest-failure-canary")
        unfed = [item.source for item in bun_runs if not item.inputs.get("previous-failures")]
        if not recheck or unfed:
            advise("failed-first", "Re-run what failed last time first: resolve-previous-failures reads the "
                   "previous failed run's JUnit, and run-bun-tests `previous-failures` (or the pytest canary) "
                   "re-checks those files before everything else, even when the next push does not reach them. "
                   "A still-red PR answers in one small batch instead of a full run. To opt out, record the "
                   "decision in .github/ci-esta-reviewed.yaml.",
                   unfed or [item.source for item in bun_runs] or runners, FAILED_FIRST_GUIDE)
    if bun and not ci("run-bun-tests", "report-bun-tests"):
        advise("bun-reporting", "Consider run-bun-tests for selection and evidence, or report-bun-tests around an existing executor. Keep the project's Bun runner and policy.", bun)
    for flow in report.workflows:
        by_id = {job.id: job for job in flow.jobs}
        # A gate that judges through artifacts or reports cannot be fixed by `needs`; only result readers can.
        for gate in (gate for gate in flow.gates if gate.judges_results):
            for need in gate.needs:
                prerequisite = by_id.get(need)
                if prerequisite is None or not prerequisite.runs_after_failure:
                    continue
                hidden = [job for job in prerequisite.needs if job not in gate.needs]
                if hidden:
                    advise("gate-indirect", f"{flow.source}: gate '{gate.name}' reaches {', '.join(hidden)} only through "
                           f"'{need}', which runs after failures; a failure in {', '.join(hidden)} may leave the gate "
                           f"green. Add {', '.join(hidden)} to the gate's needs and prove it with a failing probe.",
                           [flow.source], GATE_GUIDE)
        for job in flow.jobs:
            if (job.test_commands and job.matrix and not job.packed_by
                    and (job.matrix_size is None or job.matrix_size >= 3)):
                size = "a run-time matrix" if job.matrix_size is None else f"{job.matrix_size} matrix jobs"
                advise("matrix-setup", f"{flow.source}: '{job.id}' runs {', '.join(job.test_commands)} in {size}. "
                       "If the report shows per-job setup comparable to test time, pack several matrix entries per "
                       "runner with plan-runner-pools.", [flow.source], PACKING_GUIDE)
    if report.files and not (ci("ci-observability") or uses("gigaverse-app/ci-esta/.github/workflows/report.yml")):
        observed = [flow.source for flow in report.workflows if flow.runs_tests] or report.files[:1]
        advise("reporting", "No completed-run reporter found. Measure with `ci-esta report` first (see next steps); "
               "add the observer workflow once the change can merge to the default branch.", observed)
    evidence = ci("resolve-lane-evidence")
    # A called workflow names its step after the receipt the caller passes in, as `inputs.<name>receipt`.
    if evidence and not any(re.search(r"(?:outputs|inputs)\.[a-z0-9_-]*receipt(?![a-z0-9_-])", name)
                            for _, name in job_steps):
        advise("reuse-receipt", "resolve-lane-evidence is wired, but no job step is named after its receipt output. Without a final successful step named with the receipt, no run can ever be reused.", [item.source for item in evidence])
    after_merge = [item for item in evidence if str(item.inputs.get("reuse-after-merge", "")).lower() == "true"]
    marker = re.compile(r"PR evidence #\$\{\{\s*github\.event\.pull_request\.number\s*\}\}")
    if after_merge and not any(marker.search(name) for _, name in job_steps):
        advise("reuse-ownership-marker", "Reuse after a merge is enabled, but no top-level job step is named 'PR evidence #<number> head <sha>'. GitHub often omits a run's pull request, and without the marker the push after a merge rejects every PR run and reruns all lanes.", [item.source for item in after_merge])
    version_only = [item for item in evidence if str(item.inputs.get("reuse-version-only-release", "")).lower() == "true"]
    releasers = {item.source for item in uses("googleapis/release-please-action")}
    on_push = sorted(flow.source for flow in report.workflows
                     if flow.source in releasers and "push" in flow.triggers and "workflow_run" not in flow.triggers)
    if version_only and on_push:
        advise("release-refresh-timing", "Version-only release reuse is enabled, but Release Please refreshes the release PR on push. The release PR's CI then starts while main's CI on the same code is still running, finds no receipt and reruns every lane. Run Release Please from workflow_run after main's CI succeeds.", [*on_push, *(item.source for item in version_only)])
    learned = ci("learn-test-timings")
    restored = ci("restore-test-timings")
    if learned and not restored and (ci("plan-pytest-shards", "plan-runner-pools") or file_selectors):
        advise("timing-feedback", "Timing collection and file planning are present, but no shared restore was found. Inspect existing caches. Opt into retained history only for compatible complete-file observations, then restore before planning.", [item.source for item in learned])
    writers = [item for item in learned if item.inputs.get("history-key")]
    promoters = ci("promote-merged-pr-timings")
    if writers and not promoters and not restored:
        advise("merged-pr-timing-promotion", "Restore the same history key before planning. With current CI-esta installed in the pytest environment, existing learn/restore actions automatically use execution-stamped reports from final green merged PR producers. No collector workflow is needed for this default path. Keep scheduled full validation for unobserved files.", [item.source for item in writers])
    writers = [*writers, *(item for item in promoters if item.inputs.get("history-key"))]
    readers = [item for item in restored if item.inputs.get("history-key")]
    if writers or readers:
        report.retention = "configured; verify lane keys and trusted writers"
    if writers and not readers:
        advise("history-restore", "History learning is configured without a shared reader. Restore the same lane key before planning, or document the external consumer. Retention stays opt-in.", [item.source for item in writers])
    if readers and not writers:
        advise("history-writer", "History restore is configured without a shared writer. Verify a trusted producer exists for this lane; a read-only consumer may be intentional.", [item.source for item in readers])
    if any(item.inputs.get("timing-history") for item in ci("run-bun-tests")):
        bun_history = "Bun timing-history configured; verify persistence and successful-only writers"
        report.retention = bun_history if report.retention == NO_RETENTION else f"{report.retention}; {bun_history}"
    enforcers = sorted({path for path, command in commands if "zizmor" in command}
                       | {item.source for item in uses("zizmorcore/zizmor-action")}
                       | {name for name in (".pre-commit-config.yaml",)
                          if "zizmor" in _read(Path(root) / name)})
    report.pinning = _pinning(report.actions, enforcers)
    report.next_steps = _next_steps(report)
    report.limitations.append("Static wiring only: expressions, scripts and remote actions are not executed. Presence does not prove successful runs, equivalent lane keys, cache hits or savings. Required checks live in repository settings, not in workflow files.")
    _apply_reviews(Path(root), report)
    return report


def _apply_reviews(root: Path, report: AdoptionReport) -> None:
    """Move suggestions the repository recorded as decided into `reviewed`; an invalid file fails loudly."""
    path = root / REVIEWED_FILE
    if not path.is_file():
        return
    try:
        decisions = ReviewedFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {}).reviewed
    except (yaml.YAMLError, ValidationError) as error:
        raise ValueError(f"{REVIEWED_FILE}: {error}") from error
    open_items = []
    for item in report.suggestions:
        decision = next((decision for decision in decisions if decision.covers(item)), None)
        if decision is None:
            open_items.append(item)
        else:
            report.reviewed.append(Reviewed(suggestion=item, decision=decision))
    report.suggestions = open_items
    used = [entry.decision for entry in report.reviewed]
    report.stale_reviews = [decision for decision in decisions if decision not in used]


def render(report: AdoptionReport) -> str:
    retention = f"{report.retention} ({RETENTION_HELP})" if report.retention == NO_RETENTION else report.retention
    lines = [f"Inspected {len(report.files)} local workflow/action files; timing retention: {retention}."]
    lines.append(f"Action pinning: {report.pinning}.")
    if report.project_files:
        note = "" if "uv.lock" in report.project_files else (
            " No uv.lock: setup-cached-uv needs one; keep the existing Python setup or use astral-sh/setup-uv caching.")
        lines.append(f"Project files: {', '.join(report.project_files)}.{note}")
    if report.workflows:
        lines.append("Workflows:")
    for flow in report.workflows:
        gates = ", ".join(f"'{gate.name}'" for gate in flow.gates) or "none found"
        lines.append(f"- {flow.source} ({flow.name}; {', '.join(flow.triggers) or 'no triggers'}): "
                     f"{len(flow.jobs)} job{'' if len(flow.jobs) == 1 else 's'}; aggregate gate: {gates}")
        for job in flow.jobs:
            facts = []
            if job.matrix:
                facts.append("run-time matrix" if job.matrix_size is None else f"matrix of {job.matrix_size}")
            if job.packed_by:
                facts.append(f"packed by '{job.packed_by}'")
            if job.test_commands:
                facts.append("runs " + ", ".join(job.test_commands))
            if job.jog_runners:
                facts.append("jog: " + ", ".join(job.jog_runners))
            if facts:
                lines.append(f"  {job.id}: {'; '.join(facts)}")
        if flow.outside_gate:
            lines.append(f"  not behind the gate: {', '.join(flow.outside_gate)}")
    if report.suggestions:
        lines.append("Suggestions:")
    lines.extend(f"- {item.id}: {item.advice}\n  Evidence: {', '.join(item.evidence)}\n  Guide: {item.guide}" for item in report.suggestions)
    if not report.suggestions:
        lines.append("No suggestions from these checks. Review the full adoption checklist for uninspected capabilities.")
    if report.reviewed:
        lines.append(f"Reviewed in {REVIEWED_FILE} ({len(report.reviewed)}):")
        lines.extend(f"- {entry.suggestion.id} ({', '.join(entry.suggestion.evidence)}): {entry.decision.reason}"
                     for entry in report.reviewed)
    if report.stale_reviews:
        lines.append(f"Stale entries in {REVIEWED_FILE}; their finding is no longer reported, so delete them:")
        lines.extend(f"- {entry.suggestion} ({entry.evidence}){f' matching {entry.match!r}' if entry.match else ''}"
                     for entry in report.stale_reviews)
    if report.next_steps:
        lines.append("Next steps:")
        lines.extend(f"{index}. {step}" for index, step in enumerate(report.next_steps, start=1))
    lines.extend(f"Note: {item}" for item in report.limitations)
    return "\n".join(lines)
