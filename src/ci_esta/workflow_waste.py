"""Wasted runner time that a workflow file shows by itself, whatever tools the repository uses.

Each check stays silent when it cannot tell: a rule may live in a workflow of another repository, and an expression is
not evaluated. The file shows that a problem can exist, never what it costs, so the advice asks for a measurement
wherever the size of the problem decides.
"""
from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from ci_esta.workflow_contracts import normalize_uses_target, unwrap_expression

WORKFLOWS = ".github/workflows/"
PULLS = ("pull_request", "pull_request_target")
#: A concurrency group that names one run or one commit never holds a newer push.
ONE_RUN = ("github.run_id", "github.run_number", "github.sha")
#: Setup actions that cache dependencies unless told otherwise.
CACHES_BY_DEFAULT = frozenset({
    "actions/setup-go", "astral-sh/setup-uv", "gradle/actions/setup-gradle", "gradle/gradle-build-action",
})

INLINE_COMMENT = re.compile(r"\s#")
COMMAND_END = re.compile(r"[\r\n;]|&&")
# A pipe, a background job or a substitution: what the command runs is not in its words.
RUNS_MORE = re.compile(r"[|&`]|[$<>]\(")
YARN_FLAGS = (r"--(?:frozen-lockfile|immutable|immutable-cache|check-cache|prefer-offline|offline"
              r"|non-interactive|no-progress|silent|ignore-scripts|production)")
INSTALL = re.compile(
    r"(?:sudo )?(?:npm (?:ci|i|install)(?: .*)?"
    rf"|yarn install(?: .*)?|yarn(?: {YARN_FLAGS})*"
    r"|pnpm (?:i|install)(?: .*)?|bun install(?: .*)?|(?:python3? -m )?pip3? install .*"
    r"|uv sync(?: .*)?|uv pip install .*|poetry install(?: .*)?|pipenv (?:install|sync)(?: .*)?"
    r"|bundle install(?: .*)?|composer install(?: .*)?|dotnet restore(?: .*)?|go mod download(?: .*)?)")
HARMLESS = re.compile(
    r"(?:cd|set|echo|export|python3? -m venv|corepack (?:enable|disable|prepare|install|use))(?: .*)?"
    r"|(?:source|\.) \S*activate|#.*")
# A tool for the machine, not the repository's dependencies.
GLOBAL_INSTALL = re.compile(r" (?:-g|--global(?:=true)?|--location[= ]global)(?: |$)")
# Jobs whose ID or display name marks a deploy or publish job (or a non-verification release job)
# should not reuse a dependency cache.
_DEPLOY_OR_PUBLISH_JOB = re.compile(r"(?:^|[^a-z0-9])(deploy|publish)(?:[^a-z0-9]|$)", re.IGNORECASE)
_RELEASE_JOB = re.compile(r"(?:^|[^a-z0-9])release(?:[^a-z0-9]|$)", re.IGNORECASE)
_VERIFICATION_JOB = re.compile(r"(?:^|[^a-z0-9])(test|tests|verify|check|lint|scope|audit)(?:[^a-z0-9]|$)", re.IGNORECASE)

_GHA_RUNTIME_ACTION = "crazy-max/ghaction-github-runtime"
_GHA_CACHE_ENV_VARS = frozenset({"ACTIONS_RESULTS_URL", "ACTIONS_CACHE_URL"})
_SHELL_ENV_PREFIX = r'(?:\w+=(?:"[^"]*"|\'[^\']*\'|\S*)\s+)*'
_SHELL_CMD_PREFIX = (
    r"^(?:\(\s*)*"
    r"(?:(?:env|sudo)\s+(?:-[A-Za-z-]+\s+)*)?"
    + _SHELL_ENV_PREFIX
)
_DOCKER_BUILD = re.compile(
    _SHELL_CMD_PREFIX + r"docker\s+(?:--?[A-Za-z-]+(?:=\S+|\s+(?!buildx?\b)\S+)?\s+)*buildx?\b"
)
_GHA_CACHE_FLAG = re.compile(r"\bcache-(?:from|to)\b")
_GHA_CACHE_TYPE = re.compile(r"(?:^|[\s,='\"])type=gha(?:$|[\s,'\";])")
_GHA_ENV_NAME = re.compile(r"\bACTIONS_(?:RESULTS|CACHE)_URL\b")
_GHA_ENV_PERSISTENT_EXPORT = re.compile(
    r"^(?:export\s+" + _SHELL_ENV_PREFIX + r"ACTIONS_(?:RESULTS|CACHE)_URL(?:\s*=|\b))"
)
_GHA_ENV_INLINE_ASSIGN = re.compile(
    r"^(?:\(\s*)*(?:env\s+)?" + _SHELL_ENV_PREFIX + r"ACTIONS_(?:RESULTS|CACHE)_URL="
)
_GHA_ENV_EXPORT_JS = re.compile(r"exportVariable\s*\(\s*['\"]ACTIONS_(?:RESULTS|CACHE)_URL['\"]")


@dataclass(frozen=True)
class Waste:
    """One kind of waste in one workflow file."""

    id: str
    source: str
    advice: str


def workflow_waste(documents: Mapping[str, object]) -> Iterator[Waste]:
    """The waste in each workflow; `documents` maps repository paths to parsed workflow files."""
    decided = _reaching(documents, _decides_on_cancelling)
    for source in sorted(documents):
        document = _mapping(documents[source])
        events = _events(document)
        jobs = _jobs(document)
        pulls = [name for name in PULLS if name in events and _on_every_commit(events[name])]
        pushes = "push" in events and _on_every_branch(events["push"])
        if (pulls or pushes) and source not in decided:
            yield Waste("no-cancel-rule", source,
                        f"{source}: a run goes on after a newer push replaced it. Add a workflow `concurrency` group that "
                        "names the pull request or branch, with `cancel-in-progress` on for pull requests. Do not cancel "
                        "runs that deploy, publish or change a database, nor branches where every run must finish.")
        # `pull_request_target` runs the base branch's code, so a push run does not repeat it.
        if "pull_request" in pulls and pushes and not _chooses_by_event(jobs):
            yield Waste("push-and-pull-request", source,
                        f"{source}: a push to a pull request's branch starts this workflow twice, once for `push` and once "
                        "for `pull_request`. Limit `push` to the default branch, and keep the tags and the branches without a "
                        "pull request that need their own run.")
        unlimited = [name for name, job in jobs.items() if "uses" not in job and "timeout-minutes" not in job]
        if unlimited:
            yield Waste("no-time-limit", source,
                        f"{source}: {_quoted(unlimited)} {'has' if len(unlimited) == 1 else 'have'} no `timeout-minutes`, so a "
                        "job that hangs can run for GitHub's default of 6 hours. Set about twice the longest time the job "
                        "takes: a limit that is too low stops good runs.")
        uncached = [
            name for name, job in jobs.items()
            if not _is_publish_or_deploy_job(name, job) and _installs_uncached(job)
        ]
        if uncached:
            yield Waste("install-without-cache", source,
                        f"{source}: {_quoted(uncached)} install{'s' if len(uncached) == 1 else ''} dependencies and no step "
                        "restores a cache. Measure the install step first: a short one gains little. Leave out jobs that "
                        "publish or deploy, because a cache can carry changed files into a release.")
        workflow_env = _mapping(document.get("env"))
        gha_in_shell = [
            name for name, job in jobs.items()
            if _uses_gha_cache_in_shell(job, workflow_env)
        ]
        if gha_in_shell:
            yield Waste(
                "gha-cache-in-shell",
                source,
                f"{source}: {_quoted(gha_in_shell)} run{'s' if len(gha_in_shell) == 1 else ''} `docker build`/`docker buildx` "
                "with `type=gha` cache in a shell `run:` step without exposing the Actions cache runtime environment. "
                "GitHub Actions does not inject `ACTIONS_RESULTS_URL`/`ACTIONS_RUNTIME_TOKEN` into `run:` steps, so "
                "`type=gha` silently exits 0 with 0% cache hits/exports. Switch to `docker/build-push-action` or add "
                "`crazy-max/ghaction-github-runtime` earlier in the same job.",
            )


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _items(value: object) -> list:
    return value if isinstance(value, list) else [] if value is None else [value]


def _quoted(names: list[str]) -> str:
    return ", ".join(f"'{name}'" for name in names)


def _events(document: dict) -> dict[str, object]:
    # YAML 1.1 reads the bare key `on` as boolean true.
    events = document.get("on", document.get(True))
    if isinstance(events, dict):
        return {str(name): options for name, options in events.items()}
    return {str(name): None for name in _items(events)}


def _jobs(document: dict) -> dict[str, dict]:
    return {str(name): job for name, job in _mapping(document.get("jobs")).items() if isinstance(job, dict)}


def _on_every_commit(options: object) -> bool:
    """Whether a new commit on the pull request starts a run; in doubt, an expression may name that type."""
    types = _mapping(options).get("types")
    return types is None or any(kind == "synchronize" or "${{" in str(kind) for kind in _items(types))


def _on_every_branch(options: object) -> bool:
    """Whether a push to any new branch starts a run. Named or patterned branches may be long-lived."""
    options = _mapping(options)
    if options.get("branches") is not None:
        return any(branch in ("*", "**") for branch in _items(options["branches"]))
    if options.get("branches-ignore") is not None:
        return True
    # A filter for tags alone leaves out every branch.
    return options.get("tags") is None and options.get("tags-ignore") is None


def _chooses_by_event(jobs: dict[str, dict]) -> bool:
    """Whether every job has a condition on the event, so that the two runs may do different work."""
    return bool(jobs) and all("github.event" in str(job.get("if", "")) for job in jobs.values())


def _answers_cancelling(mapping: dict) -> bool:
    """Whether a rule can cancel a replaced run, or an explicit `false` says that it must finish."""
    concurrency = _mapping(mapping.get("concurrency"))
    if "cancel-in-progress" not in concurrency:
        return False
    if str(concurrency["cancel-in-progress"]).lower() == "false":
        return True
    group = str(concurrency.get("group", "")).lower()
    return "||" in group or not any(name in group for name in ONE_RUN)


def _decides_on_cancelling(document: dict) -> bool:
    return _answers_cancelling(document) or any(_answers_cancelling(job) for job in _jobs(document).values())


def _reaching(documents: Mapping[str, object], marked) -> set[str]:
    """The workflows that are marked, or call one that is or that cannot be read here."""
    calls: dict[str, set[str]] = {}
    reaching = set()
    for source, value in documents.items():
        document = _mapping(value)
        called = {str(job["uses"]) for job in _jobs(document).values() if job.get("uses")}
        calls[source] = {uses[2:] for uses in called if uses.startswith(("./", "$/"))}
        if marked(document) or len(calls[source]) < len(called) or calls[source] - documents.keys():
            reaching.add(source)
    while added := {source for source in calls.keys() - reaching if calls[source] & reaching}:
        reaching |= added
    return reaching


def _is_publish_or_deploy_job(job_id: str, job: dict) -> bool:
    """Whether the job ID or display name indicates a deploy, publish, or release job (not a test/verify job)."""
    name = job.get("name")
    candidates = (job_id, name) if isinstance(name, str) and name else (job_id,)
    if any(_DEPLOY_OR_PUBLISH_JOB.search(text) for text in candidates):
        return True
    if any(_VERIFICATION_JOB.search(text) for text in candidates):
        return False
    return any(_RELEASE_JOB.search(text) for text in candidates)


def _installs_uncached(job: dict) -> bool:
    # A self-hosted runner may keep its files between jobs, and an expression may choose one.
    runner = str(job.get("runs-on", "")).lower()
    if "self-hosted" in runner or "${{" in runner:
        return False
    steps = [step for step in _items(job.get("steps")) if isinstance(step, dict)]
    # A local action may restore the cache itself.
    if any(str(step.get("uses", "")).startswith(("./", "$/")) or _restores_cache(step) for step in steps):
        return False
    return any(only_installs(str(step["run"])) for step in steps if step.get("run"))


def _restores_cache(step: dict) -> bool:
    """In doubt yes: a missed finding costs less trust than a wrong one."""
    if "uses" not in step:
        return False
    name = str(step["uses"]).partition("@")[0].lower()
    if "cache" in name:
        return True
    options = step.get("with")
    if options is not None and not isinstance(options, dict):
        return True  # an expression sets every input
    inputs = {str(key).lower(): value for key, value in (options or {}).items() if "cache" in str(key).lower()}
    on = [key for key, value in inputs.items() if value is not None and str(value).lower() not in ("", "false")]
    if any(_switches_off(key) for key in on):
        return False
    if on:
        return True
    if "cache" in inputs or "enable-cache" in inputs:
        return False
    return name in CACHES_BY_DEFAULT


def _switches_off(key: str) -> bool:
    return key.startswith(("no-", "disable", "skip-cache")) or key.endswith("-disabled")


def only_installs(script: str) -> bool:
    """Whether every command of a script installs dependencies or does next to nothing, and one installs."""
    installs = False
    for part in COMMAND_END.split(_joined(script)):
        command = " ".join(part.split())
        if not command:
            continue
        if RUNS_MORE.search(command):
            return False
        if HARMLESS.fullmatch(command):
            continue
        if not INSTALL.fullmatch(command) or GLOBAL_INSTALL.search(command):
            return False
        installs = True
    return installs


def _joined(script: str) -> str:
    """The script with continued lines joined. Two backslashes are a literal one, and a comment never continues."""
    pieces = []
    for line in script.splitlines():
        if line.lstrip().startswith("#"):
            continue
        continues = (len(line) - len(line.rstrip("\\"))) % 2 == 1 and not INLINE_COMMENT.search(line)
        pieces.append(line[:-1] + " " if continues else line + "\n")
    return "".join(pieces)


def _strip_inline_comment(line: str) -> str:
    """Strip an unquoted shell `# ...` comment from one line."""
    quote: str | None = None
    escaped = False
    for index, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and quote != "'":
            escaped = True
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def _has_gha_cache_env(env: object) -> bool:
    """True when an ``env:`` mapping defines a non-empty ``ACTIONS_RESULTS_URL`` or ``ACTIONS_CACHE_URL``."""
    if not isinstance(env, dict):
        return False
    return any(
        str(key) in _GHA_CACHE_ENV_VARS and value is not None and str(value).strip() != ""
        for key, value in env.items()
    )


def _exports_gha_env_to_later_steps(step: dict) -> bool:
    """True when a step exposes ``ACTIONS_RESULTS_URL`` / ``ACTIONS_CACHE_URL`` to subsequent steps."""
    if normalize_uses_target(step.get("uses")) == _GHA_RUNTIME_ACTION:
        return True
    run_text = step.get("run")
    if isinstance(run_text, str) and run_text:
        uncommented = "\n".join(_strip_inline_comment(line) for line in _joined(run_text).splitlines())
        if _GHA_ENV_NAME.search(uncommented) and "GITHUB_ENV" in uncommented:
            return True
    inputs = step.get("with")
    if isinstance(inputs, dict):
        script = inputs.get("script")
        if isinstance(script, str) and (
            _GHA_ENV_EXPORT_JS.search(script)
            or (_GHA_ENV_NAME.search(script) and "GITHUB_ENV" in script)
        ):
            return True
    return False


def _split_shell_commands(line: str) -> list[str]:
    """Split one uncommented shell line on unquoted ``;``, ``&&``, ``||``, and ``|`` separators."""
    parts: list[str] = []
    start = 0
    quote: str | None = None
    escaped = False
    index = 0
    length = len(line)
    while index < length:
        ch = line[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if ch == "\\" and quote != "'":
            escaped = True
            index += 1
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            index += 1
            continue
        if ch == ";":
            parts.append(line[start:index])
            start = index + 1
            index += 1
            continue
        if ch in ("&", "|") and index + 1 < length and line[index + 1] == ch:
            parts.append(line[start:index])
            start = index + 2
            index += 2
            continue
        if ch == "|":
            parts.append(line[start:index])
            start = index + 1
            index += 1
            continue
        index += 1
    parts.append(line[start:])
    return parts


def _run_uses_gha_docker_cache_without_env(script: str) -> bool:
    """True when a ``run:`` script invokes ``docker build``/``buildx`` with ``type=gha`` without exporting cache env."""
    step_exports_env = False
    for raw_line in _joined(script).splitlines():
        cleaned = _strip_inline_comment(raw_line)
        for part in _split_shell_commands(cleaned):
            command = " ".join(part.split())
            if not command:
                continue
            if _GHA_ENV_PERSISTENT_EXPORT.search(command):
                step_exports_env = True
            if step_exports_env or _GHA_ENV_INLINE_ASSIGN.search(command):
                continue
            if (
                _DOCKER_BUILD.match(command)
                and _GHA_CACHE_FLAG.search(command)
                and _GHA_CACHE_TYPE.search(command)
            ):
                return True
    return False


def _uses_gha_cache_in_shell(job: dict, workflow_env: dict) -> bool:
    """True when a job runs ``docker build``/``buildx`` with ``type=gha`` in ``run:`` without runtime cache env."""
    if _has_gha_cache_env(workflow_env) or _has_gha_cache_env(job.get("env")):
        return False
    has_runtime_env = False
    for step in _items(job.get("steps")):
        if not isinstance(step, dict):
            continue
        if unwrap_expression(str(step.get("if", ""))).lower() == "false":
            continue
        if has_runtime_env:
            return False
        run_text = step.get("run")
        if (
            isinstance(run_text, str)
            and run_text
            and not _has_gha_cache_env(step.get("env"))
            and _run_uses_gha_docker_cache_without_env(run_text)
        ):
            return True
        if _exports_gha_env_to_later_steps(step):
            has_runtime_env = True
    return False
