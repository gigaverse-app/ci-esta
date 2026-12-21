"""A GitHub Actions API holding a few runs, answering the REST and GraphQL requests `ci-esta runs` makes."""

import json
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx

from ci_esta.ci_observability.run_history import run_node_id

REPOSITORY = "acme/shop"
REPOSITORY_ID = 8514
CREATED = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
HEAD_SHA = "c" * 40
PAGE_SIZE = 100
RATE_HEADERS = {"x-ratelimit-remaining": "4321", "x-ratelimit-reset": str(int(CREATED.timestamp()))}


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def step(number: int, name: str = "Run tests", conclusion: str = "success") -> dict:
    return {"number": number, "name": name, "status": "completed", "conclusion": conclusion,
            "started_at": stamp(CREATED + timedelta(seconds=number)),
            "completed_at": stamp(CREATED + timedelta(seconds=number + 1))}


def job(job_id: int, name: str = "tests", conclusion: str | None = "success", steps: int = 2, attempt: int = 1) -> dict:
    """A job as REST reports it: skipped jobs have no steps and no runner."""
    ran = conclusion != "skipped"
    return {
        "id": job_id, "name": name, "run_attempt": attempt, "conclusion": conclusion,
        "status": "completed" if conclusion else "in_progress", "created_at": stamp(CREATED),
        "started_at": stamp(CREATED + timedelta(seconds=9)),
        "completed_at": stamp(CREATED + timedelta(seconds=69)) if conclusion else None,
        "labels": ["linux-8-core"] if ran else [], "runner_name": f"runner-{job_id}" if ran else None,
        "steps": [step(number) for number in range(1, steps + 1)] if ran else [],
    }


class ActionsApi:
    """Runs are added newest last. `queries` and `requests` record what each command spent."""

    def __init__(self) -> None:
        self.runs: dict[int, dict] = {}
        self.jobs: dict[int, list[dict]] = {}
        self.reports: dict[int, list[dict]] = {}
        self.queries: Counter[str] = Counter()
        self.batches: list[int] = []
        self.requests: list[str] = []
        self.slow_above: int | None = None
        self.known_ids = True

    def add(self, run_id: int, jobs: list[dict], *, attempt: int = 1, status: str = "completed",
            conclusion: str | None = "success", created: datetime | None = None) -> None:
        created = created or CREATED + timedelta(seconds=run_id)
        self.jobs[run_id] = jobs
        self.runs[run_id] = {
            "id": run_id, "node_id": run_node_id(REPOSITORY_ID, run_id), "name": "CI", "display_title": f"Change {run_id}",
            "path": ".github/workflows/ci.yml", "event": "pull_request", "status": status, "conclusion": conclusion,
            "head_branch": "topic", "head_sha": HEAD_SHA, "run_attempt": attempt, "pull_requests": [{"number": 7}],
            "created_at": stamp(created), "run_started_at": stamp(created),
            "updated_at": stamp(created + timedelta(minutes=attempt)), "repository": {"id": REPOSITORY_ID},
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/graphql":
            return self._graphql(json.loads(request.content))
        self.requests.append(request.url.path)
        return self._rest(request)

    def _rest(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.removeprefix(f"/repos/{REPOSITORY}/actions/").split("/")
        page = int(request.url.params.get("page", 1))
        window = slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE)
        if parts[-1] == "runs":
            since, until = request.url.params["created"].split("..")
            matching = [run for run in self.runs.values() if since <= run["created_at"] <= until]
            newest = sorted(matching, key=lambda run: (run["created_at"], run["id"]), reverse=True)
            # GitHub reports the full count and serves only the first 1,000.
            return self._ok({"total_count": len(newest), "workflow_runs": newest[:1000][window]})
        run_id = int(parts[1])
        if run_id not in self.runs:
            return httpx.Response(404, json={"message": "Not Found"}, headers=RATE_HEADERS)
        if parts[-1] == "jobs":
            assert request.url.params["filter"] == "all"
            return self._ok({"jobs": self.jobs[run_id][window]})
        return self._ok(self.runs[run_id])

    def _graphql(self, body: dict) -> httpx.Response:
        query, variables = body["query"], body["variables"]
        cost = {"rateLimit": {"cost": 1}}
        if "repository(" in query:
            self.queries["repository"] += 1
            return self._ok({"data": {**cost, "repository": {"databaseId": REPOSITORY_ID}}})
        kind = "steps" if "CheckRun{" in query else "jobs" if "checkRuns(" in query else "runs"
        self.queries[kind] += 1
        self.batches.append(len(variables["ids"]))
        assert len(variables["ids"]) <= PAGE_SIZE, "GitHub accepts at most 100 node IDs"
        if self.slow_above is not None and len(variables["ids"]) > self.slow_above:
            return httpx.Response(502, text="<html>502 Bad Gateway</html>")
        nodes = [self._node(kind, identifier, int(variables.get("after") or 0)) for identifier in variables["ids"]]
        errors = [{"type": "NOT_FOUND", "message": "Could not resolve to a node"} for node in nodes if node is None]
        return self._ok({"data": {**cost, "nodes": nodes}, **({"errors": errors} if errors else {})})

    def _node(self, kind: str, identifier: str, after: int) -> dict | None:
        if kind == "steps":
            found = next(job for jobs in self.jobs.values() for job in jobs if f"CR_{job['id']}" == identifier)
            nodes = [{"number": item["number"], **self._timing(item)} for item in found["steps"]]
            return {"steps": self._connection(nodes, after)}
        run = next((run for run in self.runs.values() if self.known_ids and run["node_id"] == identifier), None)
        if run is None:
            return None
        if kind == "runs":
            return {
                "id": identifier, "databaseId": run["id"], "event": run["event"], "createdAt": run["created_at"],
                "updatedAt": run["updated_at"], "workflow": {"name": run["name"]}, "file": {"path": run["path"]},
                "checkSuite": {"status": run["status"].upper(), "conclusion": (run["conclusion"] or "").upper() or None,
                               "branch": {"name": run["head_branch"]}, "commit": {"oid": run["head_sha"]}},
            }
        url = f"https://github.com/{REPOSITORY}"
        checks = [self._check(item, f"{url}/actions/runs/{run['id']}/job/{item['id']}") for item in self.jobs[run["id"]]]
        checks += [self._check(item, f"{url}/runs/{item['id']}") for item in self.reports.get(run["id"], [])]
        return {"checkSuite": {"checkRuns": self._connection(checks, after)}}

    def _check(self, item: dict, url: str) -> dict:
        return {"id": f"CR_{item['id']}", "databaseId": item["id"], "detailsUrl": url, **self._timing(item)}

    @staticmethod
    def _timing(item: dict) -> dict:
        return {"name": item["name"], "status": item["status"].upper(),
                "conclusion": item["conclusion"].upper() if item["conclusion"] else None,
                "startedAt": item["started_at"], "completedAt": item["completed_at"]}

    @staticmethod
    def _connection(nodes: list[dict], after: int) -> dict:
        end = after + PAGE_SIZE
        return {"pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end)}, "nodes": nodes[after:end]}

    @staticmethod
    def _ok(payload: dict) -> httpx.Response:
        return httpx.Response(200, json=payload, headers=RATE_HEADERS)
