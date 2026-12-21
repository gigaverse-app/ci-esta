"""
Pin the workflow-definition policy checks.

The base-branch-independence check exists because the failure it catches is
invisible: a filtered-out workflow reports *no* check on the PR, which looks
identical to "this PR needs no validation". So the checker has to flag every
spelling that makes a trigger depend on the base branch, and must stay quiet
for the push-side filters and the filter-less trigger forms that are correct.

The cancellation-yield check exists because that failure is invisible too: a
superseded run keeps a job alive, holds its concurrency group, and the
replacement run reports nothing at all while it waits. So the checker has to
catch every condition shape that forces a job true after cancellation, and stay
quiet for the ones a cancellation can never reach.
"""

from pathlib import Path

import pytest
import yaml

from ci_esta.testing.workflow_policy import (
    ReleaseScopeIssueCode,
    assert_no_cancel_immune_jobs,
    assert_no_implicit_success_on_skipped_ancestors,
    assert_pr_triggers_ignore_base_branch,
    assert_release_scope_wiring,
    find_base_branch_filtered_triggers,
    find_cancel_immune_jobs,
    find_implicit_success_on_skipped_ancestors,
    find_release_scope_wiring_issues,
    iter_workflow_files,
    job_is_cancel_immune,
    workflows_in_scope,
)


@pytest.fixture
def workflows(tmp_path: Path) -> Path:
    directory = tmp_path / "workflows"
    directory.mkdir()
    return directory


def _write(workflows: Path, name: str, body: str) -> None:
    (workflows / name).write_text(body, encoding="utf-8")


def _keys(workflows: Path) -> list[str]:
    return [trigger.key for trigger in find_base_branch_filtered_triggers(workflows)]


class TestFilteredTriggersAreFlagged:
    def test_branches_on_pull_request_is_flagged(self, workflows: Path) -> None:
        _write(workflows, "type-check.yaml", "on:\n  pull_request:\n    branches: [main]\n")

        assert _keys(workflows) == ["type-check.yaml:pull_request"]

    def test_branches_ignore_is_flagged_too(self, workflows: Path) -> None:
        """It excludes bases instead of selecting them, but still keys on the base."""
        _write(workflows, "tests.yaml", "on:\n  pull_request:\n    branches-ignore: [main]\n")

        assert _keys(workflows) == ["tests.yaml:pull_request"]

    def test_pull_request_target_is_flagged(self, workflows: Path) -> None:
        _write(workflows, "fork.yaml", "on:\n  pull_request_target:\n    branches: [main]\n")

        assert _keys(workflows) == ["fork.yaml:pull_request_target"]

    def test_the_quoted_on_key_is_read_like_the_bare_one(self, workflows: Path) -> None:
        """YAML 1.1 reads a bare `on` as the boolean True; both spellings ship."""
        _write(workflows, "quoted.yaml", '"on":\n  pull_request:\n    branches: [main]\n')

        assert _keys(workflows) == ["quoted.yaml:pull_request"]

    def test_a_scalar_branch_filter_is_flagged(self, workflows: Path) -> None:
        _write(workflows, "scalar.yaml", "on:\n  pull_request:\n    branches: main\n")

        trigger = find_base_branch_filtered_triggers(workflows)[0]
        assert trigger.patterns == ("main",)

    def test_both_events_in_one_workflow_are_reported_separately(self, workflows: Path) -> None:
        _write(
            workflows,
            "both.yaml",
            "on:\n  pull_request:\n    branches: [main]\n  pull_request_target:\n    branches: [main]\n",
        )

        assert _keys(workflows) == ["both.yaml:pull_request", "both.yaml:pull_request_target"]


class TestCorrectWorkflowsStayQuiet:
    def test_a_push_branch_filter_is_not_flagged(self, workflows: Path) -> None:
        """The control: on push the filter selects the pushed branch, which is its job."""
        _write(
            workflows,
            "type-check.yaml",
            "on:\n  push:\n    branches: [main]\n  pull_request:\n    paths: ['**/*.py']\n",
        )

        assert _keys(workflows) == []

    def test_a_path_filter_alone_is_not_flagged(self, workflows: Path) -> None:
        _write(workflows, "docs.yaml", "on:\n  pull_request:\n    paths: ['docs/**']\n")

        assert _keys(workflows) == []

    def test_the_shorthand_trigger_forms_cannot_carry_a_filter(self, workflows: Path) -> None:
        _write(workflows, "scalar-on.yaml", "on: pull_request\n")
        _write(workflows, "list-on.yaml", "on: [push, pull_request]\n")

        assert _keys(workflows) == []

    def test_a_workflow_without_a_pull_request_trigger_is_skipped(self, workflows: Path) -> None:
        """
        The rot that broke the hand-listed version: a workflow folded into
        another one keeps its file but loses the trigger the check named.
        """
        _write(workflows, "typecheck.yaml", "on:\n  workflow_dispatch:\n")

        assert _keys(workflows) == []

    def test_non_workflow_and_unparseable_entries_are_ignored(self, workflows: Path) -> None:
        _write(workflows, "real.yaml", "on:\n  pull_request:\n    types: [opened]\n")
        _write(workflows, "README.md", "on:\n  pull_request:\n    branches: [main]\n")
        _write(workflows, "empty.yaml", "")
        (workflows / "nested").mkdir()

        assert _keys(workflows) == []

    def test_a_directory_named_like_a_workflow_is_not_read(self, workflows: Path) -> None:
        """It matches the suffix test but raises on read, so it must be filtered out."""
        _write(workflows, "real.yaml", "on:\n  pull_request:\n    types: [opened]\n")
        (workflows / "trap.yaml").mkdir()

        assert [path.name for path in iter_workflow_files(workflows)] == ["real.yaml"]


class TestAssertion:
    def test_it_passes_when_every_trigger_is_base_branch_independent(self, workflows: Path) -> None:
        _write(workflows, "tests.yaml", "on:\n  pull_request:\n    types: [opened]\n")

        assert_pr_triggers_ignore_base_branch(workflows)

    def test_it_names_the_workflow_the_event_and_the_patterns(self, workflows: Path) -> None:
        _write(workflows, "type-check.yaml", "on:\n  pull_request:\n    branches: [main, staging]\n")

        with pytest.raises(AssertionError) as failure:
            assert_pr_triggers_ignore_base_branch(workflows)

        message = str(failure.value)
        assert "type-check.yaml:pull_request" in message
        assert "['main', 'staging']" in message

    def test_an_allowed_trigger_does_not_fail_the_assertion(self, workflows: Path) -> None:
        _write(workflows, "merge-to-main.yaml", "on:\n  pull_request:\n    branches: [main]\n")

        assert_pr_triggers_ignore_base_branch(workflows, allow={"merge-to-main.yaml:pull_request"})

    def test_allowing_one_trigger_does_not_excuse_another(self, workflows: Path) -> None:
        """A trivial implementation that returns early on any allowance would pass otherwise."""
        _write(workflows, "merge-to-main.yaml", "on:\n  pull_request:\n    branches: [main]\n")
        _write(workflows, "type-check.yaml", "on:\n  pull_request:\n    branches: [main]\n")

        with pytest.raises(AssertionError) as failure:
            assert_pr_triggers_ignore_base_branch(workflows, allow={"merge-to-main.yaml:pull_request"})

        message = str(failure.value)
        assert "type-check.yaml:pull_request" in message
        assert "merge-to-main.yaml" not in message


class TestItRefusesToPassOnNothing:
    """
    The failure this whole invariant exists to catch, turned on itself.

    A directory-wide check is vacuously true over an empty directory, so a mistyped
    path would leave every consumer's guard green forever while asserting nothing --
    indistinguishable from a repository that genuinely has no offending workflow.
    """

    def test_an_empty_workflow_directory_is_a_failure(self, workflows: Path) -> None:
        with pytest.raises(AssertionError, match="No workflow files found"):
            assert_pr_triggers_ignore_base_branch(workflows)

    def test_a_mistyped_directory_is_a_failure(self, workflows: Path) -> None:
        with pytest.raises(AssertionError, match="No workflow files found"):
            assert_pr_triggers_ignore_base_branch(workflows / "workflow")

    def test_a_directory_holding_only_non_workflows_is_a_failure(self, workflows: Path) -> None:
        _write(workflows, "README.md", "not a workflow\n")

        with pytest.raises(AssertionError, match="No workflow files found"):
            assert_pr_triggers_ignore_base_branch(workflows)

    def test_a_fully_allowed_directory_is_still_a_real_scan(self, workflows: Path) -> None:
        """Emptiness is about what was scanned, not about what was left to report."""
        _write(workflows, "merge-to-main.yaml", "on:\n  pull_request:\n    branches: [main]\n")

        assert_pr_triggers_ignore_base_branch(workflows, allow={"merge-to-main.yaml:pull_request"})


def test_backend_commons_own_workflows_hold_the_invariant() -> None:
    """This repo's reusable workflows are consumed by stacked PRs too."""
    assert_pr_triggers_ignore_base_branch(Path(__file__).parents[2] / ".github" / "workflows")


CANCELLING_HEADER = """
on:
  pull_request:
    types: [opened, synchronize]
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
"""

ALWAYS_JOB = """
jobs:
  stage:
    if: always()
    runs-on: ubuntu-24.04
    steps: [{run: 'true'}]
"""


def _immune_keys(workflows: Path) -> list[str]:
    return [job.key for job in find_cancel_immune_jobs(workflows)]


class TestCancelImmunityIsRecognised:
    @pytest.mark.parametrize(
        ("condition", "immune"),
        [
            ("always() && needs.plan.result == 'success'", True),
            ("${{ always() }}", True),
            ("always ( ) && needs.plan.result == 'success'", True),
            ("always() && !cancelled() && needs.plan.result == 'success'", False),
            ("always() && ! cancelled()", False),
            # Expression functions are case-insensitive, so an uppercase
            # spelling is a real offender, not a different function.
            ("ALWAYS() && needs.plan.result == 'success'", True),
            ("Always()", True),
            # Both spellings of the negation are valid and must be honoured.
            ("always() && !(cancelled())", False),
            ("ALWAYS() && !CANCELLED()", False),
            ("!cancelled() && needs.plan.result == 'success'", False),
            ("needs.plan.result == 'success'", False),
            # A cleanup job that runs only on cancellation never forces itself
            # true on the paths that matter, so it is not immune.
            ("cancelled()", False),
            ("", False),
            (None, False),
        ],
    )
    def test_only_an_unqualified_always_is_cancel_immune(self, condition: str | None, immune: bool) -> None:
        assert job_is_cancel_immune(condition) is immune

    def test_the_immune_job_is_flagged_and_its_qualified_sibling_is_not(self, workflows: Path) -> None:
        _write(
            workflows,
            "validate.yaml",
            CANCELLING_HEADER
            + """
jobs:
  plan:
    if: always() && (needs.guard.result == 'skipped')
    runs-on: ubuntu-24.04
    steps: [{run: 'true'}]
  report:
    if: always() && !cancelled()
    runs-on: ubuntu-24.04
    steps: [{run: 'true'}]
""",
        )

        assert _immune_keys(workflows) == ["validate.yaml:plan"]


class TestScopeFollowsWhatCanActuallyCancel:
    @pytest.mark.parametrize(
        ("header", "in_scope"),
        [
            ("on: pull_request\nconcurrency:\n  group: g\n  cancel-in-progress: true\n", True),
            ("on: pull_request\nconcurrency:\n  group: g\n  cancel-in-progress: ${{ github.event_name }}\n", True),
            ("on: pull_request\nconcurrency:\n  group: g\n  cancel-in-progress: false\n", False),
            # The group-only shorthand queues, it never cancels.
            ("on: pull_request\nconcurrency: deploy\n", False),
            ("on: pull_request\n", False),
            # A reusable workflow with no caller here is published for another
            # repository, where a cancelling caller is the norm.
            ("on:\n  workflow_call:\n", True),
            ("on: workflow_call\n", True),
            ("'on':\n  workflow_call:\n", True),
        ],
    )
    def test_a_workflow_is_in_scope_when_its_runs_can_be_cancelled(self, header: str, in_scope: bool) -> None:
        assert ("solo.yaml" in workflows_in_scope({"solo.yaml": yaml.safe_load(header)})) is in_scope

    def test_a_workflow_that_cannot_cancel_may_always_run_a_summary_job(self, workflows: Path) -> None:
        """A deploy summary has nothing to strand, which is why scope is not repo-wide."""
        _write(workflows, "deploy.yaml", "on: push\n" + ALWAYS_JOB)

        assert find_cancel_immune_jobs(workflows) == []

    def test_a_reusable_stage_of_an_uncancellable_pipeline_is_left_alone(self, workflows: Path) -> None:
        """
        The real shape this protects: gigaverse-ai's deploy pipeline has no
        concurrency at all, and the reusable build-and-deploy stage it calls
        runs an `always()` metrics job. No cancellation can reach it, so
        flagging it would hand the consumer a false positive.
        """
        _write(
            workflows,
            "deploy.yaml",
            """
on: push
jobs:
  transcript:
    uses: ./.github/workflows/build-and-deploy-transcript.yaml
""",
        )
        _write(workflows, "build-and-deploy-transcript.yaml", "on:\n  workflow_call:\n" + ALWAYS_JOB)

        assert find_cancel_immune_jobs(workflows) == []

    def test_a_reusable_workflow_called_by_a_cancelling_caller_is_judged(self, workflows: Path) -> None:
        _write(
            workflows,
            "validate.yaml",
            CANCELLING_HEADER
            + """
jobs:
  delegate:
    uses: ./.github/workflows/reusable-scan.yaml
""",
        )
        _write(workflows, "reusable-scan.yaml", "on:\n  workflow_call:\n" + ALWAYS_JOB)

        assert _immune_keys(workflows) == ["reusable-scan.yaml:stage"]

    def test_scope_reaches_a_reusable_workflow_called_by_another_reusable_one(self, workflows: Path) -> None:
        _write(
            workflows,
            "validate.yaml",
            CANCELLING_HEADER
            + """
jobs:
  delegate:
    uses: ./.github/workflows/middle.yaml
""",
        )
        _write(
            workflows,
            "middle.yaml",
            """
on:
  workflow_call:
jobs:
  delegate:
    uses: ./.github/workflows/inner.yaml
""",
        )
        _write(workflows, "inner.yaml", "on:\n  workflow_call:\n" + ALWAYS_JOB)

        assert _immune_keys(workflows) == ["inner.yaml:stage"]

    def test_a_job_with_its_own_cancelling_concurrency_is_judged(self, workflows: Path) -> None:
        """
        A job may carry `concurrency:` while its workflow carries none, and
        that group cancels the job just as a workflow-level one would. Reading
        only the workflow level leaves such a job permanently unguarded; three
        workflows across these repositories have this shape.
        """
        _write(
            workflows,
            "observability.yaml",
            """
on: push
jobs:
  publish:
    concurrency:
      group: observability-${{ github.ref }}
      cancel-in-progress: true
    if: always()
    runs-on: ubuntu-24.04
    steps: [{run: 'true'}]
""",
        )

        assert _immune_keys(workflows) == ["observability.yaml:publish"]

    def test_a_job_whose_own_concurrency_only_queues_is_left_alone(self, workflows: Path) -> None:
        _write(
            workflows,
            "observability.yaml",
            """
on: push
jobs:
  publish:
    concurrency:
      group: observability
      cancel-in-progress: false
    if: always()
    runs-on: ubuntu-24.04
    steps: [{run: 'true'}]
""",
        )

        assert find_cancel_immune_jobs(workflows) == []


class TestTheCancellationAssertionReportsUsefully:
    def test_it_names_each_offender_and_how_to_fix_it(self, workflows: Path) -> None:
        _write(
            workflows,
            "validate.yaml",
            CANCELLING_HEADER
            + """
jobs:
  plan:
    if: always() && needs.guard.result == 'skipped'
    runs-on: ubuntu-24.04
    steps: [{run: 'true'}]
""",
        )

        with pytest.raises(AssertionError) as failure:
            assert_no_cancel_immune_jobs(workflows)

        message = str(failure.value)
        assert "validate.yaml:plan" in message
        assert "needs.guard.result == 'skipped'" in message
        assert "!cancelled()" in message

    def test_an_allowed_job_is_accepted_while_its_neighbour_still_fails(self, workflows: Path) -> None:
        _write(
            workflows,
            "validate.yaml",
            CANCELLING_HEADER
            + """
jobs:
  plan:
    if: always()
    runs-on: ubuntu-24.04
    steps: [{run: 'true'}]
  publish:
    if: always()
    runs-on: ubuntu-24.04
    steps: [{run: 'true'}]
""",
        )

        assert_no_cancel_immune_jobs(workflows, allow=["validate.yaml:plan", "validate.yaml:publish"])

        with pytest.raises(AssertionError, match="validate.yaml:publish"):
            assert_no_cancel_immune_jobs(workflows, allow=["validate.yaml:plan"])

    def test_a_stale_allow_entry_is_reported_so_it_gets_removed(self, workflows: Path) -> None:
        """An allow entry that no longer matches anything is drift, not silence."""
        _write(
            workflows,
            "validate.yaml",
            CANCELLING_HEADER
            + """
jobs:
  fine:
    if: "!cancelled()"
    runs-on: ubuntu-24.04
    steps: [{run: 'true'}]
""",
        )

        with pytest.raises(AssertionError, match="validate.yaml:departed"):
            assert_no_cancel_immune_jobs(workflows, allow=["validate.yaml:departed"])

    def test_an_empty_directory_is_a_failure_not_a_pass(self, workflows: Path) -> None:
        """Shared with the base-branch check: a vacuous invariant is silent green."""
        with pytest.raises(AssertionError, match="No workflow files found"):
            assert_no_cancel_immune_jobs(workflows)

    def test_an_unparseable_workflow_names_the_file(self, workflows: Path) -> None:
        _write(workflows, "broken.yaml", "on: push\njobs:\n  a: [unclosed\n")

        with pytest.raises(ValueError, match="broken.yaml"):
            find_cancel_immune_jobs(workflows)


def test_backend_commons_own_workflows_yield_to_cancellation() -> None:
    """The repository that ships the rule has to satisfy it."""
    assert_no_cancel_immune_jobs(Path(__file__).parents[2] / ".github" / "workflows")


BROKEN_SKIPPED_ANCESTOR_WORKFLOW = """
on:
  pull_request:
    types: [opened, synchronize]
jobs:
  release-admission:
    if: >-
      github.event_name == 'pull_request' &&
      github.event.pull_request.head.ref == 'release-please--branches--main'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  plan:
    needs: release-admission
    if: >-
      ${{ !cancelled() &&
          (needs.release-admission.result == 'skipped' ||
           (needs.release-admission.result == 'success' && needs.release-admission.outputs.release_only != 'true')) }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  schema-check:
    needs: [plan]
    if: ${{ needs.plan.result == 'success' && needs.plan.outputs.run_schema == 'true' }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  worker-contracts:
    needs: [plan]
    if: ${{ contains(github.event.pull_request.labels.*.name, 'test:workers') || github.event_name == 'schedule' }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  search-tests:
    needs: [plan]
    if: ${{ needs.plan.result == 'success' && needs.plan.outputs.run_search == 'true' }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  migrations:
    needs:
      - plan
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  already-safe:
    needs: [plan]
    if: ${{ !cancelled() && needs.plan.result == 'success' && needs.plan.outputs.run_unit == 'true' }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  gate:
    needs: [release-admission, plan, schema-check, worker-contracts, search-tests, migrations, already-safe]
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
"""


FIXED_SKIPPED_ANCESTOR_WORKFLOW = """
on:
  pull_request:
    types: [opened, synchronize]
jobs:
  release-admission:
    if: >-
      github.event_name == 'pull_request' &&
      github.event.pull_request.head.ref == 'release-please--branches--main'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  plan:
    needs: release-admission
    if: >-
      ${{ !cancelled() &&
          (needs.release-admission.result == 'skipped' ||
           (needs.release-admission.result == 'success' && needs.release-admission.outputs.release_only != 'true')) }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  schema-check:
    needs: [plan]
    if: ${{ !cancelled() && needs.plan.result == 'success' && needs.plan.outputs.run_schema == 'true' }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  worker-contracts:
    needs: [plan]
    if: >-
      ${{ !cancelled() && needs.plan.result == 'success' && (
        contains(github.event.pull_request.labels.*.name, 'test:workers') ||
        github.event_name == 'schedule'
      ) }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  search-tests:
    needs: [plan]
    if: ${{ !cancelled() && needs.plan.result == 'success' && needs.plan.outputs.run_search == 'true' }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  migrations:
    needs: [plan]
    if: ${{ !cancelled() && needs.plan.result == 'success' }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  gate:
    needs: [release-admission, plan, schema-check, worker-contracts, search-tests, migrations]
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
"""


class TestImplicitSuccessOnSkippedAncestors:
    def test_broken_downstream_jobs_after_skipped_classifier_are_all_flagged_and_fixed_workflow_passes(
        self, workflows: Path
    ) -> None:
        """INVARIANT: jobs relying on implicit success() behind a skip-tolerant planner are caught; fixed ones pass."""
        _write(workflows, "ci.yaml", BROKEN_SKIPPED_ANCESTOR_WORKFLOW)

        findings = find_implicit_success_on_skipped_ancestors(workflows)
        assert [item.key for item in findings] == [
            "ci.yaml:schema-check",
            "ci.yaml:worker-contracts",
            "ci.yaml:search-tests",
            "ci.yaml:migrations",
        ]
        assert all(item.skipped_ancestors == ("release-admission",) for item in findings)
        assert findings[-1].condition is None

        with pytest.raises(AssertionError) as failure:
            assert_no_implicit_success_on_skipped_ancestors(workflows)
        message = str(failure.value)
        assert "ci.yaml:schema-check" in message
        assert "release-admission" in message
        assert "!cancelled()" in message

        _write(workflows, "ci.yaml", FIXED_SKIPPED_ANCESTOR_WORKFLOW)
        assert_no_implicit_success_on_skipped_ancestors(workflows)

    def test_transitive_chains_through_status_guarded_and_implicit_jobs_are_flagged(self, workflows: Path) -> None:
        """INVARIANT: skipped-ancestor propagation reaches multi-hop downstream jobs too."""
        _write(
            workflows,
            "chain.yaml",
            """
on: pull_request
jobs:
  guard:
    if: github.run_attempt > 1
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  plan:
    needs: [guard]
    if: >-
      !cancelled() && (needs.guard.result == 'skipped' || needs.guard.outputs.current == 'true')
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  build:
    needs: [plan]
    if: >-
      !cancelled() && needs.plan.result == 'success'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  verify-build:
    needs: [build]
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  publish-summary:
    needs: [verify-build]
    if: needs.verify-build.outputs.ready == 'true'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
""",
        )

        findings = find_implicit_success_on_skipped_ancestors(workflows)
        assert [item.key for item in findings] == ["chain.yaml:verify-build", "chain.yaml:publish-summary"]
        assert all(item.skipped_ancestors == ("guard",) for item in findings)

    @pytest.mark.parametrize(
        ("bridge_if", "downstream_if", "expected_flagged"),
        [
            ("!cancelled()", None, True),
            ("always()", "needs.plan.outputs.run == 'true'", True),
            ("!failure()", "needs.plan.outputs.run == 'true'", True),
            ("!success()", "needs.plan.outputs.run == 'true'", True),
            ("!(cancelled()) && (needs.early.result == 'skipped' || needs.early.result == 'success')", True, True),
            ("!cancelled() && needs.early.result == 'success' || inputs.force == 'true'", None, True),
            # Negative controls: must stay quiet with zero false positives.
            ("!cancelled() && needs.early.result == 'success'", None, False),
            ("!cancelled() && (needs.early.result == 'success')", "needs.plan.outputs.run == 'true'", False),
            ("!cancelled() && ('success' == needs.early.result)", None, False),
            ("(!cancelled() && needs.early.result == 'success') && inputs.flag == 'on'", None, False),
            ("success() && needs.early.outputs.ok == 'true'", None, False),
            ("!cancelled()", "success() && needs.plan.outputs.run == 'true'", False),
            ("!cancelled()", False, False),
            ("!cancelled() && needs.early.result == 'success' && inputs.x == 'a || b'", None, False),
            ("!cancelled()", "${{ false }}", False),
            ("!cancelled()", "github.event.title == 'it''s always()'", True),
            # Quoted status-function names in string literals do not count as real status calls.
            ("!cancelled()", "github.event.comment.body == 'always()'", True),
            ("github.event.comment.body == 'always()'", None, False),
        ],
    )
    def test_status_function_and_conjunction_controls(
        self,
        workflows: Path,
        bridge_if: str,
        downstream_if: str | bool | None,
        expected_flagged: bool,
    ) -> None:
        downstream: dict[str, object] = {"needs": ["plan"], "runs-on": "ubuntu-latest", "steps": [{"run": "true"}]}
        if downstream_if is not None:
            downstream["if"] = downstream_if
        doc = {
            "on": "pull_request",
            "jobs": {
                "early": {
                    "if": "github.head_ref == 'release-please--branches--main'",
                    "runs-on": "ubuntu-latest",
                    "steps": [{"run": "true"}],
                },
                "plan": {
                    "needs": ["early"],
                    "if": bridge_if,
                    "runs-on": "ubuntu-latest",
                    "steps": [{"run": "true"}],
                },
                "downstream": downstream,
            },
        }
        _write(workflows, "control.yaml", yaml.safe_dump(doc, sort_keys=False))

        keys = [item.key for item in find_implicit_success_on_skipped_ancestors(workflows)]
        assert keys == (["control.yaml:downstream"] if expected_flagged else [])

    def test_direct_dependency_on_conditional_job_and_unconditional_ancestors_stay_quiet(
        self, workflows: Path
    ) -> None:
        """INVARIANT: ordinary conditional chains without a skip-tolerant bridge are never false positives."""
        _write(
            workflows,
            "normal.yaml",
            """
on: pull_request
jobs:
  detect:
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  deploy:
    needs: [detect]
    if: needs.detect.outputs.changed == 'true'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  claim:
    needs: [detect, deploy]
    if: needs.detect.outputs.mode == 'deploy'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  unconditional-bridge:
    needs: [detect]
    if: ${{ (!cancelled()) }}
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  after-unconditional:
    needs: [unconditional-bridge]
    if: needs.unconditional-bridge.outputs.run == 'true'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  early-optional:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  skip-tolerant:
    needs: [early-optional]
    if: >-
      !cancelled() && needs.early-optional.result != 'failure'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  diamond-requires-early:
    needs: [early-optional, skip-tolerant]
    if: >-
      !cancelled() && needs.early-optional.result == 'success' && needs.skip-tolerant.result == 'success'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  after-diamond:
    needs: [diamond-requires-early]
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
""",
        )

        assert find_implicit_success_on_skipped_ancestors(workflows) == []

    def test_allow_stale_allow_empty_dir_and_cyclic_needs_are_handled_safely(self, workflows: Path) -> None:
        with pytest.raises(AssertionError, match="No workflow files found"):
            assert_no_implicit_success_on_skipped_ancestors(workflows)

        _write(workflows, "ci.yaml", BROKEN_SKIPPED_ANCESTOR_WORKFLOW)
        all_four = {
            "ci.yaml:schema-check",
            "ci.yaml:worker-contracts",
            "ci.yaml:search-tests",
            "ci.yaml:migrations",
        }
        assert_no_implicit_success_on_skipped_ancestors(workflows, allow=all_four)

        with pytest.raises(AssertionError, match="ci.yaml:stale-job"):
            assert_no_implicit_success_on_skipped_ancestors(workflows, allow=all_four | {"ci.yaml:stale-job"})

        # Malformed cyclic needs must terminate cleanly rather than recurse forever.
        _write(
            workflows,
            "ci.yaml",
            """
on: pull_request
jobs:
  a:
    needs: [b]
    if: >-
      !cancelled() && github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
  b:
    needs: [a]
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps: [{run: 'true'}]
""",
        )
        assert [item.key for item in find_implicit_success_on_skipped_ancestors(workflows)] == ["ci.yaml:b"]


def _release_scope_workflow(
    *,
    triggers: object = "pull_request",
    workflow_permissions: object = None,
    job_permissions: object = None,
    include_job_permissions: bool = False,
    steps: list[dict[str, object]],
) -> str:
    job: dict[str, object] = {"runs-on": "ubuntu-latest", "steps": steps}
    if include_job_permissions:
        job["permissions"] = job_permissions
    doc: dict[str, object] = {"on": triggers, "jobs": {"release-scope": job}}
    if workflow_permissions is not None:
        doc["permissions"] = workflow_permissions
    return yaml.safe_dump(doc, sort_keys=False)


class TestReleaseScopeWiring:
    def test_missing_pull_requests_read_with_foreign_checkout_flags_only_permissions_and_passes_when_fixed(
        self, workflows: Path
    ) -> None:
        """INVARIANT: missing pull-requests: read is caught while a foreign repo fetch-depth: 1 checkout is ignored."""
        broken_steps: list[dict[str, object]] = [
            {"uses": "actions/checkout@v6", "with": {"fetch-depth": 0, "persist-credentials": False}},
            {
                "uses": "actions/checkout@v6",
                "with": {"repository": "gigaverse-app/ci-esta", "ref": "v1", "path": ".ci-esta", "fetch-depth": 1},
            },
            {
                "uses": "./.ci-esta/actions/release-scope",
                "with": {"profile": "services", "branch": "release-please--branches--main"},
            },
        ]
        _write(
            workflows,
            "testing.yaml",
            _release_scope_workflow(
                include_job_permissions=True,
                job_permissions={"contents": "read"},
                steps=broken_steps,
            ),
        )

        issues = find_release_scope_wiring_issues(workflows)
        assert [issue.key for issue in issues] == ["testing.yaml:release-scope:missing-permissions"]
        assert "pull-requests: read" in issues[0].detail

        with pytest.raises(AssertionError, match="pull-requests: read"):
            assert_release_scope_wiring(workflows)

        fixed_steps: list[dict[str, object]] = [
            {"uses": "actions/checkout@v7", "with": {"fetch-depth": 2, "persist-credentials": False}},
            {
                "uses": "gigaverse-app/ci-esta/actions/release-scope@v1",
                "with": {"profile": "services", "branch": "release-please--branches--main"},
            },
        ]
        _write(
            workflows,
            "testing.yaml",
            _release_scope_workflow(
                include_job_permissions=True,
                job_permissions={"contents": "read", "pull-requests": "read"},
                steps=fixed_steps,
            ),
        )
        assert_release_scope_wiring(workflows)

    @pytest.mark.parametrize(
        ("workflow_perms", "include_job_perms", "job_perms", "triggers", "expect_missing"),
        [
            ({"contents": "read", "pull-requests": "read"}, False, None, "pull_request", False),
            ({"contents": "write", "pull-requests": "write"}, False, None, "pull_request", False),
            ("read-all", False, None, "pull_request", False),
            ("write-all", False, None, "pull_request", False),
            (None, True, {"contents": "read", "pull-requests": "read"}, "pull_request", False),
            # Pure reusable workflow without permissions inherits caller grant.
            (None, False, None, "workflow_call", False),
            (None, False, None, {"workflow_call": None}, False),
            # Broken permission configurations:
            (None, False, None, "pull_request", True),
            ({"contents": "read"}, False, None, "pull_request", True),
            ({"pull-requests": "read"}, False, None, "pull_request", True),
            ({"contents": "read", "pull-requests": "none"}, False, None, "pull_request", True),
            # Job-level permissions block completely replaces workflow-level permissions (including `{}`).
            ({"contents": "read", "pull-requests": "read"}, True, {"contents": "read"}, "pull_request", True),
            ({"contents": "read", "pull-requests": "read"}, True, {}, "pull_request", True),
            # Reusable workflow that explicitly sets narrow permissions still fails.
            ({"contents": "read"}, False, None, "workflow_call", True),
        ],
    )
    def test_permission_inheritance_and_override_semantics(
        self,
        workflows: Path,
        workflow_perms: object,
        include_job_perms: bool,
        job_perms: object,
        triggers: object,
        expect_missing: bool,
    ) -> None:
        steps: list[dict[str, object]] = [
            {"uses": "actions/checkout@v7", "with": {"fetch-depth": 2}},
            {"uses": "gigaverse-app/ci-esta/actions/release-scope@v1", "with": {"profile": "python", "branch": "rp"}},
        ]
        _write(
            workflows,
            "perms.yaml",
            _release_scope_workflow(
                triggers=triggers,
                workflow_permissions=workflow_perms,
                include_job_permissions=include_job_perms,
                job_permissions=job_perms,
                steps=steps,
            ),
        )

        codes = [issue.code for issue in find_release_scope_wiring_issues(workflows)]
        assert codes == ([ReleaseScopeIssueCode.MISSING_PERMISSIONS] if expect_missing else [])

    @pytest.mark.parametrize(
        ("checkout_with", "extra_steps", "expected_codes"),
        [
            ({"fetch-depth": 0}, [], []),
            ({"fetch-depth": 2}, [], []),
            ({"fetch-depth": 3}, [], []),
            ({"fetch-depth": "2"}, [], []),
            ({"fetch-depth": "${{ 0 }}"}, [], []),
            # Dynamic expression (e.g. conditional depth by head_ref) must not false-positive.
            ({"fetch-depth": "${{ github.head_ref == 'release-please--branches--main' && '0' || '1' }}"}, [], []),
            # Explicit git fetch after shallow checkout deepens history before release-scope.
            ({"fetch-depth": 1}, [{"run": "git fetch --depth=2 origin HEAD"}], []),
            # Explicit merge commit ref is valid.
            ({"fetch-depth": 2, "ref": "${{ github.sha }}"}, [], []),
            # Explicit root repo/path checkouts are still inspected (case-insensitively).
            (
                {"repository": "${{ GITHUB.REPOSITORY }}", "path": "./", "fetch-depth": 1},
                [],
                [ReleaseScopeIssueCode.SHALLOW_CHECKOUT],
            ),
            (
                {"repository": "${{ github.repository }}", "path": "./.", "fetch-depth": 2},
                [],
                [],
            ),
            # Broken checkout configurations:
            ({}, [], [ReleaseScopeIssueCode.SHALLOW_CHECKOUT]),
            ({"fetch-depth": 1}, [], [ReleaseScopeIssueCode.SHALLOW_CHECKOUT]),
            ({"fetch-depth": "1"}, [], [ReleaseScopeIssueCode.SHALLOW_CHECKOUT]),
            ({"fetch-depth": "${{ 1 }}"}, [], [ReleaseScopeIssueCode.SHALLOW_CHECKOUT]),
            ({"fetch-depth": 2, "ref": "${{ github.event.pull_request.head.sha }}"}, [], [ReleaseScopeIssueCode.DIRECT_HEAD_CHECKOUT]),
            ({"fetch-depth": 2, "ref": "${{ github.head_ref }}"}, [], [ReleaseScopeIssueCode.DIRECT_HEAD_CHECKOUT]),
            (
                {"fetch-depth": 1, "ref": "${{ github.event.pull_request.head.sha }}"},
                [],
                [ReleaseScopeIssueCode.SHALLOW_CHECKOUT, ReleaseScopeIssueCode.DIRECT_HEAD_CHECKOUT],
            ),
        ],
    )
    def test_checkout_depth_and_ref_controls(
        self,
        workflows: Path,
        checkout_with: dict[str, object],
        extra_steps: list[dict[str, object]],
        expected_codes: list[ReleaseScopeIssueCode],
    ) -> None:
        checkout: dict[str, object] = {"uses": "actions/checkout@v7"}
        if checkout_with:
            checkout["with"] = checkout_with
        steps: list[dict[str, object]] = [
            checkout,
            *extra_steps,
            {"uses": "./actions/release-scope", "with": {"profile": "python", "branch": "rp"}},
        ]
        _write(
            workflows,
            "depth.yaml",
            _release_scope_workflow(
                workflow_permissions={"contents": "read", "pull-requests": "read"},
                steps=steps,
            ),
        )

        assert [issue.code for issue in find_release_scope_wiring_issues(workflows)] == expected_codes

    def test_missing_checkout_is_flagged_unless_custom_local_action_precedes_it(self, workflows: Path) -> None:
        _write(
            workflows,
            "missing.yaml",
            _release_scope_workflow(
                workflow_permissions={"contents": "read", "pull-requests": "read"},
                steps=[
                    {"run": "echo preparing"},
                    {"uses": "gigaverse-app/ci-esta/actions/measure-runner-cpu@v1"},
                    {"uses": "gigaverse-app/ci-esta/actions/release-scope@v1"},
                ],
            ),
        )
        assert [issue.code for issue in find_release_scope_wiring_issues(workflows)] == [
            ReleaseScopeIssueCode.MISSING_CHECKOUT
        ]

        # Negative control: a local composite wrapper may perform the checkout internally.
        _write(
            workflows,
            "missing.yaml",
            _release_scope_workflow(
                workflow_permissions={"contents": "read", "pull-requests": "read"},
                steps=[
                    {"uses": "./.github/actions/checkout-pr"},
                    {"uses": "gigaverse-app/ci-esta/actions/release-scope@v1"},
                ],
            ),
        )
        assert find_release_scope_wiring_issues(workflows) == []

    def test_unrelated_action_and_allow_with_stale_check(self, workflows: Path) -> None:
        with pytest.raises(AssertionError, match="No workflow files found"):
            assert_release_scope_wiring(workflows)

        _write(
            workflows,
            "other.yaml",
            _release_scope_workflow(
                steps=[{"uses": "some-other-org/other-repo/actions/release-scope@v1"}],
            ),
        )
        assert_release_scope_wiring(workflows)

        _write(
            workflows,
            "broken.yaml",
            _release_scope_workflow(
                workflow_permissions={"contents": "read"},
                steps=[
                    {"uses": "Actions/Checkout@v7"},
                    {"uses": "Gigaverse-App/CI-Esta/actions/release-scope@v1"},
                ],
            ),
        )
        allowed = {
            "broken.yaml:release-scope:missing-permissions",
            "broken.yaml:release-scope:shallow-checkout",
        }
        assert_release_scope_wiring(workflows, allow=allowed)

        with pytest.raises(AssertionError, match="broken.yaml:release-scope:missing-checkout"):
            assert_release_scope_wiring(workflows, allow=allowed | {"broken.yaml:release-scope:missing-checkout"})


def test_ci_esta_workflows_avoid_implicit_success_on_skipped_ancestors() -> None:
    """The repository that ships the guard must satisfy it across all workflows."""
    assert_no_implicit_success_on_skipped_ancestors(Path(__file__).parents[2] / ".github" / "workflows")


def test_ci_esta_workflows_wire_release_scope_correctly() -> None:
    """The repository that ships actions/release-scope must wire its own caller correctly."""
    assert_release_scope_wiring(Path(__file__).parents[2] / ".github" / "workflows")
