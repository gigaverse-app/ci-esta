"""End-to-end and control tests for `ci-esta replay` counterfactual lane reuse simulator."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from ci_esta.ci_observability.waste.history import RunLineV1
from ci_esta.replay import MAX_CHANGED_FILES, ReplayReportV1, main, render, replay
from tests.ci_observability.waste_builders import at, job, run, save
from tests.testing.git_repo import commit, git, write

SHARED_LANES = {"studio": "Studio", "docker": "Docker"}
SHARED_LANES_CONFIG = {
    "global_inputs": ["package.json"],
    "lanes": {
        "studio": {"inputs": ["frontend/studio/**"]},
        "docker": {"inputs": ["Dockerfile"]},
    },
}


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    write(repo, "package.json", '{"name": "demo", "version": "1.0.0"}\n')
    write(repo, "frontend/studio/app.tsx", "export const app = 1;\n")
    write(repo, "Dockerfile", "FROM node:22-alpine\n")
    write(repo, "shared/schema.ts", "export type Item = { id: string };\n")
    write(repo, ".github/ci-lanes.json", json.dumps(SHARED_LANES_CONFIG, indent=2) + "\n")
    return repo


def _run_line(
    run_id: int,
    sha: str,
    created: datetime,
    *jobs: dict[str, object],
    workflow_path: str = ".github/workflows/ci.yml",
    workflow_name: str = "CI",
    event: str = "pull_request",
    branch: str = "feat",
    status: str = "completed",
    conclusion: str = "success",
    run_attempt: int = 1,
) -> dict[str, object]:
    return run(
        run_id,
        event,
        branch,
        sha,
        created,
        *jobs,
        path=workflow_path,
        name=workflow_name,
        status=status,
        conclusion=conclusion,
        run_attempt=run_attempt,
    )


def _lane_job(
    name: str,
    start: datetime,
    seconds: float,
    *,
    conclusion: str = "success",
    run_attempt: int = 1,
) -> dict[str, object]:
    return job(
        start,
        start + timedelta(seconds=seconds),
        name=name,
        conclusion=conclusion,
        run_attempt=run_attempt,
    )


def test_shared_positive_control_measures_exact_savings_and_global_invalidation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """4-commit positive control: per-lane reuse saves exact seconds; global_inputs invalidates both."""
    repo = _init_repo(tmp_path)
    sha1 = commit(repo, "initial baseline")

    # Commit 2 edits only frontend/studio/app.tsx -> Docker should be safely reused.
    write(repo, "frontend/studio/app.tsx", "export const app = 2;\n")
    sha2 = commit(repo, "edit studio only")

    # Commit 3 edits global_inputs (package.json) -> invalidates BOTH studio and docker.
    write(repo, "package.json", '{"name": "demo", "version": "1.1.0"}\n')
    sha3 = commit(repo, "bump package.json")

    # Commit 4 edits only Dockerfile -> Studio should be safely reused from commit 3.
    write(repo, "Dockerfile", "FROM node:22-slim\n")
    sha4 = commit(repo, "edit dockerfile only")

    # Deliberately write runs out of chronological order to prove chronological sorting.
    history_file = tmp_path / "runs.jsonl"
    save(
        history_file,
        [
            _run_line(
                104,
                sha4,
                at("13:00"),
                _lane_job("Studio", at("13:01"), 130),
                _lane_job("Docker", at("13:01"), 200),
            ),
            _run_line(
                102,
                sha2,
                at("11:00"),
                _lane_job("Studio", at("11:01"), 110),
                _lane_job("Docker", at("11:01"), 175),
            ),
            _run_line(
                101,
                sha1,
                at("10:00"),
                _lane_job("Studio", at("10:01"), 120),
                _lane_job("Docker", at("10:01"), 180),
            ),
            _run_line(
                103,
                sha3,
                at("12:00"),
                _lane_job("Studio", at("12:01"), 125),
                _lane_job("Docker", at("12:01"), 190),
            ),
        ],
    )

    exit_code = main(
        [
            "--root",
            str(repo),
            "--history",
            str(history_file),
            "--lanes-config",
            ".github/ci-lanes.json",
            "--lanes",
            json.dumps(SHARED_LANES),
            "--strict",
            "--json",
        ]
    )
    assert exit_code == 0

    report = ReplayReportV1.model_validate_json(capsys.readouterr().out)
    assert report.schema_version == "ci-esta/replay/v1"
    assert report.total_runs == 4
    assert report.evaluated_runs == 4
    assert report.missing_commits == 0
    assert report.total_jobs == 8
    assert report.reused_jobs == 2
    assert report.saved_runner_seconds == 305.0
    assert report.reuse_rate == pytest.approx(0.25)
    assert report.hidden_failures == []

    by_lane = {lane.lane: lane for lane in report.lanes}
    assert by_lane["studio"].total_jobs == 4
    assert by_lane["studio"].reused_jobs == 1
    assert by_lane["studio"].saved_runner_seconds == 130.0
    assert by_lane["studio"].hidden_failures == 0
    assert by_lane["docker"].total_jobs == 4
    assert by_lane["docker"].reused_jobs == 1
    assert by_lane["docker"].saved_runner_seconds == 175.0
    assert by_lane["docker"].hidden_failures == 0

    markdown = report.render()
    assert markdown == render(report)
    assert "5m 5s" in markdown
    assert "WARNING:" not in markdown


def test_soundness_negative_control_detects_hidden_failure_and_remediates_on_disk(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Editing an undeclared shared file that breaks Studio must be flagged as a hidden failure."""
    repo = _init_repo(tmp_path)
    sha1 = commit(repo, "passing baseline")

    # Commit 2 edits shared/schema.ts (NOT declared in studio.inputs) and breaks Studio!
    write(repo, "shared/schema.ts", "export type Item = { id: number }; // breaking change\n")
    sha2 = commit(repo, "break shared schema")

    history_file = tmp_path / "runs.jsonl"
    save(
        history_file,
        [
            _run_line(
                201,
                sha1,
                at("10:00"),
                _lane_job("Studio", at("10:01"), 120, conclusion="success"),
                _lane_job("Docker", at("10:01"), 180, conclusion="success"),
            ),
            _run_line(
                202,
                sha2,
                at("11:00"),
                _lane_job("Studio", at("11:01"), 95, conclusion="failure"),
                _lane_job("Docker", at("11:01"), 170, conclusion="success"),
                conclusion="failure",
            ),
        ],
    )

    # Non-strict mode reports the hidden failure in Markdown and exits 0.
    non_strict_exit = main(
        [
            "--root",
            str(repo),
            "--history",
            str(history_file),
            "--lanes-config",
            ".github/ci-lanes.json",
            "--lanes",
            json.dumps(SHARED_LANES),
        ]
    )
    assert non_strict_exit == 0
    md_out = capsys.readouterr().out
    assert "WARNING: 1 real historical failure(s) would have been hidden" in md_out
    assert "Studio" in md_out
    assert "shared/schema.ts" in md_out

    # Strict mode exits 1 and returns full HiddenFailureV1 provenance in JSON.
    strict_exit = main(
        [
            "--root",
            str(repo),
            "--history",
            str(history_file),
            "--lanes-config",
            ".github/ci-lanes.json",
            "--lanes",
            json.dumps(SHARED_LANES),
            "--strict",
            "--json",
        ]
    )
    assert strict_exit == 1
    report = ReplayReportV1.model_validate_json(capsys.readouterr().out)
    assert report.reused_jobs == 1  # Docker safely reused
    assert report.saved_runner_seconds == 170.0
    assert len(report.hidden_failures) == 1
    hidden = report.hidden_failures[0]
    assert hidden.lane == "studio"
    assert hidden.job == "Studio"
    assert hidden.failed_run_id == 202
    assert hidden.failed_sha == sha2
    assert hidden.proof_run_id == 201
    assert hidden.proof_sha == sha1
    assert hidden.changed_files == ["shared/schema.ts"]
    assert hidden.changed_files_truncated is False

    # Proposed uncommitted edit to .github/ci-lanes.json on disk fixes the blind spot.
    proposed = {
        "global_inputs": ["package.json"],
        "lanes": {
            "studio": {"inputs": ["frontend/studio/**", "shared/**"]},
            "docker": {"inputs": ["Dockerfile"]},
        },
    }
    write(repo, ".github/ci-lanes.json", json.dumps(proposed, indent=2) + "\n")

    remediated_exit = main(
        [
            "--root",
            str(repo),
            "--history",
            str(history_file),
            "--lanes-config",
            ".github/ci-lanes.json",
            "--lanes",
            json.dumps(SHARED_LANES),
            "--strict",
            "--json",
        ]
    )
    assert remediated_exit == 0
    remediated = ReplayReportV1.model_validate_json(capsys.readouterr().out)
    assert remediated.hidden_failures == []
    assert remediated.reused_jobs == 1  # Docker still safely reused


def test_contradiction_revocation_prevents_reuse_until_newer_pass(tmp_path: Path) -> None:
    """An executed failure (e.g. attempt 2 rerun) revokes prior proof so the next run is NOT reused;
    a hidden failure under an active proof does NOT self-revoke and masks neither itself nor subsequent hidden failures."""
    repo = _init_repo(tmp_path)
    sha1 = commit(repo, "commit 1")
    write(repo, "README.md", "note 2\n")
    sha2 = commit(repo, "commit 2 unrelated file")
    write(repo, "README.md", "note 3\n")
    sha3 = commit(repo, "commit 3 unrelated file")
    write(repo, "README.md", "note 4\n")
    sha4 = commit(repo, "commit 4 unrelated file")

    # Case 1: Run 302 is an attempt-2 rerun (executes fresh and fails) -> revokes Run 301's proof.
    lines = [
        RunLineV1.model_validate(item)
        for item in [
            _run_line(301, sha1, at("10:00"), _lane_job("Studio", at("10:01"), 100, conclusion="success")),
            _run_line(
                302,
                sha2,
                at("11:00"),
                _lane_job("Studio", at("11:01"), 80, conclusion="failure", run_attempt=2),
                conclusion="failure",
                run_attempt=2,
            ),
            # Run 303 runs on the exact same studio identity after the executed failure: MUST NOT be reused.
            _run_line(303, sha3, at("12:00"), _lane_job("Studio", at("12:01"), 110, conclusion="success")),
            # Run 304 matches Run 303's fresh passing proof: safely reused!
            _run_line(304, sha4, at("13:00"), _lane_job("Studio", at("13:01"), 120, conclusion="success")),
        ]
    ]

    report = replay(
        lines,
        root=repo,
        lanes_config=Path(".github/ci-lanes.json"),
        lanes={"studio": "Studio"},
    )
    assert report.hidden_failures == []
    assert report.total_jobs == 4
    assert report.reused_jobs == 1
    assert report.saved_runner_seconds == 120.0

    # Case 2: Two consecutive attempt-1 failures under stale Run 301 proof are BOTH reported as hidden failures.
    hidden_lines = [
        RunLineV1.model_validate(item)
        for item in [
            _run_line(401, sha1, at("10:00"), _lane_job("Studio", at("10:01"), 100, conclusion="success")),
            _run_line(402, sha2, at("11:00"), _lane_job("Studio", at("11:01"), 80, conclusion="failure"), conclusion="failure"),
            _run_line(403, sha3, at("12:00"), _lane_job("Studio", at("12:01"), 90, conclusion="failure"), conclusion="failure"),
        ]
    ]
    hidden_report = replay(
        hidden_lines,
        root=repo,
        lanes_config=Path(".github/ci-lanes.json"),
        lanes={"studio": "Studio"},
    )
    assert [hf.failed_run_id for hf in hidden_report.hidden_failures] == [402, 403]
    assert all(hf.proof_run_id == 401 for hf in hidden_report.hidden_failures)


def test_freshness_expiry_blocks_stale_proof_and_does_not_daisy_chain(tmp_path: Path) -> None:
    """Proof older than max_age_hours is not reused, and reused runs never extend proof age."""
    repo = _init_repo(tmp_path)
    sha1 = commit(repo, "commit 1")
    write(repo, "README.md", "doc 2\n")
    sha2 = commit(repo, "commit 2")
    write(repo, "README.md", "doc 3\n")
    sha3 = commit(repo, "commit 3")
    write(repo, "README.md", "doc 4\n")
    sha4 = commit(repo, "commit 4")

    lines = [
        RunLineV1.model_validate(item)
        for item in [
            # Day 1 10:00 -> establishes proof at Day 1 10:02.
            _run_line(401, sha1, at("10:00", day=1), _lane_job("Studio", at("10:01", day=1), 60)),
            # Day 2 06:00 (20h later) -> within 24h, reused (does NOT refresh proof timestamp).
            _run_line(402, sha2, at("06:00", day=2), _lane_job("Studio", at("06:01", day=2), 70)),
            # Day 2 11:00 (25h after proof) -> EXPIRED under 24h! Executes fresh, establishes new proof.
            _run_line(403, sha3, at("11:00", day=2), _lane_job("Studio", at("11:01", day=2), 80)),
            # Day 2 15:00 (4h after run 403) -> fresh again, reused!
            _run_line(404, sha4, at("15:00", day=2), _lane_job("Studio", at("15:01", day=2), 90)),
        ]
    ]

    report_24h = replay(
        lines,
        root=repo,
        lanes_config=Path(".github/ci-lanes.json"),
        lanes={"studio": "Studio"},
        max_age_hours=24,
    )
    assert report_24h.reused_jobs == 2  # runs 402 and 404 only
    assert report_24h.saved_runner_seconds == 160.0

    report_168h = replay(
        lines,
        root=repo,
        lanes_config=Path(".github/ci-lanes.json"),
        lanes={"studio": "Studio"},
        max_age_hours=168,
    )
    assert report_168h.reused_jobs == 3  # runs 402, 403, and 404 all within 168h of run 401
    assert report_168h.saved_runner_seconds == 240.0


def test_missing_commits_are_skipped_cleanly_with_git_fetch_note(tmp_path: Path) -> None:
    """Unknown SHAs in history never crash replay and emit an actionable git fetch note."""
    repo = _init_repo(tmp_path)
    sha1 = commit(repo, "present commit")
    missing_sha_a = "a" * 40
    missing_sha_b = "b" * 40

    lines = [
        RunLineV1.model_validate(item)
        for item in [
            _run_line(501, missing_sha_a, at("09:00"), _lane_job("Studio", at("09:01"), 60)),
            _run_line(502, sha1, at("10:00"), _lane_job("Studio", at("10:01"), 60)),
            _run_line(503, missing_sha_b, at("11:00"), _lane_job("Studio", at("11:01"), 60)),
        ]
    ]

    report = replay(
        lines,
        root=repo,
        lanes_config=Path(".github/ci-lanes.json"),
        lanes={"studio": "Studio"},
    )
    assert report.total_runs == 3
    assert report.evaluated_runs == 1
    assert report.missing_commits == 2
    assert report.total_jobs == 1
    assert report.reused_jobs == 0
    assert any("git fetch origin" in note for note in report.notes)
    assert "git fetch origin" in report.render()


def test_auto_infer_lanes_from_history_and_workflow_and_fail_on_ambiguity(tmp_path: Path) -> None:
    """Omitting --lanes infers exact/case-insensitive job names and fails loudly on ambiguity or miss."""
    repo = _init_repo(tmp_path)
    write(
        repo,
        ".github/workflows/ci.yml",
        "name: CI\non: [pull_request]\njobs:\n  studio:\n    name: Studio\n    runs-on: ubuntu-latest\n"
        "  docker:\n    name: Build Container\n    runs-on: ubuntu-latest\n",
    )
    sha1 = commit(repo, "with workflow")

    lines = [
        RunLineV1.model_validate(
            _run_line(
                601,
                sha1,
                at("10:00"),
                _lane_job("Studio", at("10:01"), 60),
                _lane_job("Build Container", at("10:01"), 90),
            )
        )
    ]

    report = replay(lines, root=repo, lanes_config=Path(".github/ci-lanes.json"))
    assert {lane.lane: lane.job for lane in report.lanes} == {"studio": "Studio", "docker": "Build Container"}

    # Ambiguous case-insensitive history jobs must fail loudly.
    ambiguous_lines = [
        RunLineV1.model_validate(
            _run_line(
                602,
                sha1,
                at("10:00"),
                _lane_job("Studio", at("10:01"), 60),
                _lane_job("STUDIO", at("10:01"), 60),
            )
        )
    ]
    with pytest.raises(ValueError, match="ambiguous"):
        replay(ambiguous_lines, root=repo, lanes_config=Path(".github/ci-lanes.json"))

    # Unmatched lane key must fail loudly.
    with pytest.raises(ValueError, match="could not infer"):
        replay(
            lines,
            root=repo,
            lane_input_paths=json.dumps({"mystery_lane": ["package.json"]}),
        )


def test_workflow_isolation_overlapping_runs_and_cli_error_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Workflows stay isolated, overlapping runs do not falsely reuse, and invalid CLI inputs exit 2."""
    repo = _init_repo(tmp_path)
    sha1 = commit(repo, "base")

    # Run 701 finishes at 10:15; Run 702 starts at 10:05 (overlap -> cannot reuse 701);
    # Run 703 is in a different workflow (cannot reuse ci.yml); Run 704 is after 10:15 in ci.yml (reuses!).
    lines = [
        RunLineV1.model_validate(item)
        for item in [
            _run_line(701, sha1, at("10:00"), _lane_job("Studio", at("10:01"), 840), workflow_path=".github/workflows/ci.yml"),
            _run_line(702, sha1, at("10:04"), _lane_job("Studio", at("10:05"), 60), workflow_path=".github/workflows/ci.yml"),
            _run_line(703, sha1, at("10:20"), _lane_job("Studio", at("10:21"), 60), workflow_path=".github/workflows/other.yml"),
            _run_line(704, sha1, at("10:25"), _lane_job("Studio", at("10:26"), 50), workflow_path=".github/workflows/ci.yml"),
        ]
    ]

    report_all = replay(
        lines,
        root=repo,
        input_paths=json.dumps(["package.json"]),
        lanes={"studio": "Studio"},
    )
    assert report_all.total_runs == 4
    assert report_all.reused_jobs == 1
    assert report_all.saved_runner_seconds == 50.0

    report_filtered = replay(
        lines,
        root=repo,
        input_paths=json.dumps(["package.json"]),
        lanes={"studio": "Studio"},
        workflow="ci.yml",
    )
    assert report_filtered.total_runs == 3
    assert report_filtered.reused_jobs == 1

    # CLI exits 2 on invalid max-age-hours or non-git directory.
    history_file = tmp_path / "runs.jsonl"
    save(history_file, [_run_line(701, sha1, at("10:00"), _lane_job("Studio", at("10:01"), 60))])

    assert main(["--root", str(repo), "--history", str(history_file), "--lanes-config", ".github/ci-lanes.json", "--max-age-hours", "0"]) == 2
    assert "max-age-hours" in capsys.readouterr().err

    not_a_repo = tmp_path / "not-git"
    not_a_repo.mkdir()
    assert main(["--root", str(not_a_repo), "--history", str(history_file), "--input-paths", '["package.json"]', "--lanes", '{"studio":"Studio"}']) == 2
    assert "not a readable Git checkout" in capsys.readouterr().err


def test_overlapping_failure_revokes_older_pass_and_reruns_respect_attempt_rules(tmp_path: Path) -> None:
    """A failure that finishes later revokes an earlier overlapping pass; reruns revoke without proving."""
    repo = _init_repo(tmp_path)
    sha1 = commit(repo, "base")

    # Run 801 created 10:00, finishes FAILING at 10:20.
    # Run 802 created 10:05, finishes PASSING at 10:10 (earlier than 801's failure!).
    # Run 803 created 10:25 -> 801's failure at 10:20 revoked 802's 10:10 pass, so 803 MUST NOT reuse!
    # Run 804 created 10:35 -> reuses 803's fresh pass at 10:26.
    lines = [
        RunLineV1.model_validate(item)
        for item in [
            _run_line(801, sha1, at("10:00"), _lane_job("Studio", at("10:01"), 1140, conclusion="failure"), conclusion="failure"),
            _run_line(802, sha1, at("10:05"), _lane_job("Studio", at("10:06"), 240, conclusion="success")),
            _run_line(803, sha1, at("10:25"), _lane_job("Studio", at("10:26"), 60, conclusion="success")),
            _run_line(804, sha1, at("10:35"), _lane_job("Studio", at("10:36"), 55, conclusion="success")),
        ]
    ]
    report = replay(lines, root=repo, lanes_config=Path(".github/ci-lanes.json"), lanes={"studio": "Studio"})
    assert report.hidden_failures == []
    assert report.reused_jobs == 1
    assert report.saved_runner_seconds == 55.0

    # Manual rerun (attempt 2): a rerun failure revokes prior proof without falsely claiming reuse skipped it,
    # and a rerun pass cannot issue a new reusable proof.
    rerun_lines = [
        RunLineV1.model_validate(item)
        for item in [
            _run_line(811, sha1, at("10:00"), _lane_job("Studio", at("10:01"), 60, conclusion="success", run_attempt=1)),
            _run_line(
                812,
                sha1,
                at("10:10"),
                _lane_job("Studio", at("10:11"), 40, conclusion="failure", run_attempt=2),
                run_attempt=2,
                conclusion="failure",
            ),
            _run_line(
                813,
                sha1,
                at("10:20"),
                _lane_job("Studio", at("10:21"), 50, conclusion="success", run_attempt=2),
                run_attempt=2,
            ),
            _run_line(814, sha1, at("10:30"), _lane_job("Studio", at("10:31"), 70, conclusion="success", run_attempt=1)),
        ]
    ]
    rerun_report = replay(rerun_lines, root=repo, lanes_config=Path(".github/ci-lanes.json"), lanes={"studio": "Studio"})
    assert rerun_report.hidden_failures == []
    assert rerun_report.reused_jobs == 0


def test_same_commit_flaky_hidden_failure_and_changed_files_truncation(tmp_path: Path) -> None:
    """Same-commit hidden failures report empty diff; large diffs cap at MAX_CHANGED_FILES."""
    repo = _init_repo(tmp_path)
    sha1 = commit(repo, "commit 1")

    # 30 undeclared files edited in commit 2 to verify cap at MAX_CHANGED_FILES.
    for index in range(MAX_CHANGED_FILES + 5):
        write(repo, f"shared/mod_{index:02d}.ts", f"export const n = {index};\n")
    sha2 = commit(repo, "many undeclared files")

    # First: same-commit flaky failure.
    flaky_lines = [
        RunLineV1.model_validate(item)
        for item in [
            _run_line(901, sha1, at("10:00"), _lane_job("Studio", at("10:01"), 60, conclusion="success")),
            _run_line(902, sha1, at("10:10"), _lane_job("Studio", at("10:11"), 60, conclusion="failure"), conclusion="failure"),
        ]
    ]
    flaky_report = replay(flaky_lines, root=repo, lanes_config=Path(".github/ci-lanes.json"), lanes={"studio": "Studio"})
    assert len(flaky_report.hidden_failures) == 1
    assert flaky_report.hidden_failures[0].changed_files == []
    assert flaky_report.hidden_failures[0].changed_files_truncated is False
    assert "no committed diff" in flaky_report.render()

    # Second: truncated diff > MAX_CHANGED_FILES.
    many_lines = [
        RunLineV1.model_validate(item)
        for item in [
            _run_line(911, sha1, at("10:00"), _lane_job("Studio", at("10:01"), 60, conclusion="success")),
            _run_line(912, sha2, at("10:10"), _lane_job("Studio", at("10:11"), 60, conclusion="timed_out"), conclusion="timed_out"),
        ]
    ]
    many_report = replay(many_lines, root=repo, lanes_config=Path(".github/ci-lanes.json"), lanes={"studio": "Studio"})
    assert len(many_report.hidden_failures) == 1
    hidden = many_report.hidden_failures[0]
    assert len(hidden.changed_files) == MAX_CHANGED_FILES
    assert hidden.changed_files_truncated is True
    assert f"first {MAX_CHANGED_FILES} shown" in many_report.render()


def test_workflow_auto_inference_rejects_path_traversal_outside_root(tmp_path: Path) -> None:
    """Workflow YAML auto-inference must never read files outside `--root`."""
    repo = _init_repo(tmp_path)
    sha1 = commit(repo, "base")
    # Place a decoy workflow outside the repo root.
    (tmp_path / "outside.yml").write_text("jobs:\n  studio:\n    name: Outside Studio\n", encoding="utf-8")

    lines = [
        RunLineV1.model_validate(
            _run_line(
                951,
                sha1,
                at("10:00"),
                _lane_job("Other Job", at("10:01"), 60),
                workflow_path="../outside.yml",
            )
        )
    ]
    with pytest.raises(ValueError, match="could not infer"):
        replay(lines, root=repo, lane_input_paths=json.dumps({"studio": ["package.json"]}))

