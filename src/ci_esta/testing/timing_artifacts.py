"""GitHub adapter for retained timings. No mutable remote cache or writer lock."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from zipfile import BadZipFile

import httpx

from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.github_outputs import append_outputs
from ci_esta.testing.automatic_timings import learn_merged_observations
from ci_esta.testing.timing_history import Observation
from ci_esta.testing.timing_store import TimingHistory, combine_histories


def artifact_name(key: str) -> str:
    return "ci-esta-history-v1-" + hashlib.sha256(key.encode()).hexdigest()[:32]


def read_histories(client: GitHubActionsClient, key: str, branch: str, max_downloads: int = 20) -> list[TimingHistory]:
    """Read every uncovered writer, skipping ancestors already in a checkpoint.

Concurrent writers have separate artifact IDs. A checkpoint can cover an ID
only after downloading it; readers therefore cannot skip an unseen update.
Exceeding the budget fails without publishing a truncated replacement.
    """
    if max_downloads < 1:
        raise ValueError("history-max-downloads must be positive")
    states: list[TimingHistory] = []
    covered: set[int] = set()
    downloads = 0
    for artifact in client.list_artifacts(artifact_name(key)):
        if artifact.id in covered or not artifact.from_same_repository or artifact.workflow_run is None:
            continue
        run = client.get_run(artifact.workflow_run.id)
        if run.head_branch != branch or run.event not in {"push", "schedule", "workflow_dispatch"}:
            continue
        if run.status != "completed" or run.conclusion != "success":
            continue
        if downloads >= max_downloads:
            raise ValueError("uncovered timing histories exceed history-max-downloads; increase the budget")
        state = TimingHistory.model_validate_json(client.read_single_file_artifact(artifact.id))
        downloads += 1
        if state.key != key:
            raise ValueError("timing artifact key mismatch")
        if (state.producer_run_id, state.producer_attempt) != (run.id, run.run_attempt):
            continue
        states.append(state)
        covered.update(state.covered_artifact_ids)
        covered.add(artifact.id)
    if states:
        states[-1].covered_artifact_ids.update(covered)
    return states


def history_branch() -> str:
    return os.environ.get("INPUT_HISTORY_BRANCH") or json.loads(
        Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")
    )["repository"]["default_branch"]


github_client = GitHubActionsClient.from_environment


def action_histories(client: GitHubActionsClient, key: str) -> list[TimingHistory]:
    return read_histories(client, key, history_branch(), int(os.environ.get("INPUT_HISTORY_MAX_DOWNLOADS", "20")))


def restore() -> None:
    """On unavailable history keep a seed, or create {} for inventory fallback."""
    output = Path(os.environ["INPUT_TIMING_OUTPUT"])
    key = os.environ["INPUT_HISTORY_KEY"]
    restored = False
    client = github_client()
    try:
        states = action_histories(client, key)
        state = combine_histories(states, key, datetime.now(timezone.utc))
        if os.environ.get("INPUT_MERGED_PR_LEARNING", "true") == "true":
            try:
                state = learn_merged_observations(client, state, history_branch(),
                                                  int(os.environ.get("INPUT_HISTORY_MAX_DOWNLOADS", "20")))
            except (ValueError, OSError, BadZipFile, httpx.HTTPError) as exc:
                print(f"::warning::Merged PR timing discovery unavailable ({type(exc).__name__}); retaining checkpoints")
        has_history = bool(states or state.imports)
        # Count retained observations before adding seed-only files. An empty
        # checkpoint must still allow a caller to load its fallback manifest.
        has_observations = bool(state.observations)
        if output.exists() and has_history:
            # A committed seed remains useful for files never measured by this
            # history. Replace all nodes of observed files, never add their cost twice.
            seed = json.loads(output.read_text(encoding="utf-8"))
            measured = {node.split("::", 1)[0] for node in state.observations}
            for node, seconds in seed.items():
                if node.split("::", 1)[0] not in measured:
                    state.observations[node] = Observation(float(seconds), "seed")
            state = TimingHistory.model_validate(state.model_dump())
        if has_history or not output.exists():
            state.export(output)
            restored = has_history and has_observations
        print(f"Restored {len(state.observations)} timing observations from {len(states)} checkpoints "
              f"and {len(state.imports)} admitted merged PR sources")
    except (ValueError, OSError, BadZipFile, httpx.HTTPError) as exc:
        if os.environ.get("INPUT_HISTORY_STRICT", "false") == "true":
            raise
        print(f"::warning::Timing history unavailable ({type(exc).__name__}); retaining seed or inventory fallback")
        if not output.exists():
            TimingHistory(key=key).export(output)
    finally:
        client.close()
    append_outputs(restored=restored)


if __name__ == "__main__":
    restore()
