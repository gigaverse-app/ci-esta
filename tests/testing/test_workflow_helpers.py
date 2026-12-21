"""Verify generic workflow admission and validation-gate helpers against GitHub Actions semantics."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ci_esta.testing.workflow_helpers import find_step, gate_requires, job_admitted

ROOT = Path(__file__).resolve().parents[2]


class TestFindStep:
    def test_finds_step_by_id_or_name_and_raises_on_missing(self) -> None:
        steps = [{"id": "plan", "name": "Plan work"}, {"name": "Run tests"}]
        assert find_step(steps, "plan") is steps[0]
        assert find_step(steps, "Run tests", key="name") is steps[1]
        with pytest.raises(KeyError, match="missing"):
            find_step(steps, "missing")


class TestJobAdmitted:
    @pytest.mark.parametrize(
        ("upstream_result", "cancelled", "expected"),
        [
            ("success", False, True),
            ("skipped", False, False),
            ("failure", False, False),
            ("cancelled", False, False),
            (None, False, False),
            ("success", True, False),
        ],
    )
    def test_omitted_if_defaults_to_github_success_and_blocks_skipped_ancestors(
        self, upstream_result: str | None, cancelled: bool, expected: bool
    ) -> None:
        """INVARIANT: a job without `if:` skips whenever any direct `needs` ancestor is not `success`."""
        job = {"needs": ["plan"]}
        needs = {"plan": {} if upstream_result is None else {"result": upstream_result}}
        assert job_admitted(job, {"needs": needs}, cancelled=cancelled) is expected

    @pytest.mark.parametrize(
        ("upstream_result", "expected"),
        [
            ("success", True),
            ("skipped", False),
            ("failure", False),
            ("cancelled", False),
            (None, False),
        ],
    )
    def test_if_without_status_function_implicitly_requires_every_needed_ancestor_to_succeed(
        self, upstream_result: str | None, expected: bool
    ) -> None:
        """
        INVARIANT: without an explicit status-check function, GitHub prepends `success()`,
        so a skipped ancestor still blocks a job whose `if:` expression alone looks truthy.
        """
        # `None != 'off'` would evaluate to True if implicit `success()` were omitted.
        job = {"needs": "plan", "if": "needs.plan.outputs.flag != 'off'"}
        needs = {"plan": {"outputs": {}}}
        if upstream_result is not None:
            needs["plan"]["result"] = upstream_result
        assert job_admitted(job, {"needs": needs}) is expected

    def test_string_literal_named_always_does_not_disable_implicit_success(self) -> None:
        job = {"needs": ["plan"], "if": "needs.plan.outputs.mode != 'always()'"}
        assert job_admitted(job, {"needs": {"plan": {"result": "skipped", "outputs": {}}}}) is False
        assert job_admitted(job, {"needs": {"plan": {"result": "success", "outputs": {}}}}) is True

    @pytest.mark.parametrize(
        ("condition", "upstream_result", "cancelled", "expected"),
        [
            (
                "${{ !cancelled() && (needs.plan.result == 'skipped' || needs.plan.outputs.go == 'true') }}",
                "skipped",
                False,
                True,
            ),
            (
                "${{ !cancelled() && (needs.plan.result == 'skipped' || needs.plan.outputs.go == 'true') }}",
                "skipped",
                True,
                False,
            ),
            ("${{ always() }}", "skipped", True, True),
            ("${{ always() && !cancelled() }}", "failure", False, True),
            ("${{ always() && !cancelled() }}", "failure", True, False),
            ("${{ success() && true }}", "skipped", False, False),
            ("${{ success() && true }}", "success", False, True),
            ("${{ failure() }}", "failure", False, True),
            ("${{ failure() }}", "skipped", False, False),
            ("${{ failure() }}", "failure", True, False),
            ("${{ failure() || cancelled() }}", "skipped", True, True),
            (True, "skipped", False, False),
            (True, "success", False, True),
            (False, "success", False, False),
        ],
    )
    def test_explicit_status_functions_and_cancellation_match_github_semantics(
        self, condition: str | bool, upstream_result: str, cancelled: bool, expected: bool
    ) -> None:
        job = {"needs": ["plan"], "if": condition}
        context = {"needs": {"plan": {"result": upstream_result, "outputs": {"go": "false"}}}}
        assert job_admitted(job, context, cancelled=cancelled) is expected

    def test_short_circuits_guarded_case_insensitive_fromjson(self) -> None:
        job = {
            "needs": ["admission"],
            "if": (
                "${{ !cancelled() && needs.admission.result == 'success' && "
                "needs.admission.outputs.decision != '' && "
                "fromJson(needs.admission.outputs.decision).should_run == 'true' }}"
            ),
        }
        empty_ctx = {"needs": {"admission": {"result": "skipped", "outputs": {"decision": ""}}}}
        active_ctx = {"needs": {"admission": {"result": "success", "outputs": {"decision": '{"should_run":"true"}'}}}}
        assert job_admitted(job, empty_ctx) is False
        assert job_admitted(job, active_ctx) is True

    def test_step_without_needs_evaluates_directly(self) -> None:
        step = {"id": "check", "if": "${{ !cancelled() && needs.plan.outputs.mode == 'full' }}"}
        assert job_admitted(step, {"needs": {"plan": {"outputs": {"mode": "full"}}}}) is True
        assert job_admitted(step, {"needs": {"plan": {"outputs": {"mode": "scoped"}}}}) is False
        assert job_admitted(step, {"needs": {"plan": {"outputs": {"mode": "full"}}}}, cancelled=True) is False


class TestGateRequires:
    def test_required_map_evaluates_only_requested_entry_and_handles_fromjson(self) -> None:
        jobs = {
            "gate": {
                "needs": ["plan", "release-scope", "security"],
                "steps": [
                    {
                        "uses": "gigaverse-app/ci-esta/actions/validation-gate@v1",
                        "with": {
                            "required": (
                                '{"release-scope": false,\n'
                                " \"plan\": ${{ needs.release-scope.result != 'success' || needs.release-scope.outputs.release-only != 'true' }},\n"
                                " \"security\": ${{ needs.admission.outputs.decision != '' && fromJson(needs.admission.outputs.decision).run == 'true' }}}"
                            )
                        },
                    }
                ],
            }
        }
        # Deliberately omit `admission` from context when querying `plan` and `release-scope`.
        release_ctx = {"needs": {"release-scope": {"result": "success", "outputs": {"release-only": "true"}}}}
        normal_ctx = {"needs": {"release-scope": {"result": "skipped", "outputs": {"release-only": ""}}}}
        assert gate_requires(jobs, "release-scope", release_ctx) is False
        assert gate_requires(jobs, "plan", release_ctx) is False
        assert gate_requires(jobs, "plan", normal_ctx) is True

        sec_off = {"needs": {"admission": {"outputs": {"decision": ""}}}}
        sec_on = {"needs": {"admission": {"outputs": {"decision": '{"run":"true"}'}}}}
        assert gate_requires(jobs, "security", sec_off) is False
        assert gate_requires(jobs, "security", sec_on) is True

    def test_required_map_rejects_missing_or_non_boolean_entry(self) -> None:
        jobs = {
            "gate": {
                "needs": ["plan"],
                "steps": [
                    {
                        "uses": "./actions/validation-gate",
                        "with": {"required": '{"plan": ${{ inputs.mode }}}'},
                    }
                ],
            }
        }
        with pytest.raises(KeyError, match="other"):
            gate_requires(jobs, "other", {"inputs": {"mode": "true"}})
        with pytest.raises(ValueError, match="boolean"):
            gate_requires(jobs, "plan", {"inputs": {"mode": "true"}})

    def test_lane_jobs_mode_matches_validation_gate_contract(self) -> None:
        jobs = {
            "validation-gate": {
                "needs": ["plan", "tests", "lint"],
                "steps": [
                    {
                        "uses": "./actions/validation-gate",
                        "with": {
                            "planner": "plan",
                            "lanes": "${{ needs.plan.outputs.lanes || '{}' }}",
                            "lane-jobs": '{"tests":["unit","integration"]}',
                        },
                    }
                ],
            }
        }
        all_false = {
            "needs": {"plan": {"result": "success", "outputs": {"lanes": '{"unit":false,"integration":false}'}}}
        }
        one_true = {"needs": {"plan": {"result": "success", "outputs": {"lanes": '{"unit":false,"integration":true}'}}}}
        failed_plan = {
            "needs": {"plan": {"result": "failure", "outputs": {"lanes": '{"unit":false,"integration":false}'}}}
        }
        assert gate_requires(jobs, "tests", all_false, gate="validation-gate") is False
        assert gate_requires(jobs, "lint", all_false, gate="validation-gate") is True
        assert gate_requires(jobs, "tests", one_true, gate="validation-gate") is True
        assert gate_requires(jobs, "tests", failed_plan, gate="validation-gate") is True

    def test_lane_jobs_rejects_planner_waiving_itself_and_handles_nested_braces_in_defaults(self) -> None:
        jobs = {
            "gate": {
                "needs": ["plan", "tests"],
                "steps": [
                    {
                        "uses": "./actions/validation-gate",
                        "with": {
                            "planner": "plan",
                            "lanes": '${{ needs.plan.outputs.lanes || \'{"nested":{"unit":false}}\' }}',
                            "lane-jobs": '{"plan":["unit"],"tests":["unit"]}',
                        },
                    }
                ],
            }
        }
        ctx = {"needs": {"plan": {"result": "success", "outputs": {"lanes": ""}}}}
        with pytest.raises(ValueError, match="planner cannot waive itself"):
            gate_requires(jobs, "plan", ctx)
        assert gate_requires(jobs, "tests", ctx) is True

    def test_plain_gate_requires_every_direct_need(self) -> None:
        jobs = {
            "gate": {
                "needs": ["unit", "lint"],
                "steps": [{"uses": "gigaverse-app/ci-esta/actions/validation-gate@v1", "with": {"needs": "{}"}}],
            }
        }
        assert gate_requires(jobs, "unit", {}) is True
        with pytest.raises(KeyError, match="unknown"):
            gate_requires(jobs, "unknown", {})

    def test_evaluates_this_repositorys_own_ci_workflow_gate(self) -> None:
        workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        jobs = workflow["jobs"]
        gate_id = next(
            name
            for name, job in jobs.items()
            if any("validation-gate" in str(step.get("uses", "")) for step in job.get("steps", []))
        )
        context = {
            "github": {"event_name": "pull_request"},
            "inputs": {"full-checkpoint": False},
            "needs": {
                "plan": {
                    "result": "success",
                    "outputs": {"lanes": '{"tests":false,"quint":false,"package":true}', "reused": "{}"},
                }
            },
        }
        assert job_admitted(jobs["contracts"], context) is False
        assert gate_requires(jobs, "contracts", context, gate=gate_id) is False
        assert gate_requires(jobs, "quality", context, gate=gate_id) is True


def test_release_waiver_only_allows_explicit_skips_after_verified_classification() -> None:
    inputs = {
        "release-job": "classify",
        "release-only": "${{ needs.classify.outputs.verified }}",
        "release-waive": '["plan"]',
        "required": '{"classify":true,"plan":true,"lint":true}',
    }
    jobs = {
        "gate": {
            "needs": ["classify", "plan", "lint"],
            "steps": [{"uses": "./actions/validation-gate", "with": inputs}],
        }
    }
    for result, flag, plan, expected in [
        ("success", "true", "skipped", False),
        ("failure", "true", "skipped", True),
        ("success", "false", "skipped", True),
        ("success", "true", "failure", True),
    ]:
        context = {"needs": {"classify": {"result": result, "outputs": {"verified": flag}}, "plan": {"result": plan}}}
        assert gate_requires(jobs, "plan", context) is expected
        assert gate_requires(jobs, "lint", context)
