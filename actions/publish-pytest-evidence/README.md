# `publish-pytest-evidence`

Publishes the run-bound commit status consumed by `actions/resolve-pytest-evidence` (`success-status-context`).

## Usage

Run at the end of a merge-gate job after `validation-gate` and any workflow-specific checks, with `if: ${{ always() }}` and `statuses: write` permission. Give the validation-gate step the ID `gate`. A release waiver must skip both planning and tests.

```yaml
- name: Publish pytest evidence status
  if: ${{ always() }}
  continue-on-error: true
  uses: gigaverse-app/ci-esta/actions/publish-pytest-evidence@v1
  with:
    plan-result: ${{ needs.plan.result }}
    test-result: ${{ needs.test.result }}
    gate-status: ${{ job.status }}
    shard-count: ${{ needs.plan.outputs.shard-count }}
    release-only: ${{ steps.gate.outputs.release-only }}
    context: ci-observability/python-tests
```

## Contract and trust boundary

- **No arbitrary SHA targeting:** The target commit SHA, PR base SHA, repository, and `target_url` are derived strictly from GitHub's `context` (`pull_request.head.sha` / `pull_request.base.sha` on `pull_request`, `context.sha` on other events). Action inputs cannot redirect the commit status to another SHA.
- **Reusable proof:** Emits `Default gate passed; base=<40-hex-base-sha>` (`reusable: 'true'`) only on first-attempt, same-repository `pull_request` runs where `gate-status == 'success'`, `plan-result == 'success'`, and either `test-result == 'success'` or (`shard-count == '0'` and `test-result == 'skipped'`).
- **Non-reusable green paths:** Verified release-only skips (`release-only: 'true'`, `plan-result: 'skipped'`, `test-result: 'skipped'`, `gate-status: 'success'`) publish `state: 'success'` with `Release-only metadata change; Python tests skipped` (`reusable: 'false'`). Reruns (`GITHUB_RUN_ATTEMPT != 1`), fork PRs, and non-PR events also publish non-reusable descriptions.
- **Fail closed:** Unknown, empty, failed, or cancelled `gate-status`, `plan-result`, or `test-result` always publishes `state: 'failure'` (`reusable: 'false'`).
- **Retries:** Retries transient GitHub API errors (5xx, 429, 403 rate limits, network errors) up to 3 attempts with linear backoff; permanent 400/401/404/422 errors fail immediately.
- **Permissions:** Requires `statuses: write` on the job token.
