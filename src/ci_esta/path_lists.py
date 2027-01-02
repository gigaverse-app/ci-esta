"""Hand-written path lists that decide whether a job runs, compared with the files that job runs.

`dorny/paths-filter` turns a list of globs into an output, and a job's `if` reads it. Nothing keeps
that list complete, so a script the job runs can be missing from it: a change to the script then
skips the job. This names those scripts, local actions and called workflows. It says nothing about
data and configuration files, or about files a script opens itself, since those need a judgement.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import Any

import yaml
from pydantic import BaseModel

from ci_esta.workflow_graph import WorkflowGraph, is_workflow, strings
from ci_esta.yaml_io import safe_load_yaml

PATHS_FILTER = re.compile(r"[\w.-]+/paths-filter@", re.IGNORECASE)
#: Files a job executes. A README or a lock file it names may be a cache key, so those are left out.
EXECUTED = frozenset({".bash", ".cjs", ".js", ".mjs", ".php", ".ps1", ".py", ".rb", ".sh", ".ts"})
#: `list == 'true' || github.event_name == 'pull_request'`, in either order: every pull request may run the job
#: whatever the list says. `(event == 'pull_request' || ...) && list` also matches and stays unreported.
PULL_REQUEST = r"github\.event_name\s*==\s*['\"]pull_request['\"]"
ALWAYS_ON_PULL_REQUESTS = re.compile(rf"\|\|\s*\(?\s*{PULL_REQUEST}|{PULL_REQUEST}\s*\)?\s*\|\|")
#: An output read so that the job runs when the list does not match: `list != 'true'`, `!list`.
OUTPUT = r"needs\.[\w-]+\.outputs(?:\.[\w-]+|\[[^\]]*\])"
NEGATED = re.compile(rf"!\s*{OUTPUT}|{OUTPUT}\s*(?:!=\s*['\"]true['\"]|==\s*['\"]false['\"])")
NEVER_RUNS = re.compile(r"&&\s*false\s*(?:\}\}\s*)?$")
BRACES = re.compile(r"\{([^{}]*,[^{}]*)\}")


class PathList(BaseModel):
    """One named filter: its globs, and whether a file must match every glob or any of them."""

    patterns: list[str]
    every: bool = False

    def matches(self, path: str) -> bool:
        return (all if self.every else any)(glob_matches(path, pattern) for pattern in self.patterns)


class UnlistedFiles(BaseModel):
    """A job a path list admits, and the files it runs that the list does not match."""

    workflow: str
    job: str
    files: list[str]


def glob_matches(path: str, pattern: str) -> bool:
    """Whether a filter's glob matches; where fnmatch differs it matches more, so a finding is never invented."""
    if pattern.startswith("!"):
        return not glob_matches(path, pattern[1:])
    if braces := BRACES.search(pattern):
        before, after = pattern[: braces.start()], pattern[braces.end() :]
        return any(glob_matches(path, before + choice + after) for choice in braces[1].split(","))
    return any(fnmatch.fnmatchcase(path, glob) for glob in (pattern, pattern.replace("**/", "")))


def output_read(owner: str, name: str, text: str) -> bool:
    """Whether an expression reads `OWNER.outputs.NAME`, by attribute or by index."""
    return bool(
        re.search(rf"{re.escape(owner)}\.outputs(?:\.{re.escape(name)}(?![\w-])|\[\s*['\"]{re.escape(name)}['\"]\s*\])", text)
    )


def path_lists(graph: WorkflowGraph, job: dict[str, Any]) -> Iterator[tuple[str, PathList]]:
    """Each output of a job that carries a path filter's verdict, with the list behind it."""
    outputs = job.get("outputs") if isinstance(job.get("outputs"), dict) else {}
    for step in job.get("steps") or []:
        if not isinstance(step, dict) or not PATHS_FILTER.match(str(step.get("uses", ""))):
            continue
        options = step.get("with") if isinstance(step.get("with"), dict) else {}
        source = str(options.get("filters", ""))
        # The action also accepts the path of a YAML file that holds the filters.
        text = source if ":" in source else graph.text(source.strip().removeprefix("./"))
        try:
            filters = safe_load_yaml(text or "")
        except yaml.YAMLError:
            continue
        for name, value in (filters if isinstance(filters, dict) else {}).items():
            # `added|modified: 'glob'` narrows a glob to a kind of change; the glob is still the list.
            entries = [glob for item in (value if isinstance(value, list) else [value])
                       for glob in (strings(list(item.values())) if isinstance(item, dict) else strings(item))]
            listed = PathList(patterns=entries, every=options.get("predicate-quantifier") == "every")
            for output, expression in outputs.items():
                if output_read(f"steps.{step.get('id')}", str(name), str(expression)):
                    yield str(output), listed


def unlisted_files(graph: WorkflowGraph) -> list[UnlistedFiles]:
    """Jobs whose path lists miss a script, a local action or a called workflow the job runs."""
    found = []
    for workflow, document in graph.documents.items():
        jobs = {str(name): job for name, job in document["jobs"].items() if isinstance(job, dict)}
        lists = [(f"needs.{name}", output, listed) for name, job in jobs.items()
                 for output, listed in path_lists(graph, job)]
        for name, job in jobs.items():
            condition = NEGATED.sub("", str(job.get("if", "")).strip())
            admitting = [listed for owner, output, listed in lists if output_read(owner, output, condition)]
            if not admitting or ALWAYS_ON_PULL_REQUESTS.search(condition) or NEVER_RUNS.search(condition):
                continue
            missing = sorted(path for path in graph.jobs[(workflow, name)].inputs
                             if path != workflow and executed(path) and not any(item.matches(path) for item in admitting))
            if missing:
                found.append(UnlistedFiles(workflow=workflow, job=name, files=missing))
    return found


def executed(path: str) -> bool:
    file = PurePosixPath(path)
    return file.suffix in EXECUTED or file.name in {"action.yml", "action.yaml"} or is_workflow(path)
