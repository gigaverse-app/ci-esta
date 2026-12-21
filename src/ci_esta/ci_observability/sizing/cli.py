"""Offline CLI for historical runner sizing and opportunity ranking (structured JSON only)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from ci_esta.ci_observability.models import CiObservabilityReportV1, RunnerSkuRateV1
from ci_esta.ci_observability.providers import parse_plugins
from ci_esta.ci_observability.sizing.engine import analyze_sizing
from ci_esta.ci_observability.sizing.extract import extract_report_samples
from ci_esta.ci_observability.sizing.models import JobSizingSampleV1, SizingPolicyV1

_RATES_ADAPTER = TypeAdapter(list[RunnerSkuRateV1])
_SAMPLES_ADAPTER = TypeAdapter(list[JobSizingSampleV1])


def _iter_input_files(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(sorted(p for p in path.rglob("*.json") if p.is_file()))
        else:
            files.append(path)
    return files


def _load_samples_from_file(
    path: Path,
    *,
    rates: list[RunnerSkuRateV1],
    repository_private: bool | None,
    pricing_plugins: tuple[str, ...],
) -> list[JobSizingSampleV1]:
    raw = path.read_bytes()
    report: CiObservabilityReportV1 | None = None
    try:
        report = CiObservabilityReportV1.model_validate_json(raw)
    except ValidationError:
        report = None
    if report is not None:
        return extract_report_samples(
            report,
            rates=rates,
            repository_private=repository_private,
            pricing_plugins=pricing_plugins,
        )
    try:
        return _SAMPLES_ADAPTER.validate_json(raw)
    except ValidationError as error:
        raise ValueError(f"{path}: expected ci-observability/v1 report or list of JobSizingSampleV1 ({error})") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ci-esta sizing",
        description="Analyze saved CI-esta reports or job samples and output structured runner sizing decisions (JSON).",
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="Saved ci-observability/v1 JSON files, JobSizingSampleV1 JSON arrays, or directories containing them",
    )
    parser.add_argument("--output", type=Path, default=None, help="Write SizingPlanV1 JSON to this path instead of stdout")
    parser.add_argument("--policy-file", type=Path, default=None, help="Optional SizingPolicyV1 JSON file")
    parser.add_argument("--runner-sku-rates", type=Path, default=None, help="Optional JSON file of RunnerSkuRateV1 entries")
    parser.add_argument(
        "--runner-pricing-plugins",
        type=parse_plugins,
        default=("auto",),
        help="Comma-separated runner providers, auto for matched runner names, or empty to disable",
    )
    parser.add_argument(
        "--repository-private",
        choices=("true", "false"),
        default=None,
        help="Override repository visibility when reports omit priced standard SKUs",
    )
    parser.add_argument("--min-samples", type=int, default=None, help="Override minimum passing runs before sizing")
    parser.add_argument("--allow-cross-provider", action="store_true", help="Allow modelled cross-provider candidates")
    parser.add_argument("--allow-jog-max", action="store_true", help="Include Jog Max runners as candidate targets")
    args = parser.parse_args(argv)

    try:
        rates = _RATES_ADAPTER.validate_json(args.runner_sku_rates.read_bytes()) if args.runner_sku_rates else []
        policy = SizingPolicyV1.model_validate_json(args.policy_file.read_bytes()) if args.policy_file else SizingPolicyV1()
        updates: dict[str, object] = {}
        if args.min_samples is not None:
            updates["min_samples"] = args.min_samples
        if args.allow_cross_provider:
            updates["allow_cross_provider"] = True
        if args.allow_jog_max:
            updates["allow_jog_max"] = True
        if updates:
            policy = SizingPolicyV1.model_validate({**policy.model_dump(mode="python"), **updates})

        repo_private = None if args.repository_private is None else (args.repository_private == "true")
        files = _iter_input_files(args.inputs)
        if not files:
            raise ValueError("no JSON input files found")
        samples: list[JobSizingSampleV1] = []
        for path in files:
            if not path.is_file():
                raise ValueError(f"input file does not exist: {path}")
            samples.extend(
                _load_samples_from_file(
                    path,
                    rates=rates,
                    repository_private=repo_private,
                    pricing_plugins=args.runner_pricing_plugins,
                )
            )
        plan = analyze_sizing(
            samples,
            policy=policy,
            rates=rates,
            pricing_plugins=args.runner_pricing_plugins,
        )
    except (OSError, ValueError, ValidationError) as error:
        print(f"ci-esta sizing: {error}", file=sys.stderr)
        return 2

    payload = plan.model_dump_json(indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
    else:
        print(payload, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
