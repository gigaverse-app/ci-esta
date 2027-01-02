"""GitHub Actions workflows as graph nodes, for every language CI-esta plans.

A workflow is not a global input. Each job is a node: it runs the lanes its conditions read
(`fromJSON(needs.PLANNER.outputs.lanes).LANE`), or every lane when it is the planner itself, and it
depends on the repository files it executes: paths named in `run`, `with` and local `uses` values,
followed into composite, JavaScript and Docker actions and reusable workflows, plus the files an
executed file declares it reads in a selective-deps manifest or a `gv:test-dependency` comment,
since no command line names what a script opens by path. A changed job selects
its lanes; a changed file selects the lanes of the jobs that depend on it; a change outside `jobs:`
selects every lane the workflow runs. A file no job names, like a pull-request template, selects nothing.
"""

from __future__ import annotations

import ast
import itertools
import json
import posixpath
import re
import shlex
import subprocess
import tomllib
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from selective_deps import DependencyDeclarationError, file_of, is_declaration

from ci_esta.git import git, read_files_at_revision, tracked_files
from ci_esta.testing.dependencies import cached_dependency_edges
from ci_esta.yaml_io import safe_load_yaml

#: `cd DIR && ...` or `cd DIR; ...` before a command.
CHANGE_DIRECTORY = re.compile(r"^\s*cd\s+(['\"]?)([^'\"\s;&|]+)\1\s*(?:&&|;)\s*(.*)$")
#: `uv run --directory DIR`, which runs the command inside DIR.
UV_DIRECTORY = re.compile(r"\buv (?:run )?(?:--[\w-]+(?:[ =]\S+)? )*?--directory[ =](['\"]?)([^'\"\s]+)\1")

WORKFLOWS = ".github/workflows/"
#: A lane read from the planner's JSON output, by attribute or by index, with or without a fallback
#: for a planner that produced none (`fromJSON(needs.plan.outputs.lanes || '{}').tests`).
LANE_REFERENCE = re.compile(
    r"needs\.([A-Za-z_][A-Za-z0-9_-]*)\.outputs\.lanes\s*(?:\|\|\s*(?:'[^']*'|\"[^\"]*\")\s*)?\)\s*"
    r"(?:\.\s*([A-Za-z_][A-Za-z0-9_]*)|\[\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\])"
)
#: A job other jobs read lanes from: the planner. Its change can change every lane.
PLANNER_REFERENCE = re.compile(r"needs\.([A-Za-z_][A-Za-z0-9_-]*)\.outputs\.lanes\b")
#: A repository path inside a command line, an input or an action reference.
PATH_TOKEN = re.compile(r"[A-Za-z0-9_.@+\-]+(?:/[A-Za-z0-9_.@+\-]+)+|[A-Za-z0-9_\-]+\.[A-Za-z0-9]+")
#: A line whose comment declares a file the script reads: pytest-selective's declaration syntax.
DECLARATION_LINE = re.compile(r"^\s*(?:#|//)(.*gv:test-dependency.*)$")
#: Where an action refers to its own files.
ACTION_PATH = re.compile(r"(?:\$\{\{\s*github\.action_path\s*\}\}|\$\{?GITHUB_ACTION_PATH\}?)/([^\s'\"`;|&)]+)")
ALL = "*"
#: `python -m MODULE` or `"$INTERPRETER" -m MODULE`: the job runs that module and everything it imports.
#: Only a module that resolves to a repository file counts, so `git commit -m` and the like match nothing.
PYTHON_MODULE = re.compile(r"(?:python\w*|\$\{?[A-Za-z_]\w*\}?)\b[^\n;&|]*?\s-m\s+([A-Za-z_][\w.]*)", re.IGNORECASE)
#: A dotted module name passed to a wrapper (`bash run.sh pkg.tool`); kept only if it is a repository module.
DOTTED_NAME = re.compile(r"(?<![\w.$/{-])([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+)(?![\w./}-])")
#: A shell variable reference: `$NAME` or `${NAME}`.
VARIABLE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
#: An action input inside a composite action's step.
INPUT_EXPRESSION = re.compile(r"\$\{\{\s*inputs\.([A-Za-z0-9_-]+)\s*\}\}")
#: Inputs of another repository's action that hold a command (`pytest-command`, `run`, `script`).
COMMAND_INPUT = re.compile(r"(?:^|-)(?:command|run|script)s?$")
#: Actions that run the repository's Bun tests from an inventory they discover.
BUN_TEST_ACTIONS = re.compile(r"/actions/run-bun-tests@")
#: Actions that run the repository's Cargo tests from workspace metadata.
CARGO_TEST_ACTIONS = re.compile(r"/actions/run-cargo-tests@")
class PackageKind(StrEnum):
    """Package ecosystems whose build inputs CI-esta resolves."""

    PYTHON = "python"
    NODE = "node"


#: Commands that build, check, install or publish the repository's own package, keyed by ecosystem.
PYTHON_PACKAGE_COMMANDS = re.compile(
    r"\buv build\b|\bpython3? -m build\b|\bpip wheel\b|\b(?:hatch|poetry|pdm|flit) build\b"
    r"|\btwine (?:check|upload)\b|\bpip install (?:-e )?\.(?:\[|\s|$)|pypa/gh-action-pypi-publish"
)
NODE_PACKAGE_COMMANDS = re.compile(r"\b(?:npm|pnpm|yarn) (?:pack|publish)\b|\bbun (?:pm pack|publish)\b")
PACKAGE_COMMANDS: dict[PackageKind, re.Pattern[str]] = {
    PackageKind.PYTHON: PYTHON_PACKAGE_COMMANDS,
    PackageKind.NODE: NODE_PACKAGE_COMMANDS,
}
#: Shell script extensions whose commands can also set Node packaging target directories.
SHELL_SCRIPT_EXTENSIONS = frozenset({".sh", ".bash", ".zsh", ".ksh", ".ps1", ".bat", ".cmd"})
#: File extensions scanned for indirect packaging commands when executed by a workflow job.
SCRIPT_EXTENSIONS = SHELL_SCRIPT_EXTENSIONS | {".py", ".js", ".mjs", ".cjs", ".ts"}
#: `package.json` lifecycle scripts executed automatically by `npm`/`pnpm`/`yarn`/`bun` pack or publish.
NODE_LIFECYCLE_SCRIPTS = frozenset({
    "prepack", "prepare", "pack", "postpack", "prepublish", "prepublishOnly", "publish", "postpublish",
})
#: Named package.json script invocations (`npm run X`, `pnpm run X`, `bun run X`, `yarn [run] X`).
NPM_RUN_SCRIPT = re.compile(r"\b(?:npm|pnpm|bun)\s+run\s+([A-Za-z0-9_.:-]+)|\byarn\s+(?:run\s+)?([A-Za-z0-9_.:-]+)")
#: Node pack/publish flags that take a following argument value rather than a target directory.
NODE_PACK_VALUED_FLAGS = frozenset({
    "--access", "--tag", "--otp", "--registry", "--pack-destination", "--destination", "-o", "--out",
})
#: A `cd` into a variable, home or absolute path whose repository directory cannot be resolved statically.
DYNAMIC_CD = re.compile(r"(?:^|[\s;&|(])cd\s+['\"]?(?:[$~/])")
#: Checkout `repository:` expressions that provably refer to this repository.
_SELF_EXPR = r"(?:github\.repository|github\.event\.pull_request\.head\.repo\.full_name)"
SELF_REPOSITORY = re.compile(rf"^\$\{{\{{\s*{_SELF_EXPR}(?:\s*\|\|\s*{_SELF_EXPR})*\s*\}}\}}$")


def _non_comment_lines(texts: list[str]) -> list[str]:
    return [line for text in texts for line in text.splitlines() if not line.lstrip().startswith(("#", "//"))]


def _script_lines(path: str, text: str) -> list[str]:
    if path.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError:
            pass
        else:
            doc_lines: set[int] = set()
            for node in ast.walk(tree):
                if (
                    isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    start = node.body[0].lineno
                    doc_lines.update(range(start, (node.body[0].end_lineno or start) + 1))
            return [
                line
                for lineno, line in enumerate(text.splitlines(), 1)
                if lineno not in doc_lines and not line.lstrip().startswith("#")
            ]
    return _non_comment_lines([text])


def _package_kinds(texts: list[str], *, already_filtered: bool = False) -> set[PackageKind]:
    lines = texts if already_filtered else _non_comment_lines(texts)
    return {kind for kind, pattern in PACKAGE_COMMANDS.items() if any(pattern.search(line) for line in lines)}


def _is_script(path: str, text: str) -> bool:
    return PurePosixPath(path).suffix.lower() in SCRIPT_EXTENSIONS or text.startswith("#!")


def _is_shell_script(path: str, text: str) -> bool:
    if PurePosixPath(path).suffix.lower() in SHELL_SCRIPT_EXTENSIONS:
        return True
    first = text.splitlines()[0] if text.startswith("#!") else ""
    return any(shell in first for shell in ("sh", "bash", "zsh", "ksh"))


def join_shell_lines(text: str) -> list[str]:
    """Join POSIX shell backslash line continuations without continuing `#` comment lines."""
    joined_lines: list[str] = []
    pending = ""
    for raw in text.splitlines():
        if not pending and raw.lstrip().startswith("#"):
            joined_lines.append(raw)
            continue
        if raw.endswith("\\"):
            pending += raw[:-1] + " "
        else:
            joined_lines.append(pending + raw)
            pending = ""
    if pending:
        joined_lines.append(pending)
    return joined_lines


def _shell_lines(command: str, directory: str | None, *, dynamic: bool = False) -> list[tuple[str, str | None, bool]]:
    """Resolve shell lines in `directory`, flagging lines affected by a dynamic `cd` (`$`, `~`, `/`)."""
    found: list[tuple[str, str | None, bool]] = []
    for raw_line in join_shell_lines(command):
        stripped = raw_line.strip()
        if stripped.startswith("cd ") and not any(token in raw_line for token in ("&&", ";", "|")):
            target = stripped[3:].strip().strip("\"'")
            if target.startswith(("$", "~", "/")):
                dynamic = True
            else:
                directory = joined(directory, target)
            continue
        line_dynamic = dynamic or bool(DYNAMIC_CD.search(raw_line))
        line, current = command_context(raw_line, directory)
        found.append((line, current, line_dynamic))
    return found


def _node_pack_targets(line: str, directory: str | None, directories: set[str]) -> set[str]:
    match = NODE_PACKAGE_COMMANDS.search(line)
    if match is None:
        return set()
    tail = line[match.end() :].split("&&", 1)[0].split("||", 1)[0].split(";", 1)[0].split("|", 1)[0].split(")", 1)[0]
    try:
        words = shlex.split(tail)
    except ValueError:
        words = tail.split()
    targets: set[str] = set()
    skip = False
    for word in words:
        if skip:
            skip = False
            continue
        if word in NODE_PACK_VALUED_FLAGS:
            skip = True
            continue
        if word.startswith("-") or word.startswith(("$", "~", "/")) or word.endswith((".tgz", ".tar.gz")):
            continue
        target = joined(directory, word)
        if target is None or target in directories or word.startswith(("./", "../")) or word == ".":
            targets.add(target or "")
    if targets:
        return targets
    return {directory or ""} if directory is None or directory in directories else set()


def lane_references(text: str, planner: str | None = None) -> set[str]:
    """Lanes an expression reads from a planner's `lanes` output (any planner when None)."""
    return {match[1] or match[2] for match in LANE_REFERENCE.findall(text) if planner is None or match[0] == planner}


@dataclass
class Job:
    """One workflow job: the lanes it runs and the repository files it executes."""

    lanes: set[str] = field(default_factory=set)
    inputs: set[str] = field(default_factory=set)
    #: Package ecosystems the job builds, checks, installs or publishes.
    package_kinds: set[PackageKind] = field(default_factory=set)
    #: Repository directories where the job runs Node packaging commands (`""` for the root).
    node_package_dirs: set[str] = field(default_factory=set)
    #: The lanes the job-level condition reads; a step's own condition gates only that step.
    job_lanes: set[str] = field(default_factory=set)
    #: Python modules the job runs (`python -m X`, a console script), directly or through its local actions.
    modules: set[str] = field(default_factory=set)
    #: Raw inputs that select the job without contributing their own dependency edges.
    content_inputs: set[str] = field(default_factory=set)


def strings(value: Any) -> list[str]:
    """Every string inside a parsed YAML value, keys included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for key, item in value.items() for text in (*strings(key), *strings(item))]
    if isinstance(value, list):
        return [text for item in value for text in strings(item)]
    return []


def job_needs(job: Any) -> list[str]:
    """A job's `needs`, which YAML allows as one string or a list."""
    needs = job.get("needs", []) if isinstance(job, dict) else []
    return [needs] if isinstance(needs, str) else [str(need) for need in needs] if isinstance(needs, list) else []


def prerequisites(needs: dict[str, list[str]], roots: list[str]) -> set[str]:
    """The roots and every job they wait for, transitively: the jobs whose failure can reach a gate."""
    reached: set[str] = set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name not in reached and name in needs:
            reached.add(name)
            pending.extend(needs[name])
    return reached


def _raw_working_directory(document: dict[str, Any], job: Any, step: Any) -> str | None:
    for owner in (step, job, document):
        if not isinstance(owner, dict):
            continue
        value = owner.get("working-directory") if owner is step else None
        if value is None:
            defaults = owner.get("defaults")
            run = defaults.get("run") if isinstance(defaults, dict) else None
            value = run.get("working-directory") if isinstance(run, dict) else None
        if isinstance(value, str):
            return value
    return None


def working_directory(document: dict[str, Any], job: Any, step: Any) -> str | None:
    """The repository directory a step's `run` executes in: the step's, the job's or the workflow's default."""
    value = _raw_working_directory(document, job, step)
    if value is None or "${{" in value:
        return None
    return posixpath.normpath(value.strip().removeprefix("./"))


def run_steps(document: dict[str, Any], job: Any) -> list[tuple[str, str | None]]:
    """Each `run` command of a job, with the repository directory it executes in (None for the root)."""
    steps = job.get("steps") if isinstance(job, dict) else None
    found = []
    for step in steps if isinstance(steps, list) else []:
        if isinstance(step, dict) and isinstance(step.get("run"), str):
            directory = working_directory(document, job, step)
            found.append((step["run"], None if directory in {None, "."} else directory))
    return found


def directory_of(value: object) -> str | None:
    """A repository directory from a `working-directory` value; None for the root or a run-time expression."""
    if not isinstance(value, str) or "${{" in value:
        return None
    directory = posixpath.normpath(value.strip().removeprefix("./"))
    return None if directory == "." else directory


def _has_dynamic_working_directory(document: dict[str, Any], job: Any, step: Any) -> bool:
    value = _raw_working_directory(document, job, step)
    return value is not None and "${{" in value


def _is_self_repository(repository: object) -> bool:
    return not repository or (isinstance(repository, str) and bool(SELF_REPOSITORY.match(repository.strip())))


def _checkout_paths(job: Any, *, foreign: bool) -> list[str]:
    steps = job.get("steps") if isinstance(job, dict) else None
    found = []
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict) or not str(step.get("uses", "")).startswith("actions/checkout@"):
            continue
        options = step.get("with") if isinstance(step.get("with"), dict) else {}
        is_self = _is_self_repository(options.get("repository"))
        if (not is_self if foreign else is_self) and (directory := directory_of(options.get("path"))):
            found.append(directory)
    return found


def self_checkouts(job: Any) -> list[str]:
    """Directories where a job checks out this same repository under a subdirectory `path:`."""
    return _checkout_paths(job, foreign=False)


def foreign_checkouts(job: Any) -> list[str]:
    """Directories where a job checks out another repository; commands there run its files, not ours."""
    return _checkout_paths(job, foreign=True)


def checkout_relative(directory: str | None, checkouts: list[str]) -> str | None:
    """Strip a self-checkout `path:` prefix so paths resolve against this repository's root."""
    if directory is None:
        return None
    for root in checkouts:
        if directory == root:
            return None
        if directory.startswith(root + "/"):
            return directory[len(root) + 1 :]
    return directory


def local_actions(job: Any) -> list[str]:
    """Directories of the local actions a job's steps use, the repository root included (`uses: ./`)."""
    steps = job.get("steps") if isinstance(job, dict) else None
    return [
        posixpath.normpath(step["uses"].removeprefix("./") or ".")
        for step in (steps if isinstance(steps, list) else [])
        if isinstance(step, dict) and isinstance(step.get("uses"), str) and step["uses"].startswith("./")
    ]


def expanded_runs(runs: Any) -> list[str]:
    """A composite action's `run` commands with their step's `env` values substituted.

    Actions alias their own directory (`SHARED_ACTION_PATH: ${{ github.action_path }}`) or a script in it
    (`HELPER: ${{ github.action_path }}/../../scripts/helper.py`); substituted, those paths resolve.
    """
    steps = runs.get("steps") if isinstance(runs, dict) else None
    found = []
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict) or not isinstance(step.get("run"), str):
            continue
        env = (
            {str(key): str(value) for key, value in (step.get("env") or {}).items()}
            if isinstance(step.get("env"), dict)
            else {}
        )
        if env:
            found.append(VARIABLE.sub(lambda match: env.get(match[1], match[0]), step["run"]))
    return found


def is_workflow(path: str) -> bool:
    return path.startswith(WORKFLOWS) and PurePosixPath(path).suffix.lower() in {".yml", ".yaml"}


def inside(directory: str, relative: str) -> str:
    """A path relative to a repository directory, as a repository path."""
    return posixpath.normpath(f"{directory}/{relative.removeprefix('./')}")


def joined(directory: str | None, path: str) -> str | None:
    """`path` read from `directory`, as a repository path; None for the root."""
    if path.startswith(("$", "~", "/")):
        return directory
    value = inside(directory or ".", path)
    return None if value == "." else value


def command_context(line: str, directory: str | None) -> tuple[str, str | None]:
    """A command and its directory after literal shell/uv directory overrides."""
    while match := CHANGE_DIRECTORY.match(line):
        directory, line = joined(directory, match[2]), match[3]
    if match := UV_DIRECTORY.search(line):
        directory = joined(directory, match[2])
        # Consume the override so callers can safely normalize an already-normalized command.
        start, end = match.span()
        line = line[:start] + "uv run " + line[end:].lstrip()
    return line, directory


def command_lines(commands: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    """Resolve each shell line in its step's directory, retaining literal standalone `cd` changes."""
    return [(line, current) for command, directory in commands for line, current, _ in _shell_lines(command, directory)]


def read_file(repo: Path, revision: str | None, path: str) -> str:
    """A tracked file's text at a revision, or as the checkout has it when the revision is None."""
    if revision is None:
        return (repo / path).read_text(encoding="utf-8", errors="surrogateescape")
    return git(repo, "show", f"{revision}:{path}")


def _parse_workflow(text: str, revision: str | None, path: str) -> dict[str, Any]:
    try:
        document = safe_load_yaml(text)
    except yaml.YAMLError as error:
        raise ValueError(f"{path} at {revision} contains invalid YAML") from error
    if not isinstance(document, dict) or not isinstance(document.get("jobs"), dict):
        raise ValueError(f"{path} at {revision} is not a workflow with a jobs mapping")
    return document


def load_workflow(repo: Path, revision: str | None, path: str) -> dict[str, Any]:
    return _parse_workflow(read_file(repo, revision, path), revision, path)


def observes_completion(document: dict[str, Any]) -> bool:
    """The workflow runs after another workflow completes, with optional manual dispatch."""
    events = document.get("on", document.get(True))
    if not isinstance(events, dict) or events.keys() - {"workflow_run", "workflow_dispatch"}:
        return False
    subscription = events.get("workflow_run")
    return isinstance(subscription, dict) and subscription.get("types") == ["completed"]


def downstream_workflow_edit(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """A completion observer, or edits strictly after a terminal validation gate."""
    if observes_completion(before) and observes_completion(after):
        return True
    old, new = before.get("jobs"), after.get("jobs")
    if not isinstance(old, dict) or not isinstance(new, dict) or old.keys() != new.keys():
        return False
    if before != {**after, "jobs": old}:
        return False
    changed = [name for name in old if old[name] != new[name]]
    if len(changed) != 1:
        return False
    name = changed[0]
    a, b = old[name], new[name]
    if not isinstance(a, dict) or not isinstance(b, dict) or not job_needs(a):
        return False
    if any(name in job_needs(job) for job in new.values()):
        return False
    steps, updated = a.get("steps"), b.get("steps")
    if not isinstance(steps, list) or not isinstance(updated, list) or a != {**b, "steps": steps}:
        return False
    for index, step in enumerate(steps):
        if isinstance(step, dict) and str(step.get("uses", "")).startswith("gigaverse-app/ci-esta/actions/validation-gate@"):
            return steps[:index + 1] == updated[:index + 1]
    return False


_PRELOAD_BASENAMES = frozenset({
    "action.yml",
    "action.yaml",
    "pyproject.toml",
    "pytest.ini",
    ".pytest.ini",
    "setup.cfg",
    "tox.ini",
})


class WorkflowGraph:
    """The jobs of every workflow at one revision, or in the checkout (None), with the files each executes."""

    _REVISION_CACHE_MAX = 16
    _revision_cache: OrderedDict[tuple[Path, str], WorkflowGraph] = OrderedDict()

    @classmethod
    def clear_revision_cache(cls) -> None:
        """Clear the bounded in-process cache of immutable revision graphs."""
        cls._revision_cache.clear()

    @classmethod
    def for_revision(cls, repo: Path, revision: str | None) -> WorkflowGraph:
        """Return a cached graph for an immutable Git revision (never caches checkout ``None``)."""
        if revision is None:
            return cls(repo, None)
        try:
            tree = git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{tree}}").strip()
        except subprocess.CalledProcessError:
            return cls(repo, revision)
        resolved_repo = repo.resolve()
        key = (resolved_repo, tree)
        cached = cls._revision_cache.get(key)
        if cached is not None:
            cls._revision_cache.move_to_end(key)
            return cached
        graph = cls(resolved_repo, tree)
        cls._revision_cache[key] = graph
        if len(cls._revision_cache) > cls._REVISION_CACHE_MAX:
            cls._revision_cache.popitem(last=False)
        return graph

    def __init__(self, repo: Path, revision: str | None) -> None:
        self.repo = repo
        self.revision = revision
        if revision is None:
            self.files = {path for path in tracked_files(repo) if (repo / path).is_file()}
        else:
            listing = git(repo, "ls-tree", "-r", "-z", "--name-only", revision)
            self.files = {path for path in listing.split("\0") if path}
        self.directories = {str(parent) for path in self.files for parent in PurePosixPath(path).parents}
        self._texts: dict[str, str | None] = {}
        self._action_docs: dict[str, Any] = {}
        self._script_package_kinds: dict[str, set[PackageKind]] = {}
        self.documents: dict[str, dict[str, Any]] = {}
        self.declarations: dict[str, set[str]] = {}
        #: Each local action's metadata and the commands its `runs` holds.
        self.action_texts: dict[str, list[str]] = {}
        sorted_files = sorted(self.files)
        workflow_paths = [path for path in sorted_files if is_workflow(path)]
        self._declaration_paths = [path for path in sorted_files if is_declaration(path)]
        static_paths = [
            *workflow_paths,
            *self._declaration_paths,
            *(path for path in sorted_files if PurePosixPath(path).name in _PRELOAD_BASENAMES),
        ]
        self._preload(static_paths)
        #: The repository's console scripts (`[project.scripts]`), name to module.
        self.scripts = self.console_scripts()
        self._script_patterns = [
            (re.compile(rf"(?:^|[\s;&|(`'\"]){re.escape(name)}(?=[\s;&|)`'\"]|$)", re.MULTILINE), module)
            for name, module in self.scripts.items()
        ]
        for path in workflow_paths:
            self.documents[path] = self._load_workflow(path)
        # Preload likely referenced repository files across all workflows and local actions in one batch.
        referenced_candidates: list[str] = []
        for path in static_paths:
            if not (is_workflow(path) or PurePosixPath(path).name in {"action.yml", "action.yaml"}):
                continue
            text = self._texts.get(path)
            if not text:
                continue
            for token in PATH_TOKEN.findall(text):
                candidate = token.removeprefix("./").rstrip(".,")
                if candidate in self.files and candidate not in self._texts:
                    referenced_candidates.append(candidate)
        self._preload(referenced_candidates)
        self.jobs: dict[tuple[str, str], Job] = {}
        for path in workflow_paths:
            document = self.documents[path]
            for name, job in document["jobs"].items():
                self.jobs[(path, str(name))] = self.describe(document, job)
            # The planner is the job whose `lanes` output other jobs read, or that declares one; using a
            # planning action to test it (a smoke job) does not make a job the planner.
            read = {match for text in strings(document["jobs"]) for match in PLANNER_REFERENCE.findall(text)}
            for name, job in document["jobs"].items():
                outputs = job.get("outputs") if isinstance(job, dict) else None
                if str(name) in read or (isinstance(outputs, dict) and "lanes" in outputs):
                    self.jobs[(path, str(name))].lanes = {ALL}
                    self.jobs[(path, str(name))].job_lanes = {ALL}

    def _preload(self, paths: Iterable[str]) -> None:
        missing = [path for path in dict.fromkeys(paths) if path not in self._texts and path in self.files]
        if not missing:
            return
        if self.revision is None:
            for path in missing:
                try:
                    self._texts[path] = (self.repo / path).read_text(encoding="utf-8", errors="surrogateescape")
                except OSError:
                    self._texts[path] = None
            return
        self._texts.update(read_files_at_revision(self.repo, self.revision, missing))

    def _load_workflow(self, path: str) -> dict[str, Any]:
        text = self.text(path)
        if text is None:
            if self.revision is None:
                raise FileNotFoundError(self.repo / path)
            raise subprocess.CalledProcessError(128, ["git", "show", f"{self.revision}:{path}"])
        return _parse_workflow(text, self.revision, path)

    def _load_action_doc(self, metadata: str) -> Any:
        if metadata not in self._action_docs:
            self._action_docs[metadata] = safe_load_yaml(self.text(metadata) or "") or {}
        return self._action_docs[metadata]

    def text(self, path: str) -> str | None:
        if path in self._texts:
            return self._texts[path]
        if self.revision is not None and path not in self.files:
            return None
        try:
            content: str | None = read_file(self.repo, self.revision, path)
        except (OSError, subprocess.CalledProcessError):
            content = None
        self._texts[path] = content
        return content

    def describe(self, document: dict[str, Any], job: Any, seen: set[str] | None = None) -> Job:
        texts = strings(job)
        lanes = {lane for text in texts for lane in lane_references(text)}
        # A run's paths belong to its working directory, never to a same-named root file.
        # Keep non-command settings (env, action inputs) in the repository's coordinate system.
        metadata = dict(job) if isinstance(job, dict) else {}
        metadata["steps"] = [
            {key: value for key, value in step.items() if key != "run"}
            for step in metadata.get("steps", [])
            if isinstance(step, dict)
        ]
        seen = set() if seen is None else seen
        inputs = self.references(strings(metadata), seen)
        content_inputs: set[str] = set()
        from pytest_selective.impact_graph import within

        foreign = foreign_checkouts(job)
        self_dirs = self_checkouts(job)
        commands = []
        node_package_dirs: set[str] = set()
        script_dirs: dict[str, str | None] = {}
        steps = job.get("steps") if isinstance(job, dict) else None
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                continue
            dynamic_dir = _has_dynamic_working_directory(document, job, step)
            raw_dir = working_directory(document, job, step)
            step_dir = None if raw_dir in {None, "."} else raw_dir
            for command, directory, line_dynamic in _shell_lines(step["run"], step_dir, dynamic=dynamic_dir):
                if any(within(directory or ".", path) for path in foreign):
                    continue
                mapped_dir = checkout_relative(directory, self_dirs)
                if not line_dynamic and not command.lstrip().startswith("#") and NODE_PACKAGE_COMMANDS.search(command):
                    node_package_dirs |= _node_pack_targets(command, mapped_dir, self.directories)
                commands.append(command)
                referenced = self.references([command], seen, working_dir=mapped_dir)
                inputs |= referenced
                for path in referenced:
                    script_dirs.setdefault(path, mapped_dir)
        package_kinds = _package_kinds(texts)
        # Only `uses` executes a reusable workflow. Reading its YAML is a direct input.
        uses = job.get("uses") if isinstance(job, dict) else None
        if isinstance(uses, str) and uses.startswith("./"):
            called = checkout_relative(uses.removeprefix("./"), self_dirs) or uses.removeprefix("./")
            if is_workflow(called) and called not in seen:
                seen.add(called)
                called_inputs, called_contents, called_kinds, called_node_dirs = self.reusable(called, seen)
                inputs |= called_inputs
                content_inputs |= called_contents
                package_kinds |= called_kinds
                node_package_dirs |= called_node_dirs
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict) or not isinstance(step.get("uses"), str) or not step["uses"].startswith("./"):
                continue
            raw_action = posixpath.normpath(step["uses"].removeprefix("./") or ".")
            action_dir = checkout_relative(raw_action, self_dirs) or "."
            if action_dir not in seen:
                seen.add(action_dir)
                inputs |= self.action(action_dir, seen)
            options = step.get("with") if isinstance(step.get("with"), dict) else {}
            for command, directory in self.composite_commands(action_dir, options):
                for line, line_dir, line_dynamic in _shell_lines(command, directory):
                    if not line_dynamic and not line.lstrip().startswith("#") and NODE_PACKAGE_COMMANDS.search(line):
                        mapped_dir = checkout_relative(line_dir, self_dirs)
                        node_package_dirs |= _node_pack_targets(line, mapped_dir, self.directories)
        declared, contents = self.declared_inputs(inputs)
        inputs |= declared
        content_inputs |= contents
        condition = job.get("if") if isinstance(job, dict) else None
        job_lanes = lane_references(str(condition)) if condition is not None else set()
        action_texts = [text for path in sorted(inputs) for text in self.action_texts.get(path, [])]
        package_kinds |= _package_kinds(action_texts)
        for path in sorted(inputs):
            if is_workflow(path) or not (text := self.text(path)) or not _is_script(path, text):
                continue
            kinds = self._cached_script_package_kinds(path, text)
            package_kinds |= kinds
            if _is_shell_script(path, text) and (PackageKind.NODE in kinds or "pack" in text or "publish" in text):
                lines = _script_lines(path, text)
                for line, line_dir, line_dynamic in _shell_lines("\n".join(lines), script_dirs.get(path)):
                    if not line_dynamic and NODE_PACKAGE_COMMANDS.search(line):
                        node_package_dirs |= _node_pack_targets(line, line_dir, self.directories)
        if PackageKind.NODE in package_kinds:
            script_kinds, lifecycle_inputs = self._node_manifest_scripts(node_package_dirs, seen)
            package_kinds |= script_kinds
            if lifecycle_inputs:
                inputs |= lifecycle_inputs
                extra_declared, extra_contents = self.declared_inputs(lifecycle_inputs)
                inputs |= extra_declared
                content_inputs |= extra_contents
        commands += [*strings(metadata), *action_texts]
        return Job(
            lanes=lanes,
            inputs=inputs,
            package_kinds=package_kinds,
            node_package_dirs=node_package_dirs,
            job_lanes=job_lanes & lanes or lanes,
            modules=self.modules(commands),
            content_inputs=content_inputs,
        )

    def _node_manifest_scripts(self, node_dirs: set[str], seen: set[str]) -> tuple[set[PackageKind], set[str]]:
        """Inspect `package.json` scripts for indirect packaging commands and lifecycle script inputs."""
        if node_dirs:
            manifests = [
                posixpath.join(directory, "package.json")
                for directory in sorted(node_dirs)
                if posixpath.join(directory, "package.json") in self.files
            ]
        else:
            manifests = [
                path
                for path in sorted(self.files)
                if posixpath.basename(path) == "package.json" and "node_modules/" not in path
            ]
        self._preload(manifests)
        found_kinds: set[PackageKind] = set()
        found_inputs: set[str] = set()
        for manifest in manifests:
            try:
                document = json.loads(self.text(manifest) or "{}")
            except json.JSONDecodeError:
                continue
            scripts = document.get("scripts") if isinstance(document, dict) else None
            if not isinstance(scripts, dict):
                continue
            manifest_dir = posixpath.dirname(manifest) or None
            for command in scripts.values():
                if not isinstance(command, str):
                    continue
                found_kinds |= _package_kinds([command])
                for ref in sorted(self.references([command], set(seen), working_dir=manifest_dir)):
                    if not is_workflow(ref) and (text := self.text(ref)) and _is_script(ref, text):
                        found_kinds |= self._cached_script_package_kinds(ref, text)
            pending = [name for name in NODE_LIFECYCLE_SCRIPTS if isinstance(scripts.get(name), str)]
            visited: set[str] = set()
            while pending:
                name = pending.pop()
                if name in visited:
                    continue
                visited.add(name)
                command = scripts[name]
                found_inputs |= self.references([command], set(seen), working_dir=manifest_dir)
                for match in NPM_RUN_SCRIPT.findall(command):
                    callee = match[0] or match[1]
                    if callee in scripts and isinstance(scripts[callee], str) and callee not in visited:
                        pending.append(callee)
        return found_kinds, found_inputs

    def console_scripts(self) -> dict[str, str]:
        """Every tracked project's `[project.scripts]`, as name to module."""
        found: dict[str, str] = {}
        for path in sorted(path for path in self.files if PurePosixPath(path).name == "pyproject.toml"):
            try:
                project = tomllib.loads(self.text(path) or "").get("project", {})
            except tomllib.TOMLDecodeError:
                continue
            scripts = project.get("scripts") if isinstance(project, dict) else None
            for name, target in (scripts if isinstance(scripts, dict) else {}).items():
                found[str(name)] = str(target).split(":", 1)[0].strip()
        return found

    def _cached_script_package_kinds(self, path: str, text: str) -> set[PackageKind]:
        cached = self._script_package_kinds.get(path)
        if cached is None:
            # Skip AST/comment filtering when no packaging command appears anywhere in the raw text.
            if not any(pattern.search(text) for pattern in PACKAGE_COMMANDS.values()):
                cached = set()
            else:
                cached = _package_kinds(_script_lines(path, text), already_filtered=True)
            self._script_package_kinds[path] = cached
        return cached

    def modules(self, commands: list[str]) -> set[str]:
        """Python modules `commands` run: `python -m X`, or a console script of this repository."""
        found = {match for text in commands for match in (*PYTHON_MODULE.findall(text), *DOTTED_NAME.findall(text))}
        for script, module in self._script_patterns:
            if any(script.search(text) for text in commands):
                found.add(module)
        return found

    def references(
        self, texts: list[str], seen: set[str], action_dir: str | None = None, *, working_dir: str | None = None
    ) -> set[str]:
        """Repository files named in `texts`, followed through local actions and reusable workflows."""
        found: set[str] = set()
        candidates = [token.removeprefix("./") for text in texts for token in PATH_TOKEN.findall(text)]
        if working_dir is not None:
            candidates = [inside(working_dir, candidate) for candidate in candidates]
        if action_dir is not None:
            candidates += [inside(action_dir, relative) for text in texts for relative in ACTION_PATH.findall(text)]
        for candidate in candidates:
            candidate = candidate.rstrip(".,")
            if candidate in self.files:
                found.add(candidate)
            elif candidate in self.directories and candidate not in seen:
                seen.add(candidate)
                found |= self.action(candidate, seen)
        return found

    def commands(self, workflow: str, name: str) -> list[tuple[str, str | None]]:
        """Each command a job runs, with the repository directory it runs in (None for the root).

        Its own `run` steps; the `run` steps of local composite actions it uses, with their inputs
        filled in; command-valued inputs of other actions (`pytest-command`); and `bun test` for an
        action that runs the repository's Bun tests. Commands inside another repository's checkout
        are left out.
        """
        document = self.documents[workflow]
        job = document["jobs"][name]
        found = run_steps(document, job)
        steps = job.get("steps") if isinstance(job, dict) else None
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict) or not isinstance(step.get("uses"), str):
                continue
            uses = step["uses"]
            options = step.get("with") if isinstance(step.get("with"), dict) else {}
            directory = directory_of(options.get("working-directory"))
            if BUN_TEST_ACTIONS.search(uses):
                found.append(("bun test", directory))
            elif CARGO_TEST_ACTIONS.search(uses):
                manifest = directory_of(options.get("manifest-path"))
                manifest_dir = posixpath.dirname(manifest) if manifest else None
                cargo_dir = manifest_dir if manifest_dir and manifest_dir != "." else directory
                found.append(("cargo nextest run", cargo_dir))
            elif uses.startswith("./"):
                found.extend(self.composite_commands(posixpath.normpath(uses.removeprefix("./") or "."), options))
            else:
                found.extend(
                    (value, directory)
                    for key, value in options.items()
                    if isinstance(value, str) and COMMAND_INPUT.search(str(key))
                )
        from pytest_selective.impact_graph import within

        foreign = foreign_checkouts(job)
        return [
            (command, directory)
            for command, directory in command_lines(found)
            if directory is None or not any(within(directory, path) for path in foreign)
        ]

    def composite_commands(self, directory: str, options: dict[str, Any]) -> list[tuple[str, str | None]]:
        """The `run` steps of a local composite action, with the caller's inputs or their defaults filled in."""
        metadata = next(
            (
                inside(directory, name)
                for name in ("action.yml", "action.yaml")
                if inside(directory, name) in self.files
            ),
            None,
        )
        if metadata is None:
            return []
        document = self._load_action_doc(metadata)
        if not isinstance(document, dict):
            return []
        declared = document.get("inputs") if isinstance(document.get("inputs"), dict) else {}
        values = {
            str(key): str(options.get(key, spec.get("default", "") if isinstance(spec, dict) else ""))
            for key, spec in declared.items()
        }

        def filled(text: object) -> object:
            if not isinstance(text, str):
                return text
            return INPUT_EXPRESSION.sub(lambda match: values.get(match[1], match[0]), text)

        runs = document.get("runs") if isinstance(document.get("runs"), dict) else {}
        steps = runs.get("steps") if isinstance(runs.get("steps"), list) else []
        return [
            (str(filled(step["run"])), directory_of(filled(step.get("working-directory"))))
            for step in steps
            if isinstance(step, dict) and isinstance(step.get("run"), str)
        ]

    @cached_property
    def manifest_edges(self) -> dict[str, set[str]]:
        if not self._declaration_paths:
            return {}
        manifests = {}
        for path in self._declaration_paths:
            source = self.text(path)
            if source is None:
                raise DependencyDeclarationError(f"{self.revision}:{path}: cannot read dependency declaration")
            manifests[path] = source.encode("utf-8", errors="surrogateescape")
        return cached_dependency_edges(manifests, self.files, revision=self.revision)

    def direct_declarations(self, path: str) -> set[str]:
        """Read each file's direct edges once, even when several jobs reach it."""
        from pytest_selective.impact_graph import declared_inputs, dependency_comment

        if path not in self.declarations:
            text = self.text(path) or ""
            files = dict.fromkeys(self.files, "") if "gv:test-dependency" in text else {}
            found = set(self.manifest_edges.get(path, ()))
            for number, line in enumerate(text.splitlines() if files else [], 1):
                if (match := DECLARATION_LINE.match(line)) and (comment := dependency_comment(match[1], number)):
                    found |= declared_inputs(comment, files, path)
            self.declarations[path] = found
        return self.declarations[path]

    def declared_inputs(self, inputs: set[str]) -> tuple[set[str], set[str]]:
        """Follow executable dependencies transitively and stop at raw content."""
        imports: set[str] = set()
        contents: set[str] = set()
        pending = [path for path in inputs if not is_workflow(path)]
        while pending:
            wave: list[str] = []
            for node in pending:
                path = file_of(node)
                if path != node:
                    contents.add(path)
                elif path not in imports:
                    imports.add(path)
                    wave.append(path)
            if not wave:
                break
            self._preload(path for path in wave if path not in self.declarations)
            pending = [dep for path in wave for dep in self.direct_declarations(path)]
        return imports, contents

    def action(self, directory: str, seen: set[str]) -> set[str]:
        """A local action's metadata and the files its steps, entry points or image use."""
        for name in ("action.yml", "action.yaml"):
            metadata = inside(directory, name)
            if metadata in self.files:
                document = self._load_action_doc(metadata)
                runs = document.get("runs", {}) if isinstance(document, dict) else {}
                texts = [*strings(runs), *expanded_runs(runs)]
                entry_points = [
                    inside(directory, runs[key])
                    for key in ("main", "pre", "post")
                    if isinstance(runs, dict) and isinstance(runs.get(key), str)
                ]
                self.action_texts[metadata] = texts
                image = runs.get("image") if isinstance(runs, dict) else None
                if isinstance(image, str) and not image.startswith("docker://"):
                    entry_points.append(inside(directory, image))
                return {metadata, *(path for path in entry_points if path in self.files)} | self.references(
                    texts, seen, directory
                )
        return set()

    def reusable(self, path: str, seen: set[str]) -> tuple[set[str], set[str], set[PackageKind], set[str]]:
        """A called workflow's own executed files and package metadata; its jobs run inside the caller's job."""
        document = self.documents.get(path) or self._load_workflow(path)
        jobs = [self.describe(document, job, seen) for job in document["jobs"].values()]
        return (
            set().union(*(job.inputs for job in jobs)),
            set().union(*(job.content_inputs for job in jobs)),
            set().union(*(job.package_kinds for job in jobs)),
            set().union(*(job.node_package_dirs for job in jobs)),
        )

    def package_lanes(self, kind: PackageKind | str | None = None) -> set[str]:
        """Lanes gating a job that builds the package (optionally filtered by ecosystem); a planner job is not one."""
        target = PackageKind(kind) if kind is not None else None
        return {
            lane
            for job in self.jobs.values()
            if (target in job.package_kinds if target is not None else bool(job.package_kinds)) and ALL not in job.lanes
            for lane in job.job_lanes
        }

    def node_package_directories(self) -> set[str]:
        """Repository directories where gated jobs run Node packaging commands (`""` for the root)."""
        return {
            directory
            for job in self.jobs.values()
            if PackageKind.NODE in job.package_kinds and job.job_lanes and ALL not in job.lanes
            for directory in job.node_package_dirs
        }

    def lanes_of_workflow(self, path: str) -> set[str]:
        return {lane for (workflow, _), job in self.jobs.items() if workflow == path for lane in job.lanes}


def changed_job_lanes(before: WorkflowGraph, after: WorkflowGraph, changed: set[str]) -> dict[str, set[str]]:
    """Map each reason to the lanes it selects (`*` meaning every lane)."""
    reasons: dict[str, set[str]] = {}
    for path in sorted(path for path in changed if is_workflow(path)):
        old, new = before.documents.get(path), after.documents.get(path)
        shared_old = {key: value for key, value in (old or {}).items() if key != "jobs"}
        shared_new = {key: value for key, value in (new or {}).items() if key != "jobs"}
        if old is None or new is None or shared_old != shared_new:
            # Triggers, env, defaults, permissions and concurrency reach every job, and an added or
            # deleted workflow adds or removes all of them.
            lanes = before.lanes_of_workflow(path) | after.lanes_of_workflow(path)
            if lanes:
                reasons[f"workflow changed: {path}"] = lanes
            continue
        for name in sorted(set(old["jobs"]) | set(new["jobs"])):
            if old["jobs"].get(name) != new["jobs"].get(name):
                key = (path, str(name))
                lanes = set()
                for graph in (before, after):
                    if key in graph.jobs:
                        lanes |= graph.jobs[key].lanes
                if lanes:
                    reasons[f"workflow job changed: {path}#{name}"] = lanes
    for graph in (before, after):
        for (path, name), job in graph.jobs.items():
            for file in sorted((job.inputs | job.content_inputs) & changed):
                if job.lanes:
                    reasons.setdefault(f"workflow input: {file} (run by {path}#{name})", set()).update(job.lanes)
    return reasons


def matrix_combinations(matrix: object) -> list[dict] | None:
    """GitHub's expansion of a literal matrix; None when any part is computed at run time."""
    if not isinstance(matrix, dict) or "${{" in str(matrix):
        return None
    include, exclude = matrix.get("include", []), matrix.get("exclude", [])
    axes = {key: values for key, values in matrix.items() if key not in {"include", "exclude"}}
    if (
        not isinstance(include, list)
        or not isinstance(exclude, list)
        or not all(isinstance(values, list) and values for values in axes.values())
        or not all(isinstance(entry, dict) for entry in [*include, *exclude])
    ):
        return None
    combinations = [dict(zip(axes, values)) for values in itertools.product(*axes.values())] if axes else []
    combinations = [
        combination
        for combination in combinations
        if not any(all(combination.get(key) == value for key, value in entry.items()) for entry in exclude)
    ]
    originals = list(combinations)
    for entry in include:
        # An include extends every original combination it does not contradict, or else adds its own.
        extended = [
            combination
            for combination in originals
            if all(combination[key] == value for key, value in entry.items() if key in axes)
        ]
        for combination in extended:
            combination.update(entry)
        if not extended:
            combinations.append(dict(entry))
    return combinations or None
