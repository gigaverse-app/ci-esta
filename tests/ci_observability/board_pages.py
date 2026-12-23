"""Jobs and lanes for tests of the sticky's page, in seconds from the start of the run."""

from datetime import datetime, timedelta, timezone

from ci_esta.ci_observability.models import GitHubJobV1, GitHubStepV1

START = datetime(2026, 12, 22, 9, tzinfo=timezone.utc)
HEAD = "a" * 40
SOURCE = {"run_id": 7, "run_attempt": 1, "job_url": "https://github.com/org/repo/actions/runs/7/job/8",
          "completed_at": "2026-12-22T08:01:02Z", "duration_seconds": 110}


def job(name, queued, started=None, ended=None, conclusion="success", *, step=None, job_id=None):
    at = lambda seconds: None if seconds is None else START + timedelta(seconds=seconds)  # noqa: E731
    skipped = conclusion == "skipped"
    return GitHubJobV1(
        id=job_id or abs(hash(name)) % 10**9 + 1, name=name, created_at=at(queued), started_at=at(started),
        completed_at=at(queued if skipped else ended),
        status="completed" if skipped or ended is not None else "in_progress" if started is not None else "queued",
        conclusion=conclusion if skipped or ended is not None else None,
        steps=[GitHubStepV1(number=1, name=step, status="completed", conclusion="failure")] if step else [])


def lane(key, name, reason=None, source=None):
    return {"key": key, "job_name": name, "decision": "execute" if reason else "reused", "reason_code": reason,
            "source": None if reason else source or SOURCE}
