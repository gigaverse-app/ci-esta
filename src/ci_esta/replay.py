"""`ci-esta replay`: counterfactual per-lane input reuse simulator over saved CI history.

Replays real historical CI runs (`ci-esta runs` JSONL) locally against a proposed
`.github/ci-lanes.json`, `--lane-input-paths`, or `--input-paths` configuration to prove:

1. Measured savings: exact jobs and runner-seconds safely reusable across the history window.
2. Soundness proof: every real historical failed job whose declared lane inputs matched an
   earlier fresh passing commit (a real failure the proposed config would have falsely skipped),
   along with the committed files that changed between the passing and failing commits.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from ci_esta.ci_observability.markdown import cell, code, inline
from ci_esta.ci_observability.models import GitHubJobV1, RunWithoutAttemptV1
from ci_esta.ci_observability.waste.code_history import CodeHistory, GitReader
from ci_esta.ci_observability.waste.history import (
    RunLineV1,
    is_unbilled,
    read_lines,
    single_repository,
    unique_runs,
    was_read,
)
from ci_esta.git import git
from ci_esta.resources import load_per_lane_inputs
from ci_esta.timing import format_duration

PROG = "ci-esta replay"
DEFAULT_MAX_AGE_HOURS = 24
MAX_BOUNDED_AGE_HOURS = 168
MAX_CHANGED_FILES = 25

_FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "action_required", "startup_failure"})


class HiddenFailureV1(BaseModel):
    """A real historical job failure whose declared inputs matched an earlier fresh pass."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lane: str
    job: str
    failed_run_id: int
    failed_sha: str
    proof_run_id: int
    proof_sha: str
    changed_files: list[str] = Field(default_factory=list)
    changed_files_truncated: bool = False


class LaneReplayV1(BaseModel):
    """Per-lane counterfactual reuse and soundness summary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lane: str
    job: str
    total_jobs: int
    reused_jobs: int
    saved_runner_seconds: float
    total_runner_seconds: float = 0.0
    reuse_rate: float
    hidden_failures: int


class ReplayReportV1(BaseModel):
    """Counterfactual lane-input reuse report over historical CI runs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["ci-esta/replay/v1"] = "ci-esta/replay/v1"
    repository: str
    workflow: str | None = None
    max_age_hours: int
    total_runs: int
    evaluated_runs: int
    missing_commits: int
    total_jobs: int
    reused_jobs: int
    saved_runner_seconds: float
    total_runner_seconds: float = 0.0
    reuse_rate: float
    hidden_failures: list[HiddenFailureV1] = Field(default_factory=list)
    lanes: list[LaneReplayV1] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def render(self) -> str:
        return render(self)


@dataclass(frozen=True, slots=True)
class _Proof:
    run_id: int
    head_sha: str
    completed_at: datetime


@dataclass(frozen=True, slots=True)
class _JobEvalEvent:
    eval_at: datetime
    completed_at: datetime | None
    run_id: int
    head_sha: str
    wf_key: str
    lane_key: str
    job_name: str
    identity: str | None
    conclusion: str | None
    is_first_attempt: bool
    job_seconds: float | None


def _verify_git_repo(root: Path) -> None:
    try:
        git(root, "rev-parse", "--git-dir", offline=True)
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(f"{root} is not a readable Git checkout") from error


def _parse_input_paths(per_lane: ModuleType, raw_json: str | None) -> tuple[str, ...]:
    if raw_json is None or not raw_json.strip():
        return ()
    try:
        document = json.loads(raw_json)
    except json.JSONDecodeError as error:
        raise ValueError(f"invalid JSON in --input-paths: {error.msg}") from error
    if not isinstance(document, list):
        raise ValueError("--input-paths must be a JSON array of path patterns")
    return tuple(sorted({per_lane.validate_pattern(item, allow_globs=True) for item in document}))


def _validate_lanes_map(raw: Mapping[object, object] | str) -> dict[str, str]:
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid JSON in --lanes: {error.msg}") from error
        if not isinstance(decoded, dict):
            raise ValueError("--lanes must be a non-empty JSON object mapping lane keys to job names")
        raw = decoded
    if not raw:
        raise ValueError("--lanes must be a non-empty JSON object mapping lane keys to job names")
    parsed: dict[str, str] = {}
    seen_jobs: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("--lanes keys must be non-empty strings")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"--lanes.{key} must be a non-empty GitHub job display name")
        if value in seen_jobs:
            raise ValueError(
                f"--lanes maps both '{seen_jobs[value]}' and '{key}' to job '{value}'; job names must be distinct"
            )
        seen_jobs[value] = key
        parsed[key] = value
    return parsed


def _strip_dot_slash(value: str) -> str:
    cleaned = value.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _workflow_matches(run: RunWithoutAttemptV1, workflow: str) -> bool:
    normalized = _strip_dot_slash(workflow)
    if not normalized:
        return True
    if run.path:
        run_path = _strip_dot_slash(run.path)
        if run_path == normalized or Path(run_path).name == normalized:
            return True
    return run.name == normalized


def _workflow_key(run: RunWithoutAttemptV1) -> str:
    return run.path or run.name or str(run.workflow_id or "")


def _workflow_job_names(root: Path, workflow_filter: str | None, runs: Sequence[RunLineV1]) -> list[tuple[str, str]]:
    resolved_root = root.resolve()
    candidates: list[Path] = []

    def _add_candidate(rel: Path) -> None:
        if rel.is_absolute():
            return
        full = (resolved_root / rel).resolve()
        if not full.is_relative_to(resolved_root):
            return
        if full.is_file() and full not in candidates:
            candidates.append(full)

    if workflow_filter:
        cleaned = _strip_dot_slash(workflow_filter)
        _add_candidate(Path(cleaned))
        _add_candidate(Path(".github/workflows") / cleaned)
    else:
        seen_paths: set[str] = set()
        for line in runs:
            if line.run.path and line.run.path not in seen_paths:
                seen_paths.add(line.run.path)
                _add_candidate(Path(_strip_dot_slash(line.run.path)))

    jobs: list[tuple[str, str]] = []
    for path in candidates:
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
            continue
        for job_id, job_cfg in doc["jobs"].items():
            if not isinstance(job_id, str) or not job_id.strip():
                continue
            display = job_id
            if isinstance(job_cfg, dict) and isinstance(job_cfg.get("name"), str):
                raw_name = job_cfg["name"].strip()
                if raw_name and "${{" not in raw_name:
                    display = raw_name
            jobs.append((job_id, display))
    return jobs


def _infer_lanes(
    lane_keys: Sequence[str],
    runs: Sequence[RunLineV1],
    root: Path,
    workflow_filter: str | None,
) -> dict[str, str]:
    if not lane_keys:
        raise ValueError("no lanes to replay; specify --lanes or declare lanes in --lanes-config / --lane-input-paths")
    history_jobs = {job.name for line in runs for job in (line.jobs or []) if job.name}
    workflow_jobs = _workflow_job_names(root, workflow_filter, runs)

    inferred: dict[str, str] = {}
    used_jobs: dict[str, str] = {}
    for lane_key in lane_keys:
        matched: str | None = None
        if lane_key in history_jobs:
            matched = lane_key
        else:
            ci_hist = sorted({name for name in history_jobs if name.casefold() == lane_key.casefold()})
            if len(ci_hist) > 1:
                raise ValueError(
                    f"ambiguous job match for lane '{lane_key}' in history ({', '.join(ci_hist)}); "
                    "pass --lanes explicitly"
                )
            if len(ci_hist) == 1:
                matched = ci_hist[0]
            else:
                wf_exact = sorted({display for jid, display in workflow_jobs if jid == lane_key})
                if len(wf_exact) > 1:
                    raise ValueError(
                        f"ambiguous workflow job match for lane '{lane_key}' ({', '.join(wf_exact)}); "
                        "pass --lanes explicitly"
                    )
                if len(wf_exact) == 1:
                    matched = wf_exact[0]
                else:
                    wf_ci = sorted(
                        {
                            display
                            for jid, display in workflow_jobs
                            if jid.casefold() == lane_key.casefold() or display.casefold() == lane_key.casefold()
                        }
                    )
                    if len(wf_ci) > 1:
                        raise ValueError(
                            f"ambiguous workflow job match for lane '{lane_key}' ({', '.join(wf_ci)}); "
                            "pass --lanes explicitly"
                        )
                    if len(wf_ci) == 1:
                        matched = wf_ci[0]
        if matched is None:
            raise ValueError(
                f"could not infer GitHub job name for lane '{lane_key}' from workflow or history; "
                "pass --lanes explicitly"
            )
        if matched in used_jobs:
            raise ValueError(
                f"ambiguous lane mapping: both '{used_jobs[matched]}' and '{lane_key}' matched job '{matched}'; "
                "pass --lanes explicitly"
            )
        used_jobs[matched] = lane_key
        inferred[lane_key] = matched
    return inferred


def _deduplicated_jobs(line: RunLineV1) -> list[GitHubJobV1]:
    """Order jobs by attempt and id, collapsing identical jobs carried across GitHub reruns."""
    seen: set[tuple[object, ...]] = set()
    ordered: list[GitHubJobV1] = []
    for job in sorted(line.jobs or [], key=lambda item: (item.run_attempt, item.id)):
        if job.started_at is not None and job.completed_at is not None:
            key: tuple[object, ...] = (job.name, job.started_at, job.completed_at, job.conclusion)
        else:
            key = (job.id, job.run_attempt)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(job)
    return ordered


def _select_fresh_proof(
    proofs: Sequence[_Proof],
    revocations: Sequence[datetime],
    *,
    run_id: int,
    eval_at: datetime,
    max_age: timedelta,
) -> _Proof | None:
    """Return the newest unrevoked passing proof completed before `eval_at` within `max_age`."""
    best: _Proof | None = None
    for proof in proofs:
        if proof.run_id == run_id:
            continue
        age = eval_at - proof.completed_at
        if not (timedelta(0) <= age <= max_age):
            continue
        if any(proof.completed_at <= revoked_at <= eval_at for revoked_at in revocations):
            continue
        if best is None or proof.completed_at > best.completed_at or (
            proof.completed_at == best.completed_at and proof.run_id > best.run_id
        ):
            best = proof
    return best


def _changed_files_between(
    root: Path,
    proof_sha: str,
    failed_sha: str,
    sha_re: object,
    cache: dict[tuple[str, str], tuple[list[str], bool]],
) -> tuple[list[str], bool]:
    if proof_sha == failed_sha:
        return [], False
    pair = (proof_sha, failed_sha)
    if pair in cache:
        return cache[pair]
    if not (sha_re.fullmatch(proof_sha) and sha_re.fullmatch(failed_sha)):  # type: ignore[attr-defined]
        cache[pair] = ([], False)
        return cache[pair]
    try:
        output = git(
            root,
            "--no-replace-objects",
            "diff",
            "--name-only",
            "-z",
            proof_sha,
            failed_sha,
            "--",
            offline=True,
        )
    except subprocess.CalledProcessError:
        cache[pair] = ([], False)
        return cache[pair]
    paths = sorted(path for path in output.split("\0") if path)
    truncated = len(paths) > MAX_CHANGED_FILES
    result = (paths[:MAX_CHANGED_FILES], truncated)
    cache[pair] = result
    return result


def replay(
    lines: Iterable[RunLineV1],
    *,
    root: Path,
    lanes_config: Path | None = None,
    lane_input_paths: str | None = None,
    input_paths: str | None = None,
    lanes: Mapping[str, str] | None = None,
    workflow: str | None = None,
    max_age_hours: int = DEFAULT_MAX_AGE_HOURS,
) -> ReplayReportV1:
    """Simulate per-lane input reuse across historical runs and detect hidden failures."""
    if not isinstance(max_age_hours, int) or isinstance(max_age_hours, bool) or not (
        1 <= max_age_hours <= MAX_BOUNDED_AGE_HOURS
    ):
        raise ValueError(f"--max-age-hours must be an integer between 1 and {MAX_BOUNDED_AGE_HOURS}")

    _verify_git_repo(root)
    per_lane = load_per_lane_inputs()

    config = None
    if lanes_config is not None:
        config_file = lanes_config if lanes_config.is_absolute() else root / lanes_config
        try:
            config_text = config_file.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise ValueError(f"lanes-config '{config_file}' is not valid UTF-8") from error
        except OSError as error:
            raise ValueError(f"could not read lanes-config '{config_file}': {error}") from error
        config = per_lane.parse_lanes_config(config_text)

    overrides = None
    if lane_input_paths is not None and lane_input_paths.strip():
        overrides = per_lane.parse_lane_input_paths(lane_input_paths)

    explicit_global = _parse_input_paths(per_lane, input_paths)
    if config is None and overrides is None and not explicit_global:
        raise ValueError("specify at least one of --lanes-config, --lane-input-paths, or --input-paths")

    normalized_workflow = workflow.strip() or None if workflow is not None else None
    all_lines = list(lines)
    repository = single_repository(all_lines)
    deduped = [line for line in unique_runs(all_lines) if not is_unbilled(line.run)]
    if normalized_workflow is not None:
        deduped = [line for line in deduped if _workflow_matches(line.run, normalized_workflow)]

    completed_runs = [line for line in deduped if line.run.status == "completed"]
    incomplete_count = len(deduped) - len(completed_runs)

    notes: list[str] = []
    if incomplete_count:
        notes.append(f"Skipped {incomplete_count} non-completed run(s) in history.")
    if normalized_workflow is not None and not completed_runs:
        notes.append(f"No completed runs matched workflow '{normalized_workflow}'.")

    if lanes is not None:
        lane_map = _validate_lanes_map(lanes)
    else:
        candidate_keys: list[str] = []
        if config is not None:
            for name, entry in config.lanes.items():
                if entry.unsupported_reason:
                    notes.append(f"Lane '{name}' cannot be hashed: {entry.unsupported_reason}")
                else:
                    candidate_keys.append(name)
        if overrides is not None:
            for name in overrides:
                if name not in candidate_keys:
                    candidate_keys.append(name)
        lane_map = _infer_lanes(candidate_keys, completed_runs, root, normalized_workflow)

    lane_keys = list(lane_map.keys())
    effective_overrides = overrides
    if config is None and effective_overrides is None and explicit_global:
        # Shared `--input-paths` mode without per-lane overrides: every lane hashes global_patterns.
        effective_overrides = {key: () for key in lane_keys}

    global_patterns, plans, plan_failures = per_lane.resolve_lane_plans(
        lane_keys,
        planner_lane_keys={},
        explicit_global_paths=explicit_global,
        config=config,
        overrides=effective_overrides,
    )
    if plan_failures:
        details = "; ".join(f"{key}: {failure.reason}" for key, failure in plan_failures.items())
        raise ValueError(f"invalid lane configuration: {details}")

    job_to_lane = {job_name: lane_key for lane_key, job_name in lane_map.items()}
    totals_by_lane: dict[str, dict[str, float]] = {
        lane_key: {"total_jobs": 0, "reused_jobs": 0, "saved": 0.0, "total_sec": 0.0, "hidden": 0}
        for lane_key in lane_map
    }

    # Check whether PR runs ran on a moved default branch (merge tree != head_sha).
    code_history: CodeHistory | None = None
    try:
        reader = GitReader(root)
        default_branch = reader.default_branch()
        if default_branch:
            pushes = [line.run for line in deduped if line.run.event == "push" and line.run.head_branch == default_branch]
            code_history = CodeHistory(reader, {line.run.head_sha for line in deduped}, default_branch, pushes)
    except ValueError:
        code_history = None

    max_age = timedelta(hours=max_age_hours)
    proofs: dict[tuple[str, str, str], list[_Proof]] = {}
    revocations: dict[tuple[str, str, str], list[datetime]] = {}
    identity_cache: dict[str, tuple[dict[str, str], dict[str, object]] | None] = {}
    diff_cache: dict[tuple[str, str], tuple[list[str], bool]] = {}

    evaluated_runs = 0
    missing_commits = 0
    moved_base_prs = 0
    missing_shas: set[str] = set()
    runs_without_jobs = 0
    jobs_without_timing = 0
    missing_path_notes: dict[str, str] = {}
    observed_job_names: set[str] = set()
    events: list[_JobEvalEvent] = []

    workspace = str(root)
    for line in completed_runs:
        head_sha = line.run.head_sha
        if head_sha not in identity_cache:
            entries = per_lane.read_local_tree(workspace, head_sha)
            if entries is None:
                identity_cache[head_sha] = None
            else:
                identity_cache[head_sha] = per_lane.compute_lane_identities(
                    entries,
                    global_patterns=global_patterns,
                    plans=plans,
                )

        cached = identity_cache[head_sha]
        if cached is None:
            missing_commits += 1
            missing_shas.add(head_sha)
            continue

        if (
            code_history is not None
            and line.run.event == "pull_request"
            and code_history.main_base(head_sha) is not None
            and code_history.tested_tree(line.run) is None
        ):
            moved_base_prs += 1
            continue

        evaluated_runs += 1
        identities, id_failures = cached
        for lane_key, failure in id_failures.items():
            missing_path_notes.setdefault(lane_key, failure.reason)  # type: ignore[attr-defined]

        if line.jobs is None:
            runs_without_jobs += 1
            continue

        wf_key = _workflow_key(line.run)
        for job in _deduplicated_jobs(line):
            if job.status == "completed" and job.conclusion != "skipped":
                observed_job_names.add(job.name)
            lane_key = job_to_lane.get(job.name)
            if lane_key is None or job.status != "completed" or job.conclusion == "skipped":
                continue

            eval_at = job.started_at or line.run.run_started_at or line.run.created_at
            is_first_attempt = (
                job.run_attempt == 1 if was_read(job, "run_attempt") else (line.run.run_attempt in (None, 1))
            )
            events.append(
                _JobEvalEvent(
                    eval_at=eval_at,
                    completed_at=job.completed_at,
                    run_id=line.run.id,
                    head_sha=head_sha,
                    wf_key=wf_key,
                    lane_key=lane_key,
                    job_name=job.name,
                    identity=identities.get(lane_key),
                    conclusion=job.conclusion,
                    is_first_attempt=is_first_attempt,
                    job_seconds=job.wall_seconds,
                )
            )

    # Discrete-event chronological replay: evaluate each job at `eval_at` after applying every
    # prior completion (`completed_at <= eval_at`) without destructive proof eviction.
    ordered_events = sorted(events, key=lambda item: (item.eval_at, item.run_id, item.job_name))
    pending_completions: list[tuple[datetime, str, tuple[str, str, str], _Proof | None]] = []
    hidden_failures: list[HiddenFailureV1] = []

    def _flush_completions(up_to: datetime) -> None:
        nonlocal pending_completions
        if not pending_completions:
            return
        due: list[tuple[datetime, str, tuple[str, str, str], _Proof | None]] = []
        later: list[tuple[datetime, str, tuple[str, str, str], _Proof | None]] = []
        for entry in pending_completions:
            (due if entry[0] <= up_to else later).append(entry)
        pending_completions = later
        due.sort(key=lambda entry: (entry[0], 0 if entry[1] == "failure" else 1))
        for finished_at, kind, skey, proof in due:
            if kind == "failure":
                revocations.setdefault(skey, []).append(finished_at)
            elif proof is not None:
                proofs.setdefault(skey, []).append(proof)

    for event in ordered_events:
        _flush_completions(event.eval_at)
        counts = totals_by_lane[event.lane_key]
        counts["total_jobs"] += 1
        if event.job_seconds is None:
            jobs_without_timing += 1
            job_seconds = 0.0
        else:
            job_seconds = event.job_seconds
            counts["total_sec"] += job_seconds

        if event.identity is None:
            continue

        state_key = (event.wf_key, event.job_name, event.identity)
        matched_proof = (
            _select_fresh_proof(
                proofs.get(state_key, ()),
                revocations.get(state_key, ()),
                run_id=event.run_id,
                eval_at=event.eval_at,
                max_age=max_age,
            )
            if event.is_first_attempt
            else None
        )

        if event.conclusion in _FAILURE_CONCLUSIONS:
            if matched_proof is not None:
                changed_files, truncated = _changed_files_between(
                    root,
                    matched_proof.head_sha,
                    event.head_sha,
                    per_lane.SHA_RE,
                    diff_cache,
                )
                hidden_failures.append(
                    HiddenFailureV1(
                        lane=event.lane_key,
                        job=event.job_name,
                        failed_run_id=event.run_id,
                        failed_sha=event.head_sha,
                        proof_run_id=matched_proof.run_id,
                        proof_sha=matched_proof.head_sha,
                        changed_files=changed_files,
                        changed_files_truncated=truncated,
                    )
                )
                counts["hidden"] += 1
                # Counterfactually skipped failures would NOT have run to revoke the stale proof,
                # so consecutive hidden failures under the same stale proof stay visible.
            else:
                failed_at = event.completed_at or event.eval_at
                pending_completions.append((failed_at, "failure", state_key, None))
        elif event.conclusion == "success":
            if matched_proof is not None:
                counts["reused_jobs"] += 1
                counts["saved"] += job_seconds
            elif event.is_first_attempt and event.completed_at is not None:
                # Unknown completion timestamps never mint proofs (fail closed).
                pending_completions.append(
                    (
                        event.completed_at,
                        "success",
                        state_key,
                        _Proof(run_id=event.run_id, head_sha=event.head_sha, completed_at=event.completed_at),
                    )
                )

    if moved_base_prs:
        notes.append(
            f"Skipped {moved_base_prs} pull_request run(s) whose base branch had moved on before the run started "
            "(the tested merge tree differs from head_sha)."
        )
    if missing_commits:
        unique_missing = len(missing_shas)
        notes.append(
            f"Skipped {missing_commits} run(s) across {unique_missing} commit(s) missing from local Git checkout; "
            "run `git fetch origin` (or fetch PR refs) to evaluate them."
        )
    if runs_without_jobs:
        notes.append(f"{runs_without_jobs} run(s) had no job list; re-collect history with `ci-esta runs` without `--no-jobs`.")
    if jobs_without_timing:
        notes.append(f"{jobs_without_timing} evaluated job(s) lacked timing timestamps; saved runner time may be understated.")
    for lane_key, reason in sorted(missing_path_notes.items()):
        notes.append(f"Lane '{lane_key}' failed closed on some older commit(s): {reason}")
    for lane_key, job_name in lane_map.items():
        if int(totals_by_lane[lane_key]["total_jobs"]) == 0 and evaluated_runs > 0:
            prefix_matches = sorted(name for name in observed_job_names if name.startswith(f"{job_name} ("))
            hint = (
                f" (found matrix jobs {', '.join(prefix_matches[:3])}; map each matrix cell explicitly in --lanes)"
                if prefix_matches
                else ""
            )
            notes.append(f"Lane '{lane_key}' (job '{job_name}') matched 0 completed jobs in history{hint}.")

    lane_reports = [
        LaneReplayV1(
            lane=lane_key,
            job=job_name,
            total_jobs=int(totals_by_lane[lane_key]["total_jobs"]),
            reused_jobs=int(totals_by_lane[lane_key]["reused_jobs"]),
            saved_runner_seconds=round(totals_by_lane[lane_key]["saved"], 3),
            total_runner_seconds=round(totals_by_lane[lane_key]["total_sec"], 3),
            reuse_rate=(
                round(totals_by_lane[lane_key]["reused_jobs"] / totals_by_lane[lane_key]["total_jobs"], 4)
                if totals_by_lane[lane_key]["total_jobs"]
                else 0.0
            ),
            hidden_failures=int(totals_by_lane[lane_key]["hidden"]),
        )
        for lane_key, job_name in lane_map.items()
    ]
    total_jobs = sum(item.total_jobs for item in lane_reports)
    reused_jobs = sum(item.reused_jobs for item in lane_reports)
    saved_runner_seconds = round(sum(item.saved_runner_seconds for item in lane_reports), 3)
    total_runner_seconds = round(sum(item.total_runner_seconds for item in lane_reports), 3)
    reuse_rate = round(reused_jobs / total_jobs, 4) if total_jobs else 0.0

    return ReplayReportV1(
        repository=repository,
        workflow=normalized_workflow,
        max_age_hours=max_age_hours,
        total_runs=len(completed_runs),
        evaluated_runs=evaluated_runs,
        missing_commits=missing_commits,
        total_jobs=total_jobs,
        reused_jobs=reused_jobs,
        saved_runner_seconds=saved_runner_seconds,
        total_runner_seconds=total_runner_seconds,
        reuse_rate=reuse_rate,
        hidden_failures=hidden_failures,
        lanes=lane_reports,
        notes=notes,
    )


def render(report: ReplayReportV1) -> str:
    """Render a `ReplayReportV1` as human-readable Markdown."""
    sections: list[str] = []
    title = f"# CI-esta replay: {inline(report.repository)}"
    if report.workflow:
        title += f" ({code(report.workflow)})"
    sections.append(title)

    summary_lines = [
        f"- **Runs evaluated:** {report.evaluated_runs:,} / {report.total_runs:,}"
        + (f" ({report.missing_commits:,} skipped: missing commits)" if report.missing_commits else ""),
        f"- **Safely reused jobs:** {report.reused_jobs:,} / {report.total_jobs:,} ({report.reuse_rate:.1%})",
        f"- **Saved runner time:** {format_duration(report.saved_runner_seconds)}"
        + (
            f" of {format_duration(report.total_runner_seconds)}"
            if report.total_runner_seconds > 0
            else ""
        ),
        f"- **Freshness window:** {report.max_age_hours}h",
        f"- **Hidden historical failures:** {len(report.hidden_failures):,}",
    ]
    sections.append("\n".join(summary_lines))

    if report.hidden_failures:
        warning_lines = [
            "> [!WARNING]",
            f"> **WARNING: {len(report.hidden_failures)} real historical failure(s) would have been hidden** "
            "by the proposed lane input configuration.",
            "",
            "| Lane | Job | Failed run | Matched proof | Changed files (missing inputs) |",
            "| --- | --- | --- | --- | --- |",
        ]
        for item in report.hidden_failures:
            if item.changed_files:
                files_text = ", ".join(cell(code(path)) for path in item.changed_files)
                if item.changed_files_truncated:
                    files_text += f", ... (first {len(item.changed_files)} shown)"
            else:
                files_text = "(no committed diff; same commit or external state)"
            warning_lines.append(
                f"| {cell(code(item.lane))} | {cell(item.job)} "
                f"| #{item.failed_run_id} ({code(item.failed_sha[:12])}) "
                f"| #{item.proof_run_id} ({code(item.proof_sha[:12])}) "
                f"| {files_text} |"
            )
        sections.append("\n".join(warning_lines))

    table_lines = [
        "## Per-lane replay",
        "",
        "| Lane | Job | Jobs | Reused | Reuse rate | Saved runner time | Hidden failures |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for lane in report.lanes:
        table_lines.append(
            f"| {cell(code(lane.lane))} | {cell(lane.job)} | {lane.total_jobs:,} | {lane.reused_jobs:,} "
            f"| {lane.reuse_rate:.1%} | {format_duration(lane.saved_runner_seconds)} | {lane.hidden_failures:,} |"
        )
    sections.append("\n".join(table_lines))

    if report.notes:
        sections.append("## Notes\n\n" + "\n".join(f"- {note}" for note in report.notes))

    return "\n\n".join(sections) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Replay saved `ci-esta runs` history locally against a proposed lane input config "
            "to measure safe reuse savings and detect any real historical failures that would be hidden."
        ),
    )
    parser.add_argument("--root", type=Path, default=Path("."), metavar="PATH",
                        help="Local Git checkout of the repository (read-only, never fetches)")
    parser.add_argument("--history", action="append", required=True, metavar="FILE",
                        help="JSONL file of `ci-esta runs` output (`-` reads stdin; repeatable)")
    parser.add_argument("--workflow", default=None, metavar="NAME",
                        help="Filter history to a single workflow file or name (e.g. ci.yml)")
    parser.add_argument("--lanes-config", type=Path, default=None, metavar="PATH",
                        help="Path to proposed lanes config JSON (e.g. .github/ci-lanes.json)")
    parser.add_argument("--lane-input-paths", default=None, metavar="JSON",
                        help="JSON object mapping lane keys to arrays of repository-relative paths or globs")
    parser.add_argument("--input-paths", default=None, metavar="JSON",
                        help="JSON array of global repository-relative input paths or globs")
    parser.add_argument("--lanes", default=None, metavar="JSON",
                        help="JSON object mapping lane keys to exact GitHub job display names")
    parser.add_argument("--max-age-hours", type=int, default=DEFAULT_MAX_AGE_HOURS,
                        help=f"Maximum age in hours of reusable lane proof (1-{MAX_BOUNDED_AGE_HOURS}, default: {DEFAULT_MAX_AGE_HOURS})")
    parser.add_argument("--strict", action="store_true",
                        help="Exit with code 1 if any real historical failure would have been hidden")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        parsed_lanes = _validate_lanes_map(args.lanes) if args.lanes is not None else None
        lines = read_lines(args.history, sys.stdin)
        report = replay(
            lines,
            root=args.root,
            lanes_config=args.lanes_config,
            lane_input_paths=args.lane_input_paths,
            input_paths=args.input_paths,
            lanes=parsed_lanes,
            workflow=args.workflow,
            max_age_hours=args.max_age_hours,
        )
    except subprocess.CalledProcessError as error:
        print(f"{PROG}: git failed: {(error.stderr or '').strip()}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as error:
        print(f"{PROG}: {error}", file=sys.stderr)
        return 2

    print(report.model_dump_json(indent=2) if args.json else render(report), end="\n" if args.json else "")
    if args.strict and report.hidden_failures:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
