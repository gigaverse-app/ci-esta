"""Check each agent skill's structure, and its commands against the real argument parsers."""
# gv:test-dependency: skills/**
import argparse
import io
import re
import shlex
import tomllib
from contextlib import redirect_stderr, redirect_stdout
from itertools import takewhile
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from ci_esta.cli import main as ci_esta
from ci_esta.testing.cli import main as ci_esta_pytest
from tests.testing.git_repo import write

ROOT = Path(__file__).resolve().parents[1]
SKILLS = sorted(path for path in (ROOT / "skills").iterdir() if path.is_dir())
QUESTION_SKILLS = ["find-ci-waste", "review-tests", "plan-tests-for-change"]
PROGRAMS = {"ci-esta": ci_esta, "ci-esta-pytest": ci_esta_pytest}

PROGRAM = re.compile(r"ci-esta(-[a-z]+)*")
SUBSTITUTION = re.compile(r"\$\(((?:[^()]|\([^()]*\))*)\)|`([^`]*)`")
FENCE = re.compile(r"^[ \t]*(?P<mark>`{3,}|~{3,})(?P<language>[\w-]*).*?\n(?P<body>.*?)^[ \t]*(?P=mark)[ \t]*$",
                   re.MULTILINE | re.DOTALL)
INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
LINK = re.compile(r"\]\(\s*<?([^)\s>]+)|^[ \t]*\[[^\]]+\]:\s*<?([^\s>]+)", re.MULTILINE)


class Parsed(BaseException):
    """Stops a command once its arguments are parsed. No `except Exception` in a command can swallow it."""


def shell_commands(line: str) -> list[list[str]]:
    """The ci-esta commands on one shell line, each as the program and its arguments.

    Quotes and backticks hide a command inside a substitution from the lexer, so each substitution is also read alone.
    """
    lexer = shlex.shlex(re.sub(r"\bRUN_ID\b", "1", line), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    parts: list[list[str]] = [[]]
    for token in lexer:
        if re.fullmatch(r"[();<>|&]+", token):
            parts.append([])
        else:
            parts[-1].append(token)
    starts = [max((at for at, token in enumerate(part) if PROGRAM.fullmatch(token)), default=None) for part in parts]
    found = [part[start:] for part, start in zip(parts, starts, strict=True) if start is not None]
    inner = [dollar or backtick for dollar, backtick in SUBSTITUTION.findall(re.sub(r"(^|\s)#.*", "", line))]
    return found + [command for substitution in inner for command in shell_commands(substitution)]


def commands(text: str) -> list[tuple[bool, list[str]]]:
    """Every ci-esta command in the text. One from a fence is complete, one from inline code may not be."""
    lines = [line for fence in FENCE.finditer(text) if fence["language"] in {"bash", "sh", "shell"}
             for line in re.sub(r"\\\n", " ", fence["body"]).splitlines() if PROGRAM.search(line)]
    inline = [code[2] for paragraph in re.split(r"\n\s*\n", FENCE.sub("\n", text))
              for code in INLINE_CODE.finditer(paragraph) if PROGRAM.fullmatch((code[2].split() or [""])[0])]
    return [(complete, command) for complete, found in ((True, lines), (False, inline))
            for line in found for command in shell_commands(line)]


def argument_problems(program: str, args: list[str], complete: bool) -> list[str]:
    """Run the program up to its parser, and check the arguments that the parser got."""
    seen: list[tuple[argparse.ArgumentParser, list[str]]] = []
    real = argparse.ArgumentParser.parse_args

    def stop(parser, arguments=None, namespace=None):
        seen.append((parser, list(arguments)))
        if complete:
            real(parser, arguments, namespace)
        raise Parsed

    rejected, errors = [], io.StringIO()
    with patch.object(argparse.ArgumentParser, "parse_args", stop), redirect_stderr(errors), redirect_stdout(io.StringIO()):
        try:
            PROGRAMS[program](args)
        except Parsed:
            pass
        except SystemExit as error:
            if error.code:
                rejected = [f"exit {error.code}", *errors.getvalue().splitlines()][-1:]
    return rejected + (unknown_names(*seen[0]) if seen else ["never reached a parser"])


def unknown_names(parser: argparse.ArgumentParser, args: list[str]) -> list[str]:
    """Subcommands and options that no parser has, up to `--`. argparse itself accepts a shortened option."""
    args = list(takewhile(lambda arg: arg != "--", args))
    unknown, options = [], set(parser._option_string_actions)
    for arg in args:
        choices = next((action.choices for action in parser._actions
                        if isinstance(action, argparse._SubParsersAction)), None)
        if arg.startswith("-") or choices is None:
            continue
        if arg not in choices:
            unknown.append(arg)
            break
        parser = choices[arg]
        options |= set(parser._option_string_actions)
    return unknown + [arg for arg in args if arg.startswith("--") and arg.split("=")[0] not in options]


def command_problems(text: str) -> list[str]:
    problems = []
    for complete, (program, *args) in commands(text):
        command = " ".join([program, *args])
        if program not in PROGRAMS:
            problems.append(f"{command}: unknown program")
        elif args:
            problems += [f"{command}: {problem}" for problem in argument_problems(program, args, complete)]
    return problems


def link_problem(folder: Path, prose: str, link: str) -> str | None:
    if link.startswith("https://"):
        return None
    if link.startswith("#"):
        headings = re.findall(r"^#+ +(.+?) *$", prose, re.MULTILINE)
        anchors = {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}
        return None if link[1:] in anchors else f"{link}: no such heading"
    target = (folder / link.split("#")[0]).resolve()
    inside = target.is_relative_to(folder.resolve()) and target.is_file()
    return None if inside else f"{link}: neither https:// nor a file in this folder"


def skill_problems(folder: Path) -> list[str]:
    text = (folder / "SKILL.md").read_text(encoding="utf-8")
    frontmatter = re.match(r"---\n(.*?\n)---\n", text, re.DOTALL)
    try:
        fields = yaml.safe_load(frontmatter[1]) if frontmatter else None
    except yaml.YAMLError as error:
        return [f"frontmatter: {error}"]
    if not isinstance(fields, dict) or set(fields) != {"name", "description", "license"}:
        return [f"frontmatter: needs exactly name, description and license, got {fields}"]
    problems = [f"{key}: not a text" for key, value in fields.items() if not isinstance(value, str) or not value.strip()]
    name = fields["name"]
    if name != folder.name or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) or len(name) > 64:
        problems.append(f"name: {name}")
    if len(str(fields["description"])) > 1024:
        problems.append("description: over 1,024 characters")
    if fields["license"] != "Apache-2.0":
        problems.append(f"license: {fields['license']}")
    prose = FENCE.sub("", text)
    links = [inline or definition for inline, definition in LINK.findall(prose)]
    problems += filter(None, (link_problem(folder, prose, link) for link in links))
    agent = folder / "agents/openai.yaml"
    interface = yaml.safe_load(agent.read_text(encoding="utf-8"))["interface"] if agent.is_file() else {}
    problems += [f"openai.yaml: no {key}" for key in ("display_name", "short_description", "default_prompt")
                 if not interface.get(key)]
    if f"${folder.name}" not in interface.get("default_prompt", ""):
        problems.append("openai.yaml: the prompt does not name the skill")
    return problems


def skill_text(name: str) -> str:
    return (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")


def fence(command: str, language: str = "bash") -> str:
    return f"Run:\n\n```{language}\n{command}\n```\n"


def test_the_published_skills_are_there():
    assert {"ci-esta", *QUESTION_SKILLS} <= {folder.name for folder in SKILLS}


@pytest.mark.parametrize("folder", SKILLS, ids=lambda folder: folder.name)
def test_each_folder_is_a_valid_self_contained_skill(folder):
    assert skill_problems(folder) == []


@pytest.mark.parametrize("folder", SKILLS, ids=lambda folder: folder.name)
def test_each_command_and_option_exists(folder):
    assert command_problems(skill_text(folder.name)) == []


def test_the_search_finds_the_commands_each_skill_is_about():
    waste, review, plan = ({(program, *args[:1]) for _, (program, *args) in commands(skill_text(name))}
                           for name in QUESTION_SKILLS)
    assert {("ci-esta", "adoption"), ("ci-esta", "runs"), ("ci-esta", "waste")} <= waste
    assert ("ci-esta-pytest", "slow") in review
    assert plan == set()


def test_the_safety_rules_do_not_drift_apart():
    sections = [re.search(r"^## Safety rules\n(.*?)(?=^## )", skill_text(name), re.MULTILINE | re.DOTALL)
                for name in QUESTION_SKILLS]
    assert all(section and section[1].strip() for section in sections)
    assert len({section[1] for section in sections}) == 1


def test_the_checked_programs_are_the_installed_ones():
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    assert {name: f"{main.__module__}:main" for name, main in PROGRAMS.items()}.items() <= scripts.items()


@pytest.mark.parametrize("text", [
    fence("ci-esta wast runs.jsonl"),
    fence("ci-esta waste runs.jsonl --rot ."),
    fence("ci-esta waste runs.jsonl --js"),
    fence("ci-esta runs --since 30d"),
    fence("ci-esta runs --repository OWNER/NAME --steps --runners"),
    fence("ci-esta waste runs.jsonl \\\n  --nope"),
    fence("ci-esta adoption --root . && ci-esta waste runs.jsonl --nope"),
    fence('report="$(ci-esta waste "$RUNS" --nope)"'),
    fence("report=`ci-esta waste runs.jsonl --nope`"),
    fence("ci-esta wast runs.jsonl", "shell"),
    "1. Run:\n\n   ```sh\n   ci-esta wast runs.jsonl\n   ```\n",
    "Use `ci-esta adoption --fix`.",
    "Use `ci-esta runs --nope`.",
    "Use `ci-esta fix`.",
    "Use `ci-esta-wast report`.",
])
def test_a_wrong_command_is_a_problem(text):
    assert command_problems(text)


@pytest.mark.parametrize("text", [
    "`ci-esta: command not found`",
    "The `ci-esta[selection]` extra.",
    "Use `ci-esta report --critical-path`.",
    fence("- uses: gigaverse-app/ci-esta/actions/plan-work@v1", "yaml"),
    fence("ci-esta wast runs.jsonl", "text"),
    fence("ci-esta adoption --root .  # read-only"),
    fence("ci-esta report --repository OWNER/NAME --run-id RUN_ID"),
    fence('report="$(ci-esta report --repository "$REPO" --run-id RUN_ID)"'),
    fence("uvx --from ci-esta ci-esta adoption --root ."),
    fence("""n="$(ci-esta waste runs.jsonl --json | jq '.fixes | map(.runs) | add')\""""),
    fence("ci-esta adoption --root .  # before `ci-esta waste`"),
    fence("ci-esta-pytest run-local --shards 4 --log-dir shard-logs -- python run_shard.py"),
])
def test_a_right_command_or_other_text_is_no_problem(text):
    assert command_problems(text) == []


GOOD_SKILL = {
    "SKILL.md": """---
name: good
description: Answers a question.
license: Apache-2.0
---
# Good

See [the guide](https://example.com), [the steps](#1-first-steps) and [the agent file](agents/openai.yaml).

## 1. First steps
""",
    "agents/openai.yaml": """interface:
  display_name: "Good"
  short_description: "Answers"
  default_prompt: "Use $good to answer."
""",
}


@pytest.mark.parametrize("file, old, new, problems", [
    ("SKILL.md", "", "", 0),
    ("SKILL.md", "name: good", "name: other", 1),
    ("SKILL.md", "license: Apache-2.0\n", "", 1),
    ("SKILL.md", "Answers a question", "Answers: a question", 1),
    ("SKILL.md", "(agents/openai.yaml)", "(agents/missing.yaml)", 1),
    ("SKILL.md", "(agents/openai.yaml)", "(../other/SKILL.md)", 1),
    ("SKILL.md", "https://", "http://", 1),
    ("SKILL.md", "#1-first-steps", "#2-more-steps", 1),
    ("agents/openai.yaml", "$good", "good", 1),
])
def test_a_broken_folder_is_a_problem(tmp_path, file, old, new, problems):
    write(tmp_path, "other/SKILL.md", "")
    for path, text in GOOD_SKILL.items():
        write(tmp_path / "good", path, text.replace(old, new) if path == file else text)
    assert len(skill_problems(tmp_path / "good")) == problems


def test_a_folder_without_the_agent_file_is_a_problem(tmp_path):
    write(tmp_path / "good", "SKILL.md", GOOD_SKILL["SKILL.md"].replace("(agents/openai.yaml)", "(SKILL.md)"))
    assert skill_problems(tmp_path / "good")


def test_checking_a_command_does_not_run_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert command_problems(fence("ci-esta checkpoint init")) == []
    assert list(tmp_path.iterdir()) == []
