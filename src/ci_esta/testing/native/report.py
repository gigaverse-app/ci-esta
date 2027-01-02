"""Translate native test-runner measurements through the shared portable report models."""

from __future__ import annotations

import math
from functools import partial
from pathlib import Path

from pydantic import BaseModel

from ci_esta.ci_observability.work_selection import WorkDecisionV1, WorkExecutionV1, WorkSelectionV1
from ci_esta.testing.native.models import ReportContext, TestExecution

report_context = partial(ReportContext.from_environment, required=True)


def write_json(path: Path, value: BaseModel) -> None:
    path.write_text(value.model_dump_json(by_alias=True, exclude_none=False, indent=2) + "\n", encoding="utf-8")


def work_selection_report(
    execution: TestExecution,
    context: ReportContext,
    *,
    provider: str | None = None,
    work_name: str | None = None,
    runtime: str | None = None,
) -> WorkSelectionV1:
    reused = execution.mode == "reused"
    status = "not_run" if reused else "failed" if execution.exit_code else "passed" if execution.complete else "incomplete"
    duration = execution.duration_ms
    return WorkSelectionV1(
        provider=provider if provider is not None else execution.report_provider,
        run_id=context.run_id,
        run_attempt=context.attempt,
        head_sha=context.head_sha,
        input_identity=execution.tested_sha,
        fallback=execution.fallback,
        decisions=[
            WorkDecisionV1(
                name=work_name if work_name is not None else execution.report_work_name,
                decision="reused" if reused else "unaffected" if execution.mode == "none" else "run",
                reason=execution.reason[:1000],
                receipt=execution.receipt if reused else None,
                execution=WorkExecutionV1(
                    mode=execution.mode,
                    status=status,
                    total_files=execution.total_files,
                    executed_files=execution.executed_files,
                    always_run_files=execution.always_run_files,
                    duration_seconds=duration / 1000 if duration is not None and math.isfinite(duration) else None,
                    cpu_count=execution.cpu_count,
                    worker_limit=execution.workers,
                    runner_label=execution.runner_label,
                    tested_sha=execution.tested_sha,
                    base_sha=execution.base or None,
                    runtime=runtime if runtime is not None else execution.report_runtime,
                    previous_failures=execution.previous_failures,
                    previous_failures_outcome=execution.previous_failures_outcome,
                ),
            )
        ],
    )
