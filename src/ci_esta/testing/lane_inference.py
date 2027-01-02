"""Lanes inferred from the workflow, so a repository needs no lane file.

The lanes are the names the workflow's job conditions read from the planner's output. A lane's test
roots are the paths its jobs pass to a test command (`pytest X`, `python -m pytest X`, `bun test X`,
`node --test X`, `vitest X`, `jest X`, `unittest discover -s X`), relative to the step's working
directory. A pytest command with no path takes pytest's `testpaths`, or the whole repository; a
JavaScript runner with no path (`node --test`, `npm test`) takes its working directory. Cargo commands
claim workspace roots for tests or compile targets. Jobs with no recognized command select their
lanes through the workflow graph. A test no lane claims still runs every lane, so a guess that misses errs toward work.

The reviewed pytest policy is taken from the base commit: a pull request that changes how pytest
collects runs every lane, as a reviewed lane file would until its fingerprints were refreshed.
"""

from __future__ import annotations

import configparser
import json
import posixpath
import re
import shlex
import tomllib
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field
from pytest_selective.ci import Lane, LaneConfig
from pytest_selective.impact_graph import policy_fingerprints
from pytest_selective.impact_models import GitTree, ImpactConfig
from pytest_selective.input_policy import DEFAULT_GLOBAL_INPUTS

from ci_esta.git import git
from ci_esta.testing.cargo_targets import (
    CARGO_COMPILE,
    CARGO_NO_SOURCE,
    CARGO_SUBCOMMAND,
    CARGO_TEST_COMMAND,
    workspace_owns_member,
)
from ci_esta.testing.lane_rules import Rule, effective
from ci_esta.workflow_graph import (
    ALL,
    WorkflowGraph,
    command_context,
    command_lines,
    inside,
    join_shell_lines,
    joined,
)

#: The words that start a test command, and the arguments after them that are paths.
TEST_COMMAND = re.compile(
    r"(?:^|[\s;&|(])(?:uv run (?:--[\w-]+(?:[ =]\S+)? )*)?(pytest-selective execute-plan|pytest-selective run|pytest|python3? -m pytest)(?![\w-])(.*)"
)
#: JavaScript test runners: with no path they collect the tests under their working directory.
JS_TEST_COMMAND = re.compile(
    r"(?:^|[\s;&|(])(?:npx |bunx |pnpm exec |yarn )?(bun test|node --test|vitest(?: run)?|jest"
    r"|(?:npm|pnpm|yarn|bun run) test|npm run test|npm t)(?![\w:-])(.*)"
)
UNITTEST = re.compile(r"python3? -m unittest discover\b.*?(?:-s|--start-directory)[ =](\S+)")
#: A repository script that runs the tests (`python scripts/run_ci_tests.py`): it collects pytest's defaults.
TEST_WRAPPER = re.compile(r"\bpython3? (?:-\S+ )*(\S*run\w*tests?\w*\.py)\b")
#: A shell script a command runs; its own test commands give the roots.
SHELL_SCRIPT = re.compile(r"(?:^|[\s;&|(])(?:bash |sh |exec )?((?:\.{0,2}/)?[\w.@+-]+(?:/[\w.@+-]+)*\.sh)\b")
#: Explicit `--manifest-path` argument on a Cargo command.
_CARGO_MANIFEST_PATH = re.compile(r"(?:^|\s)--manifest-path(?:=|\s+)([^\s;&|'\"]+|'[^']+'|\"[^\"]+\")")


class LaneRunner(StrEnum):
    """Test runners that can own scoped roots within a lane."""

    PYTHON = "python"
    BUN = "bun"
    CARGO = "cargo"
    CARGO_CHECK = "cargo-check"


#: Options whose next word is a value, not a test path.
VALUED_OPTIONS = {
    "-c",
    "--config",
    "-k",
    "-m",
    "-p",
    "-n",
    "-o",
    "--rootdir",
    "--confcutdir",
    "--junitxml",
    "--basetemp",
    "--cov",
    "--cov-report",
    "--timeout",
    "--durations",
    "--maxfail",
    "--preload",
    "--bail",
}


def paths_after(
    arguments: str, files: set[str], directories: set[str], directory: str | None = None
) -> list[str] | None:
    """Repository paths among a test command's arguments, read from `directory`; None when it names none."""
    try:
        words = shlex.split(arguments.split("&&")[0].split(";")[0].split("|")[0])
    except ValueError:
        return None
    found, skip = [], False
    for word in words:
        if skip:
            skip = False
            continue
        if word in VALUED_OPTIONS:
            skip = True
            continue
        if word.startswith("-"):
            continue
        path = word.split("::")[0].removeprefix("./").rstrip("/")
        if directory is not None:
            path = posixpath.normpath(f"{directory}/{path}")
        if path in files or path in directories:
            found.append(path)
    return found or None


def line_roots(line: str, directory: str | None, graph: WorkflowGraph, repo: Path, nested: bool = False) -> list[str]:
    """The test roots one command line runs, read from `directory`; a shell script is read once, not recursively."""
    line, directory = command_context(line, directory)
    files, directories = graph.files, graph.directories
    if match := UNITTEST.search(line):
        return [joined(directory, match.group(1)) or "."]
    if match := TEST_COMMAND.search(line):
        return paths_after(match.group(2), files, directories, directory) or (
            [directory] if directory is not None else default_roots(repo)
        )
    if match := JS_TEST_COMMAND.search(line):
        return paths_after(match.group(2), files, directories, directory) or [directory or "."]
    if (match := TEST_WRAPPER.search(line)) and match.group(1).removeprefix("./") in files:
        return default_roots(repo)
    if not nested and (match := SHELL_SCRIPT.search(line)):
        script = next(
            (path for path in (joined(directory, match[1]), joined(None, match[1])) if path in files),
            None,
        )
        if script is not None:
            here = posixpath.dirname(script) or None
            for inner in (graph.text(script) or "").splitlines():
                if not inner.lstrip().startswith("#") and (found := line_roots(inner, directory, graph, repo, True)):
                    # A runner with no path in a script collects the script's own directory.
                    defaults = [directory] if directory is not None else default_roots(repo)
                    return [here or "."] if found == defaults and here is not None else found
    return []


def _cargo_root_for_command(line: str, directory: str | None, graph: WorkflowGraph) -> str:
    """Cargo workspace root for a command executed in `directory`, respecting excluded nested workspaces."""
    files = graph.files
    start_dir = directory
    if match := _CARGO_MANIFEST_PATH.search(line):
        raw_manifest = match.group(1).strip("'\"")
        manifest_path = joined(directory, raw_manifest)
        if manifest_path and manifest_path in files:
            start_dir = posixpath.dirname(manifest_path) or "."
    nearest: str | None = None
    current: str | None = start_dir or "."
    while current is not None:
        manifest = "Cargo.toml" if current == "." else f"{current}/Cargo.toml"
        if manifest in files:
            if nearest is None:
                nearest = current
            try:
                doc = tomllib.loads(graph.text(manifest) or "")
            except tomllib.TOMLDecodeError:
                doc = {}
            if isinstance(doc.get("workspace"), dict):
                if nearest == current:
                    return current
                rel_nearest = nearest if current == "." else posixpath.relpath(nearest, current)
                return current if workspace_owns_member(doc, rel_nearest) else nearest
        if current == ".":
            break
        parent = posixpath.dirname(current)
        current = "." if not parent or parent == current else parent
    return nearest or "."


def _split_shell_segments(line: str) -> list[str]:
    """Split a shell line on unquoted `&&`, `||`, `;`, `|` outside `${{ ... }}` expressions."""
    segments: list[str] = []
    start, i, n = 0, 0, len(line)
    quote: str | None = None
    while i < n:
        ch = line[i]
        if quote is not None:
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if line[i : i + 3] == "${{":
            end = line.find("}}", i + 3)
            i = end + 2 if end != -1 else n
            continue
        if ch in {"'", '"'}:
            quote = ch
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if line[i : i + 2] in {"&&", "||"}:
            segments.append(line[start:i])
            i += 2
            start = i
            continue
        if ch in {";", "|"}:
            segments.append(line[start:i])
            i += 1
            start = i
            continue
        i += 1
    segments.append(line[start:])
    return [segment.strip() for segment in segments if segment.strip()]


def _cargo_alias(graph: WorkflowGraph, directory: str | None, name: str) -> str | None:
    """Read simple string and argv aliases from the nearest checked-in Cargo config."""
    here = PurePosixPath(directory or ".")
    for parent in (here, *here.parents):
        for filename in ("config", "config.toml"):
            config = (parent / ".cargo" / filename).as_posix()
            if config not in graph.files:
                continue
            try:
                aliases = tomllib.loads(graph.text(config) or "").get("alias", {})
            except tomllib.TOMLDecodeError:
                return None
            if not isinstance(aliases, dict):
                return None
            if name in aliases:
                value = aliases[name]
                if isinstance(value, list) and all(isinstance(arg, str) for arg in value):
                    return shlex.join(value)
                return value if isinstance(value, str) else None
            break
    return None


def _cargo_command(
    segment: str, match: re.Match[str], directory: str | None, graph: WorkflowGraph
) -> tuple[LaneRunner | None, str]:
    """Unknown subcommands may execute arbitrary code, so they require full admission."""
    name = match[1]
    if name not in CARGO_COMPILE and "--config" not in segment:
        alias = _cargo_alias(graph, directory, name)
        if alias:
            segment = segment[:match.start(1)] + alias + segment[match.end(1):]
    root = _cargo_root_for_command(segment, directory, graph)
    if CARGO_TEST_COMMAND.search(segment):
        return LaneRunner.CARGO, root
    if (expanded := CARGO_SUBCOMMAND.search(segment)) and expanded[1] in CARGO_COMPILE:
        return LaneRunner.CARGO_CHECK, root
    return None, root


def _cargo_line_roots(
    line: str, directory: str | None, graph: WorkflowGraph, nested: bool = False
) -> list[tuple[LaneRunner | None, str]]:
    """Every Cargo workspace root claimed by one command line (or a shell script it runs once)."""
    if line.lstrip().startswith("#"):
        return []
    found: list[tuple[LaneRunner | None, str]] = []
    current_dir = directory
    subshell_stack: list[str | None] = []
    pushd_stack: list[str | None] = []
    for raw_segment in _split_shell_segments(line):
        segment = raw_segment.strip()
        while segment and segment[0] in {"(", "{"}:
            if segment[0] == "(":
                subshell_stack.append(current_dir)
            segment = segment[1:].lstrip()
        closes = 0
        while segment and segment[-1] in {")", "}"}:
            if segment[-1] == ")":
                closes += 1
            segment = segment[:-1].rstrip()
        if segment:
            if segment.startswith(("cd ", "pushd ")):
                cmd, _, rest = segment.partition(" ")
                target = rest.strip().strip("\"'")
                if cmd == "pushd":
                    pushd_stack.append(current_dir)
                if target and not target.startswith(("$", "~", "/")):
                    current_dir = joined(current_dir, target)
            elif segment == "popd":
                if pushd_stack:
                    current_dir = pushd_stack.pop()
            else:
                segment, seg_dir = command_context(segment, current_dir)
                if CARGO_TEST_COMMAND.search(segment):
                    found.append((LaneRunner.CARGO, _cargo_root_for_command(segment, seg_dir, graph)))
                elif (cmd := CARGO_SUBCOMMAND.search(segment)) and cmd[1] not in CARGO_NO_SOURCE:
                    found.append(_cargo_command(segment, cmd, seg_dir, graph))
                elif not nested and (match := SHELL_SCRIPT.search(segment)):
                    script = next(
                        (path for path in (joined(seg_dir, match[1]), joined(None, match[1])) if path in graph.files),
                        None,
                    )
                    if script is not None:
                        for inner, inner_dir in command_lines([(graph.text(script) or "", seg_dir)]):
                            found.extend(_cargo_line_roots(inner, inner_dir, graph, nested=True))
        for _ in range(closes):
            if subshell_stack:
                current_dir = subshell_stack.pop()
    return list(dict.fromkeys(found))


def _cargo_lane_claims(
    graph: WorkflowGraph, unknown: set[str] | None = None
) -> dict[LaneRunner, dict[str, tuple[set[str], list[str]]]]:
    """Collect test and compile commands in one traversal, including mixed command lines."""
    claims: dict[LaneRunner, dict[str, tuple[set[str], list[str]]]] = {
        LaneRunner.CARGO: {}, LaneRunner.CARGO_CHECK: {},
    }
    has_manifest = any(path == "Cargo.toml" or path.endswith("/Cargo.toml") for path in graph.files)
    for (path, name), job in graph.jobs.items():
        if not job.lanes or ALL in job.lanes:
            continue
        for command, directory in graph.commands(path, name):
            for line in join_shell_lines(command):
                for runner, root in _cargo_line_roots(line, directory, graph):
                    if runner != LaneRunner.CARGO and not has_manifest:
                        continue
                    if runner is None:
                        if unknown is not None:
                            unknown.update(job.lanes)
                        runner = LaneRunner.CARGO_CHECK
                    for lane in job.lanes:
                        roots, evidence = claims[runner].setdefault(lane, (set(), []))
                        roots.add(root)
                        evidence.append(f"{runner} roots {root} from {path}#{name}: `{line.strip()}`")
    return claims


def cargo_command_lanes(graph: WorkflowGraph) -> set[str]:
    """Lanes whose workflow jobs execute a recognized Cargo test command or action."""
    return set(_cargo_lane_claims(graph)[LaneRunner.CARGO])


def cargo_commands(graph: WorkflowGraph, *, unknown: set[str] | None = None) -> dict[LaneRunner, dict[str, set[str]]]:
    """Map each command lane to its manifests, retaining claims with missing manifests."""
    return {
        runner: {
            lane: {
                manifest for root in roots
                if (manifest := "Cargo.toml" if root == "." else f"{root}/Cargo.toml") in graph.files
            }
            for lane, (roots, _) in claims.items()
        }
        for runner, claims in _cargo_lane_claims(graph, unknown).items()
    }


def cargo_command_manifests(graph: WorkflowGraph) -> dict[str, set[str]]:
    """Map Cargo test commands to their existing workspace manifests."""
    return {name: paths for name, paths in cargo_commands(graph)[LaneRunner.CARGO].items() if paths}


def lanes_for_runner(
    lanes: Mapping[str, Lane],
    runner_roots: Mapping[str, Mapping[LaneRunner, list[str]]] | None,
    runner: LaneRunner,
) -> dict[str, Lane]:
    """View of `lanes` scoped to `runner`.

    Unscoped lanes are visible to every test runner. Compile lanes require an explicit runner
    or an inferred Cargo command.
    For `LaneRunner.PYTHON`, scoped-away lanes stay in the table with `roots=[]` so
    `pytest_selective.plan` still evaluates their explicit `inputs`, `unaffected_by`, and global
    inputs while refusing to let them claim Python tests. For native adapters (`BUN`, `CARGO`),
    lanes scoped exclusively to other runners are filtered out before calling the adapter.
    """
    if not runner_roots:
        return {} if runner is LaneRunner.CARGO_CHECK else dict(lanes)
    scoped: dict[str, Lane] = {}
    for name, lane in lanes.items():
        by_runner = runner_roots.get(name)
        if by_runner is None:
            if runner is not LaneRunner.CARGO_CHECK:
                scoped[name] = lane
            continue
        if runner in by_runner:
            roots = list(by_runner[runner])
            scoped[name] = lane if roots == lane.roots else lane.model_copy(update={"roots": roots})
        elif runner is LaneRunner.PYTHON:
            scoped[name] = lane.model_copy(update={"roots": []}) if lane.roots else lane
    return scoped


def module_roots(graph: WorkflowGraph) -> list[str]:
    """Where imports resolve: each project's source layout, pytest's `pythonpath` and Ruff's `src`, then `src` and `.`."""
    found: list[str] = []
    for pyproject in sorted(path for path in graph.files if PurePosixPath(path).name == "pyproject.toml"):
        project = posixpath.dirname(pyproject)
        try:
            document = tomllib.loads(graph.text(pyproject) or "")
        except tomllib.TOMLDecodeError:
            continue
        tool = document.get("tool", {}) if isinstance(document.get("tool"), dict) else {}
        pytest_options = tool.get("pytest", {}).get("ini_options", tool.get("pytest", {}))
        hatch = tool.get("hatch", {}).get("build", {}).get("targets", {}).get("wheel", {})
        setuptools = tool.get("setuptools", {})
        find = setuptools.get("packages", {}).get("find", {}) if isinstance(setuptools.get("packages"), dict) else {}
        candidates = [
            "src",
            *(pytest_options.get("pythonpath", []) if isinstance(pytest_options.get("pythonpath"), list) else []),
            *(tool.get("ruff", {}).get("src", []) if isinstance(tool.get("ruff", {}).get("src"), list) else []),
            *(posixpath.dirname(str(package)) for package in hatch.get("packages", []) or []),
            *(setuptools.get("package-dir", {}) or {}).values(),
            *(find.get("where", []) or []),
            ".",
        ]
        for candidate in candidates:
            root = posixpath.normpath(f"{project or '.'}/{str(candidate).strip('/') or '.'}")
            if (root == "." or root in graph.directories) and root not in found:
                found.append(root)
    for path in sorted(graph.files):
        name = PurePosixPath(path).name
        if name not in {"pytest.ini", ".pytest.ini", "setup.cfg", "tox.ini"}:
            continue
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(graph.text(path) or "")
        section = "tool:pytest" if name == "setup.cfg" else "pytest"
        for candidate in shlex.split(parser.get(section, "pythonpath", fallback="")):
            # pytest resolves pythonpath relative to its configuration's directory.
            root = inside(posixpath.dirname(path) or ".", candidate)
            if (root == "." or root in graph.directories) and root not in found:
                found.append(root)
    return [*found, *(root for root in ("src", ".") if root not in found)]


def default_roots(repo: Path) -> list[str]:
    """pytest's `testpaths`, as a test command without paths collects them, or the whole repository."""
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        options = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("tool", {}).get("pytest", {})
        options = options.get("ini_options", options)
        if isinstance(options.get("testpaths"), list):
            return [str(path).rstrip("/") for path in options["testpaths"]]
    return ["."]


class ResolvedLanes(BaseModel):
    """The lanes a plan uses, and where each one came from, for people reading or debugging them."""

    config: LaneConfig
    #: Lane name to the facts that define it: the job and command a root came from, or the lane file.
    sources: dict[str, list[str]]
    #: Lane name to the workflow jobs its conditions gate.
    jobs: dict[str, list[str]]
    #: Every rule in force: the built-in defaults, replaced or disabled by the lane file, and its own.
    rules: list[Rule] = Field(default_factory=lambda: effective([], []))
    #: Lane -> runner -> roots. Every test runner sees all roots of a lane absent here.
    runner_roots: dict[str, dict[LaneRunner, list[str]]] = Field(default_factory=dict)

    def lanes_for(self, runner: LaneRunner) -> dict[str, Lane]:
        """Return the lane view visible to `runner`."""
        return lanes_for_runner(self.config.lanes, self.runner_roots, runner)


def infer(repo: Path, base: str, head: str, extra: dict[str, Lane] | None = None) -> ResolvedLanes:
    """Lanes read from the workflows at `head`, with the job and command behind every root.

    `extra` lanes (from an extending lane file) let a workflow with no lane conditions yet start from them.
    """
    graph = WorkflowGraph.for_revision(repo, head)
    roots: dict[str, set[str]] = {}
    jobs: dict[str, set[str]] = {}
    sources: dict[str, list[str]] = {}
    cargo_claims = _cargo_lane_claims(graph)
    for (path, name), job in graph.jobs.items():
        if not job.lanes or ALL in job.lanes:
            continue
        found: set[str] = set()
        evidence: list[str] = []
        for command, directory in graph.commands(path, name):
            for line in command.splitlines():
                if named := line_roots(line, directory, graph, repo):
                    found.update(named)
                    evidence.append(f"roots {', '.join(named)} from {path}#{name}: `{line.strip()}`")
        for lane in job.lanes:
            roots.setdefault(lane, set()).update(found)
            jobs.setdefault(lane, set()).add(f"{path}#{name}")
            sources.setdefault(lane, []).extend(evidence)
    if not roots and not extra:
        raise ValueError(
            "no job condition reads a lane from the planner: gate jobs with "
            "`fromJSON(needs.<planner>.outputs.lanes).<lane>`, or name lanes in a lane file"
        )
    lanes: dict[str, Lane] = {}
    runner_roots: dict[str, dict[LaneRunner, list[str]]] = {}
    for name in sorted(roots):
        generic_roots = sorted(roots[name])
        claims = {runner: table[name] for runner, table in cargo_claims.items() if name in table}
        if not claims:
            lanes[name] = Lane(roots=generic_roots, inputs=[] if generic_roots else sorted(jobs[name]))
            continue
        # Keep existing generic claims. Only the new compile runner needs an explicit command.
        scoped = {runner: generic_roots for runner in (LaneRunner.PYTHON, LaneRunner.BUN, LaneRunner.CARGO)
                  if generic_roots}
        for runner, (cargo_roots, cargo_evidence) in claims.items():
            sources.setdefault(name, []).extend(cargo_evidence)
            scoped[runner] = sorted(set(scoped.get(runner, ())) | cargo_roots)
        runner_roots[name] = scoped
        lanes[name] = Lane(roots=sorted(set().union(*scoped.values())))
    for name, lane in lanes.items():
        if not lane.roots:
            sources[name] = [f"no test command; selected through {', '.join(lane.inputs)}"]
    for name, lane in (extra or {}).items():
        lanes.setdefault(name, lane)
    python_roots = sorted(
        {root for lane in lanes_for_runner(lanes, runner_roots, LaneRunner.PYTHON).values() for root in lane.roots}
    )
    test_roots = python_roots or ["."]
    files = {
        line.split("\t", 1)[1]: line.split()[2]
        for line in git(repo, "ls-tree", "-r", base).splitlines()
        if "\t" in line
    }
    graph_config = ImpactConfig(module_roots=module_roots(graph), test_roots=test_roots)
    policy = policy_fingerprints(repo, GitTree(tree=base, files=files, links=[]))
    # Workflows reach lanes through the workflow graph, so only the environment defaults are global.
    config = LaneConfig(
        graph=graph_config.model_copy(update={"pytest_policy": policy}),
        lanes=lanes,
        global_inputs=list(DEFAULT_GLOBAL_INPUTS),
    )
    return ResolvedLanes(
        config=config,
        sources={name: sorted(set(values), key=values.index) for name, values in sources.items()},
        jobs={name: sorted(values) for name, values in jobs.items()},
        runner_roots=runner_roots,
    )


def infer_lanes(repo: Path, base: str, head: str) -> LaneConfig:
    """A lane configuration read from the workflows at `head`."""
    return infer(repo, base, head).config


#: A lane file with this key extends the workflow's lanes instead of replacing them.
EXTENDS = "extends"


def _parse_lane_entry(label: str, name: str, raw: object) -> tuple[Lane, dict[LaneRunner, list[str]] | None]:
    """Validate one lane entry, stripping and validating optional CI-esta `"runners"`."""
    if not isinstance(raw, dict) or "runners" not in raw:
        return Lane.model_validate(raw), None
    raw_runners = raw["runners"]
    valid_names = ", ".join(runner.value for runner in LaneRunner)
    if not isinstance(raw_runners, list) or not raw_runners:
        raise ValueError(f"{label}: lanes.{name}.runners must be a non-empty list of runners ({valid_names})")
    runners: list[LaneRunner] = []
    for item in raw_runners:
        if not isinstance(item, str):
            raise ValueError(
                f"{label}: lanes.{name}.runners contains invalid runner {item!r}; expected one of {valid_names}"
            )
        try:
            runner = LaneRunner(item)
        except ValueError as exc:
            raise ValueError(
                f"{label}: lanes.{name}.runners contains unknown runner {item!r}; expected one of {valid_names}"
            ) from exc
        if runner not in runners:
            runners.append(runner)
    cleaned = {key: value for key, value in raw.items() if key != "runners"}
    lane = Lane.model_validate(cleaned)
    if not lane.roots:
        raise ValueError(f"{label}: lanes.{name} declares 'runners' without non-empty 'roots'")
    return lane, {runner: list(lane.roots) for runner in runners}


def resolve(repo: Path, base: str, head: str, lane_file: Path | None) -> ResolvedLanes:
    """The lanes to plan with: inferred, a complete lane file, or inferred lanes a lane file extends.

    A file with `"extends": "workflow"` lists only what differs from the workflow: lanes it names
    replace the inferred lane of that name or add a new one, `graph` fields override the inferred
    graph's, and `global_inputs` replaces the defaults. Any other lane file is complete, as before.
    """
    if lane_file is None:
        return infer(repo, base, head)
    document = json.loads(lane_file.read_text(encoding="utf-8"))
    label = lane_file.as_posix()
    rules = effective(
        [Rule.model_validate(rule) for rule in document.get("rules") or []], list(document.get("disable_rules") or [])
    )
    if document.get(EXTENDS) is None:
        payload = {key: value for key, value in document.items() if key not in {"rules", "disable_rules"}}
        runner_roots: dict[str, dict[LaneRunner, list[str]]] = {}
        raw_lanes = payload.get("lanes")
        if isinstance(raw_lanes, dict):
            parsed_lanes: dict[str, dict[str, object]] = {}
            for name, value in raw_lanes.items():
                lane, scoped = _parse_lane_entry(label, str(name), value)
                parsed_lanes[str(name)] = lane.model_dump()
                if scoped is not None:
                    runner_roots[str(name)] = scoped
            payload["lanes"] = parsed_lanes
        config = LaneConfig.model_validate(payload)
        return ResolvedLanes(
            config=config,
            sources={name: [f"lane file {label}"] for name in config.lanes},
            jobs={},
            rules=rules,
            runner_roots=runner_roots,
        )
    if document[EXTENDS] != "workflow":
        raise ValueError(f'{label}: "extends" must be "workflow"')
    unknown = set(document) - {EXTENDS, "lanes", "graph", "global_inputs", "rules", "disable_rules"}
    if unknown:
        raise ValueError(f"{label}: unknown keys {sorted(unknown)}")
    named: dict[str, Lane] = {}
    explicit_runner_roots: dict[str, dict[LaneRunner, list[str]] | None] = {}
    for name, value in (document.get("lanes") or {}).items():
        lane, scoped = _parse_lane_entry(label, str(name), value)
        named[str(name)] = lane
        explicit_runner_roots[str(name)] = scoped
    inferred = infer(repo, base, head, extra=named)
    lanes = dict(inferred.config.lanes)
    sources = dict(inferred.sources)
    runner_roots = dict(inferred.runner_roots)
    for name, lane in named.items():
        replaced = name in inferred.jobs
        lanes[name] = lane
        sources[name] = [f"{'overridden' if replaced else 'added'} by {label}"]
        scoped = explicit_runner_roots[name]
        if scoped is None:
            runner_roots.pop(name, None)
        else:
            runner_roots[name] = scoped
    graph = inferred.config.graph.model_copy(update=document.get("graph") or {})
    if "test_roots" not in (document.get("graph") or {}):
        python_roots = sorted(
            {root for lane in lanes_for_runner(lanes, runner_roots, LaneRunner.PYTHON).values() for root in lane.roots}
        )
        graph = graph.model_copy(update={"test_roots": python_roots or ["."]})
    config = LaneConfig.model_validate(
        {
            "graph": graph.model_dump(),
            "lanes": {name: lane.model_dump() for name, lane in lanes.items()},
            "global_inputs": document.get("global_inputs", inferred.config.global_inputs),
        }
    )
    return ResolvedLanes(
        config=config,
        sources=sources,
        jobs=inferred.jobs,
        rules=rules,
        runner_roots=runner_roots,
    )
