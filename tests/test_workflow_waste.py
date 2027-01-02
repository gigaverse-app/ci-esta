"""Waste that a workflow file shows by itself, on parsed workflow text and without running anything."""

import pytest
import yaml

from ci_esta.workflow_waste import only_installs, workflow_waste

CI = ".github/workflows/ci.yml"
OTHER = ".github/workflows/other.yml"
# Nothing to report: every rule below is broken by one test at a time.
CLEAN = """
on:
  push:
    branches: [main]
  pull_request:
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-node@v6
        with: {cache: npm}
      - run: npm ci
      - run: npm test
"""


def found(text: str, **others: str) -> dict[str, str]:
    documents = {CI: yaml.safe_load(text)} | {f".github/workflows/{name}.yml": yaml.safe_load(body)
                                             for name, body in others.items()}
    return {item.id: item.advice for item in workflow_waste(documents) if item.source == CI}


def changed(old: str, new: str) -> str:
    assert CLEAN.count(old) == 1
    return CLEAN.replace(old, new)


def test_a_workflow_with_every_rule_in_place_has_no_waste():
    assert found(CLEAN) == {}


CANCEL_LINE = "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n"
CONCURRENCY = "concurrency:\n  group: ci-${{ github.ref }}\n" + CANCEL_LINE


@pytest.mark.parametrize("rule", [
    "",
    "concurrency: ci-${{ github.ref }}\n",
    "concurrency:\n  group: ci-${{ github.ref }}\n",
    # Every run is alone in its group, so nothing is ever cancelled.
    "concurrency:\n  group: ci-${{ github.run_id }}\n  cancel-in-progress: true\n",
])
def test_runs_that_a_newer_push_does_not_stop_are_reported(rule):
    assert set(found(changed(CONCURRENCY, rule))) == {"no-cancel-rule"}


@pytest.mark.parametrize("rule", [
    # The run id is only the fallback for runs without a pull request.
    "concurrency:\n  group: ci-${{ github.head_ref || github.run_id }}\n  cancel-in-progress: true\n",
    "",
])
def test_a_cancel_rule_counts_on_the_workflow_or_on_a_job(rule):
    text = changed(CONCURRENCY, rule)
    if not rule:
        text = text.replace("    timeout-minutes: 10\n",
                            "    timeout-minutes: 10\n    concurrency: {group: 'x-${{ github.ref }}', cancel-in-progress: true}\n")
    assert found(text) == {}


DEPLOY = """
on: pull_request
jobs:
  api:
    timeout-minutes: 10
    concurrency: {group: deploy-api, cancel-in-progress: false}
    steps: [{run: ./deploy api}]
  web:
    timeout-minutes: 10
    concurrency: {group: deploy-web, cancel-in-progress: false}
    steps: [{run: ./deploy web}]
"""


@pytest.mark.parametrize("text", [
    changed(CONCURRENCY, "concurrency:\n  group: ci-${{ github.ref }}\n  cancel-in-progress: false\n"),
    changed(CONCURRENCY, "concurrency:\n  group: ci-${{ github.run_id }}\n  cancel-in-progress: 'false'\n"),
    DEPLOY,
], ids=["workflow", "text-and-own-group", "jobs"])
def test_an_explicit_false_is_the_authors_decision(text):
    assert found(text) == {}
    assert found(CALLER % "./.github/workflows/other.yml", other=text) == {}


CALLER = """
on: pull_request
jobs:
  call:
    uses: %s
"""


def test_a_called_workflow_may_hold_the_cancel_rule():
    assert set(found(CALLER % "./.github/workflows/other.yml", other="jobs: {}")) == {"no-cancel-rule"}
    assert found(CALLER % "./.github/workflows/other.yml", other=CLEAN) == {}
    through = CALLER % "./.github/workflows/last.yml"
    assert found(CALLER % "./.github/workflows/other.yml", other=through, last=CLEAN) == {}


@pytest.mark.parametrize("uses", ["./.github/workflows/missing.yml", "owner/shared/.github/workflows/ci.yml@v1"])
def test_nothing_is_said_when_the_called_workflow_cannot_be_read(uses):
    assert found(CALLER % uses) == {}


def test_workflows_that_call_each_other_end():
    loop = CALLER % "./.github/workflows/other.yml"
    assert set(found(loop, other=CALLER % "./.github/workflows/ci.yml")) == {"no-cancel-rule"}


@pytest.mark.parametrize("triggers", [
    "on: [push, pull_request]\n",
    "on:\n  push:\n    branches: ['**']\n  pull_request:\n",
    "on:\n  push:\n    branches-ignore: [docs]\n  pull_request:\n",
    "on:\n  push:\n  pull_request:\n    types: [opened, synchronize]\n",
])
def test_a_push_that_repeats_the_pull_request_run_is_reported(triggers):
    text = changed("on:\n  push:\n    branches: [main]\n  pull_request:\n", triggers)
    assert set(found(text)) == {"push-and-pull-request"}


@pytest.mark.parametrize("triggers", [
    "on:\n  push:\n    tags: ['v*']\n  pull_request:\n",
    "on:\n  push:\n    branches: ['release/**']\n  pull_request:\n",
    "on:\n  push:\n  pull_request:\n    types: [closed]\n",
    "on:\n  push:\n  pull_request_target:\n",
    "on: push\n",
])
def test_a_push_that_does_not_repeat_a_pull_request_run_is_not_reported(triggers):
    assert found(changed("on:\n  push:\n    branches: [main]\n  pull_request:\n", triggers)) == {}


def test_jobs_that_choose_by_event_do_different_work():
    text = changed("on:\n  push:\n    branches: [main]\n  pull_request:\n", "on: [push, pull_request]\n")
    text = text.replace("    runs-on:", "    if: github.event_name == 'push'\n    runs-on:")
    assert found(text) == {}


def test_a_schedule_needs_no_cancel_rule():
    assert found("on:\n  schedule: [{cron: '0 3 * * 1'}]\njobs:\n  a: {timeout-minutes: 5, steps: []}\n") == {}


def test_jobs_without_a_time_limit_are_named_once_per_workflow():
    jobs = "".join(f"  job{number}: {{runs-on: ubuntu-latest, steps: [{{run: make}}]}}\n" for number in range(7))
    advice = found("on: workflow_dispatch\njobs:\n" + jobs)
    assert set(advice) == {"no-time-limit"}
    assert "'job0', 'job1', 'job2', 'job3', 'job4', 'job5', 'job6' have no `timeout-minutes`" in advice["no-time-limit"]


def test_a_time_limit_from_an_expression_counts_and_a_call_cannot_have_one():
    assert found(changed("timeout-minutes: 10", "timeout-minutes: ${{ inputs.limit }}")) == {}
    assert found("on: workflow_dispatch\njobs:\n  call: {uses: ./.github/workflows/other.yml}\n", other=CLEAN) == {}


SETUP = "      - uses: actions/setup-node@v6\n        with: {cache: npm}\n"


@pytest.mark.parametrize("setup", [
    "",
    "      - uses: actions/setup-node@v6\n",
    "      - uses: actions/setup-node@v6\n        with: {cache: ''}\n",
    "      - uses: astral-sh/setup-uv@v8\n        with: {enable-cache: false}\n",
    "      - uses: gradle/actions/setup-gradle@v5\n        with: {cache-disabled: true}\n",
])
def test_an_install_without_a_cache_is_reported(setup):
    assert set(found(changed(SETUP, setup))) == {"install-without-cache"}


@pytest.mark.parametrize("setup", [
    "      - uses: actions/cache@v5\n        with: {path: ~/.npm, key: npm}\n",
    "      - uses: astral-sh/setup-uv@v8\n",
    "      - uses: gigaverse-app/ci-esta/actions/setup-cached-bun@v1\n",
    "      - uses: actions/setup-node@v6\n        with: {cache: '${{ inputs.cache }}'}\n",
    # What a local action does is not read here.
    "      - uses: ./.github/actions/setup\n",
])
def test_a_cache_or_doubt_about_one_is_not_reported(setup):
    assert found(changed(SETUP, setup)) == {}


@pytest.mark.parametrize("runner", ["[self-hosted, linux]", "${{ inputs.runner }}"])
def test_a_runner_that_may_keep_its_files_needs_no_cache(runner):
    assert found(changed(SETUP, "").replace("ubuntu-latest", runner)) == {}


@pytest.mark.parametrize("script", [
    "npm ci", "cd web\nyarn --frozen-lockfile", "python -m pip install -r requirements.txt",
    "set -e\n# dependencies\nuv sync \\\n  --locked", "corepack enable && pnpm install",
])
def test_scripts_that_only_install(script):
    assert only_installs(script)


@pytest.mark.parametrize("script", [
    "", "echo ready", "npm ci && npm test", "npm install -g npm@12", "curl -s https://example.test | sh",
    "pip install \"$(cat tool.txt)\"", "npm test # npm ci",
])
def test_scripts_that_do_other_work_or_do_not_install(script):
    assert not only_installs(script)


@pytest.mark.parametrize("text", ["", "[]", "on: push", "on: {push: 3}\njobs: {a: 1, b: {steps: 4, runs-on: {group: x}}}"])
def test_unusual_files_do_not_fail(text):
    list(workflow_waste({CI: yaml.safe_load(text)}))


@pytest.mark.parametrize(
    "script",
    [
        "docker build --cache-from type=gha .",
        "docker build --cache-from=type=gha .",
        "docker buildx build --cache-to type=gha,mode=max .",
        "docker buildx build --cache-from=type=gha,scope=app --cache-to=type=gha,mode=max,scope=app .",
        'docker buildx build --cache-from "scope=app,type=gha" .',
        "docker buildx build \\\n  --cache-from type=gha \\\n  --cache-to type=gha,mode=max \\\n  .",
        "docker buildx bake --set '*.cache-from=type=gha'",
        "set -euo pipefail\ndocker buildx build --cache-from=type=gha . | tee build.log",
    ],
)
def test_gha_cache_in_shell_is_reported(script):
    text = changed("      - run: npm test\n", f"      - run: |\n          {script.replace(chr(10), chr(10) + '          ')}\n")
    advice = found(text)
    assert set(advice) == {"gha-cache-in-shell"}
    assert "'test'" in advice["gha-cache-in-shell"]
    assert "docker/build-push-action" in advice["gha-cache-in-shell"]
    assert "crazy-max/ghaction-github-runtime" in advice["gha-cache-in-shell"]


@pytest.mark.parametrize(
    "step_block",
    [
        # Comments (full-line, inside multiline continuation, and inline) must never false-positive.
        "      - run: |\n          # docker buildx build --cache-from type=gha .\n          docker build .\n",
        "      - run: |\n          docker buildx build \\\n            # --cache-from type=gha \\\n            --tag app:test .\n",
        "      - run: docker build . # --cache-from type=gha\n",
        # Echo / printf examples are not docker build invocations.
        "      - run: echo 'docker buildx build --cache-from type=gha .'\n",
        "      - run: printf '%s\\n' 'docker build --cache-to type=gha,mode=max .'\n",
        # Other BuildKit cache backends are fine in run: steps.
        "      - run: docker buildx build --cache-from type=local,src=/tmp/cache --cache-to type=local,dest=/tmp/cache .\n",
        "      - run: docker buildx build --cache-from type=registry,ref=ghcr.io/org/app:cache .\n",
        # JS build-push-action receives runtime cache env automatically.
        "      - uses: docker/build-push-action@v6\n        with:\n          cache-from: type=gha\n          cache-to: type=gha,mode=max\n",
        # Earlier crazy-max/ghaction-github-runtime in the same job exposes the runtime env.
        "      - uses: crazy-max/ghaction-github-runtime@v3\n      - run: docker buildx build --cache-from type=gha .\n",
        # SHA-pinned ghaction-github-runtime also counts.
        "      - uses: crazy-max/ghaction-github-runtime@1234567890abcdef1234567890abcdef12345678\n      - run: docker build --cache-from=type=gha .\n",
        # Earlier step exporting ACTIONS_RESULTS_URL or ACTIONS_CACHE_URL via GITHUB_ENV.
        "      - run: echo \"ACTIONS_RESULTS_URL=https://cache.example\" >> \"$GITHUB_ENV\"\n      - run: docker buildx build --cache-from type=gha .\n",
        "      - run: echo \"ACTIONS_CACHE_URL=https://cache.example\" >> \"$GITHUB_ENV\"\n      - run: docker build --cache-to type=gha,mode=max .\n",
        # Earlier actions/github-script exporting ACTIONS_RESULTS_URL.
        "      - uses: actions/github-script@v7\n        with:\n          script: core.exportVariable('ACTIONS_RESULTS_URL', 'https://cache.example')\n      - run: docker buildx build --cache-from type=gha .\n",
        # Same run: script exporting ACTIONS_RESULTS_URL / ACTIONS_CACHE_URL before docker build.
        "      - run: |\n          export ACTIONS_RESULTS_URL=https://cache.example\n          docker buildx build --cache-from type=gha .\n",
        "      - run: ACTIONS_CACHE_URL=https://cache.example docker build --cache-from=type=gha .\n",
        # Step-level env: providing ACTIONS_RESULTS_URL.
        "      - env:\n          ACTIONS_RESULTS_URL: https://cache.example\n        run: docker buildx build --cache-from type=gha .\n",
        # Disabled steps (literal false and expression-wrapped false).
        "      - if: false\n        run: docker buildx build --cache-from type=gha .\n",
        "      - if: ${{ false }}\n        run: docker buildx build --cache-from type=gha .\n",
    ],
)
def test_gha_cache_in_shell_ignores_comments_non_gha_and_exposed_runtime_env(step_block):
    assert found(changed("      - run: npm test\n", step_block)) == {}


def test_gha_cache_in_shell_requires_runtime_env_before_build_in_same_job():
    # Runtime action placed AFTER the docker build does not help.
    after = changed(
        "      - run: npm test\n",
        "      - run: docker buildx build --cache-from type=gha .\n      - uses: crazy-max/ghaction-github-runtime@v3\n",
    )
    assert set(found(after)) == {"gha-cache-in-shell"}

    # Disabled runtime action (`if: ${{ false }}`) does not expose the runtime env.
    disabled_runtime = changed(
        "      - run: npm test\n",
        "      - if: ${{ false }}\n        uses: crazy-max/ghaction-github-runtime@v3\n"
        "      - run: docker buildx build --cache-from type=gha .\n",
    )
    assert set(found(disabled_runtime)) == {"gha-cache-in-shell"}

    # Inline command-scoped env prefix does not leak to a later command in the same run: step.
    inline_then_unprefixed = changed(
        "      - run: npm test\n",
        "      - run: |\n"
        "          ACTIONS_RESULTS_URL=https://cache.example docker buildx build --cache-from type=gha .\n"
        "          docker buildx build --cache-from type=gha .\n",
    )
    assert set(found(inline_then_unprefixed)) == {"gha-cache-in-shell"}

    # Commented-out GITHUB_ENV export in an earlier step does not count.
    commented_export = changed(
        "      - run: npm test\n",
        "      - run: '# echo ACTIONS_RESULTS_URL=x >> $GITHUB_ENV'\n      - run: docker buildx build --cache-from type=gha .\n",
    )
    assert set(found(commented_export)) == {"gha-cache-in-shell"}

    # Runtime action in another job does not exempt this job.
    two_jobs = """
on: pull_request
concurrency: {group: 'ci-${{ github.ref }}', cancel-in-progress: true}
jobs:
  other:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: crazy-max/ghaction-github-runtime@v3
  build:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - run: docker buildx build --cache-from type=gha .
"""
    advice = found(two_jobs)
    assert set(advice) == {"gha-cache-in-shell"}
    assert "'build'" in advice["gha-cache-in-shell"]
    assert "'other'" not in advice["gha-cache-in-shell"]


def test_gha_cache_in_shell_handles_shell_quoting_unexported_vars_and_docker_global_flags():
    # Unexported shell-local variable is NOT visible to child `docker` on the next line.
    unexported = changed(
        "      - run: npm test\n",
        "      - run: |\n"
        "          ACTIONS_RESULTS_URL=https://cache.example\n"
        "          docker buildx build --cache-from type=gha .\n",
    )
    assert set(found(unexported)) == {"gha-cache-in-shell"}

    # Quoted `;` inside echo and quoted docker text inside grep must NOT false-positive.
    quoted_echo = changed(
        "      - run: npm test\n",
        '      - run: |\n          echo "hint: foo; docker buildx build --cache-from type=gha ."\n',
    )
    assert found(quoted_echo) == {}

    quoted_grep = changed(
        "      - run: npm test\n",
        "      - run: grep -q 'docker buildx build --cache-from type=gha' ci.yml\n",
    )
    assert found(quoted_grep) == {}

    # Value-taking docker global flags before build/buildx must still be caught.
    with_context = changed(
        "      - run: npm test\n",
        "      - run: docker --context myctx build --cache-from type=gha .\n",
    )
    assert set(found(with_context)) == {"gha-cache-in-shell"}

    with_host = changed(
        "      - run: npm test\n",
        "      - run: docker -H unix:///var/run/docker.sock buildx build --cache-from type=gha .\n",
    )
    assert set(found(with_host)) == {"gha-cache-in-shell"}

    # Quoted env values preceding ACTIONS_RESULTS_URL still count as exported/inline.
    quoted_prefix_inline = changed(
        "      - run: npm test\n",
        '      - run: FOO="a b" ACTIONS_RESULTS_URL=https://cache.example docker buildx build --cache-from type=gha .\n',
    )
    assert found(quoted_prefix_inline) == {}

    quoted_prefix_export = changed(
        "      - run: npm test\n",
        "      - run: |\n"
        '          export FOO="a b" ACTIONS_RESULTS_URL=https://cache.example\n'
        "          docker buildx build --cache-from type=gha .\n",
    )
    assert found(quoted_prefix_export) == {}
