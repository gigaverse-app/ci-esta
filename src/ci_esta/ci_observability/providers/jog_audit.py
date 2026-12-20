"""Static workflow advice for jobs that can run on Jog."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ci_esta.ci_observability.providers.jog_catalog import JOG_RATES

if TYPE_CHECKING:
    from ci_esta.adoption import Scalar, Suggestion, _Job


def audit(source: str, job_id: str, job: _Job) -> tuple[list[str], list[Suggestion]]:
    labels, multiple = _job_jog_labels(job.runs_on)
    return labels, _jog_job_findings(source, job_id, job, labels, multiple)


JOG_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/jog/"
JOG_EXPR_LABEL = re.compile(r"""['"](jog(?:-max)?(?:-(?:2|4|8|16|32)vcpu)?)['"]""")
JOG_AUTO_PACKAGE_CACHE_PATHS = frozenset({
    "~/.npm",
    "$home/.npm",
    "~/.cache/pip",
    "$home/.cache/pip",
    "~/.cargo/registry",
    "$home/.cargo/registry",
    "~/.cargo/git",
    "$home/.cargo/git",
    "~/.hex",
    "$home/.hex",
    "/var/cache/apt",
})
CUSTOM_REGISTRY_ENV = frozenset({
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "NPM_CONFIG_REGISTRY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "SCCACHE_DIR",
})


def _job_jog_labels(runs_on: Scalar | list[Scalar] | dict[str, Scalar]) -> tuple[list[str], bool]:
    """Return (jog_labels, has_multiple_labels_with_jog) for a job's runs-on field."""
    if isinstance(runs_on, dict):
        runs_on = runs_on.get("labels")
    if isinstance(runs_on, str):
        stripped = runs_on.strip()
        if stripped in JOG_RATES:
            return [stripped], False
        found = sorted({match for match in JOG_EXPR_LABEL.findall(stripped) if match in JOG_RATES})
        return found, False
    if isinstance(runs_on, list):
        literals = [item.strip() for item in runs_on if isinstance(item, str)]
        found = sorted({item for item in literals if item in JOG_RATES})
        return found, bool(found) and len(runs_on) > 1
    return [], False


def _jog_job_findings(source: str, job_id: str, job: _Job, jog_labels: list[str], multi_label: bool) -> list[Suggestion]:
    if not jog_labels:
        return []
    from ci_esta.adoption import Suggestion

    findings: list[Suggestion] = []
    if multi_label:
        findings.append(Suggestion(
            id="jog-single-label",
            advice=(f"{source}: '{job_id}' combines a Jog label ({', '.join(jog_labels)}) with other runs-on labels. "
                    "Jog requires exactly one Jog label per job (for example `runs-on: jog`); extra labels such as "
                    "`self-hosted` leave the job queued."),
            evidence=[source],
            guide=JOG_GUIDE,
        ))

    buildx_steps = [step for step in job.steps if step.uses.split("@", 1)[0] == "docker/setup-buildx-action"]
    bypass_auto_docker = False
    has_container_driver = False
    for step in buildx_steps:
        driver = str(step.inputs.get("driver", "")).strip()
        driver_opts = str(step.inputs.get("driver-opts", ""))
        pinned_version = str(step.inputs.get("version", "")).strip()
        if driver in {"remote", "kubernetes"} or "image=" in driver_opts or pinned_version:
            bypass_auto_docker = True
        if driver == "docker-container" and "image=" not in driver_opts:
            has_container_driver = True

    docker_builds = [
        step for step in job.steps
        if step.uses.split("@", 1)[0] in {"docker/build-push-action", "docker/bake-action"}
    ]
    needs_multiplatform = any(
        "," in str(step.inputs.get("platforms", ""))
        or any(arch in str(step.inputs.get("platforms", "")).lower() for arch in ("arm64", "arm/", "386", "ppc64", "s390x"))
        for step in docker_builds
    )
    if any(step.inputs.get("builder") or "${{" in str(step.inputs.get("platforms", "")) for step in docker_builds):
        bypass_auto_docker = True
    if docker_builds and has_container_driver and not needs_multiplatform and not bypass_auto_docker:
        findings.append(Suggestion(
            id="jog-docker-container-driver",
            advice=(f"{source}: '{job_id}' runs on Jog and configures docker/setup-buildx-action with "
                    "`driver: docker-container` without multi-platform builds. Keep the default Docker driver so "
                    "Jog's automatic Docker BuildKit layer cache applies directly."),
            evidence=[source],
            guide=JOG_GUIDE,
        ))
    if not bypass_auto_docker and any(
        "type=gha" in str(step.inputs.get("cache-from", "")) or "type=gha" in str(step.inputs.get("cache-to", ""))
        for step in docker_builds
    ):
        findings.append(Suggestion(
            id="jog-docker-gha-cache",
            advice=(f"{source}: '{job_id}' runs on Jog and sets `type=gha` Docker cache on a default builder. "
                    "Jog caches Docker BuildKit layers automatically; remove `cache-from: type=gha` and "
                    "`cache-to: type=gha` to avoid duplicate layer uploads and fallback lookups."),
            evidence=[source],
            guide=JOG_GUIDE,
        ))

    job_env_keys = set(job.env)
    for step in job.steps:
        job_env_keys.update(step.env)
        if step.inputs.get("registry-url") or step.inputs.get("registry"):
            return findings
    for step in job.steps:
        action_name = step.uses.split("@", 1)[0]
        if action_name not in {"actions/cache", "actions/cache/restore"}:
            continue
        if (job_env_keys | set(step.env)) & CUSTOM_REGISTRY_ENV:
            continue
        raw_path = str(step.inputs.get("path", ""))
        paths = [
            line.strip().rstrip("/").lower()
            for line in raw_path.splitlines()
            if line.strip() and not line.strip().startswith("!")
        ]
        if paths and all(path in JOG_AUTO_PACKAGE_CACHE_PATHS for path in paths):
            findings.append(Suggestion(
                id="jog-redundant-package-cache",
                advice=(f"{source}: '{job_id}' manually caches global package download paths ({', '.join(paths)}) "
                        "on a Jog runner. Jog accelerates public npm/pip/Cargo/Hex/apt downloads automatically; "
                        "keep manual caches focused on project build outputs or validated virtualenvs."),
                evidence=[source],
                guide=JOG_GUIDE,
            ))
            break
    return findings
