"""Tests for scripts/ci/fetch-release.sh, scripts/ci/install-cargo-selective.sh, and setup-cargo-selective."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
FETCH_SCRIPT = ROOT / "scripts/ci/fetch-release.sh"
INSTALL_SCRIPT = ROOT / "scripts/ci/install-cargo-selective.sh"
VALIDATE_ACTIONS = ROOT / "actions/lint-ci-code/validate_actions.py"

PINNED_V020_CHECKSUMS = [
    ("Linux", "x86_64", "x86_64-unknown-linux-gnu", "18cd889de36cf12fcf9cd5f65cc5b9d08d73c1b3af70eab792f0bea4e84dbb68"),
    ("Linux", "aarch64", "aarch64-unknown-linux-gnu", "e72fe19025f503c5e4159bccd06a0880c52e33b1ad3e2e26c9b1fd27dc434bc6"),
    ("Darwin", "arm64", "aarch64-apple-darwin", "70d534b0de67f08a2f194fbf625d9c665f9900911b3d1e3479075f9eb9ee607b"),
    ("Darwin", "x86_64", "x86_64-apple-darwin", "56f06098e91b4f5fcea2f32787439855f8be97982c00db7bbf95b211a25231ff"),
]


def _make_tarball(archive: Path, binary_body: str = "#!/bin/sh\necho 'cargo-selective 0.3.0'\n") -> str:
    with tarfile.open(archive, "w:gz") as tar:
        data = binary_body.encode("utf-8")
        info = tarfile.TarInfo(name="cargo-selective-0.3.0/cargo-selective")
        info.size = len(data)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(data))
    return hashlib.sha256(archive.read_bytes()).hexdigest()


def _clean_path_without_cargo_selective(stub_bin: Path) -> str:
    dirs = [str(stub_bin)]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry) / "cargo-selective"
        if candidate.exists():
            continue
        dirs.append(entry)
    return os.pathsep.join(dirs)


def test_installer_scripts_and_actions_pass_syntax_and_shellcheck() -> None:
    for script in (FETCH_SCRIPT, INSTALL_SCRIPT):
        syntax = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert syntax.returncode == 0, syntax.stderr

    shellcheck = shutil.which("shellcheck")
    if shellcheck is not None:
        sc = subprocess.run(
            [shellcheck, "--format=gcc", str(FETCH_SCRIPT), str(INSTALL_SCRIPT)],
            capture_output=True,
            text=True,
        )
        assert sc.returncode == 0, sc.stdout + sc.stderr

        validate = subprocess.run(
            [
                sys.executable,
                str(VALIDATE_ACTIONS),
                str(ROOT / "actions/lint-ci-code/action.yml"),
                str(ROOT / "actions/setup-cargo-selective/action.yml"),
                str(ROOT / "actions/plan-work/action.yml"),
                str(ROOT / "actions/run-cargo-tests/action.yml"),
            ],
            capture_output=True,
            text=True,
        )
        assert validate.returncode == 0, validate.stdout + validate.stderr


def test_action_manifests_wire_shared_installer_without_duplication() -> None:
    lint_action = (ROOT / "actions/lint-ci-code/action.yml").read_text(encoding="utf-8")
    assert "scripts/ci/fetch-release.sh" in lint_action
    assert "fetch() {" not in lint_action

    setup = yaml.safe_load((ROOT / "actions/setup-cargo-selective/action.yml").read_text(encoding="utf-8"))
    assert setup["runs"]["using"] == "composite"
    assert set(setup["inputs"]) == {"version", "sha256"}
    assert set(setup["outputs"]) == {"available", "version"}
    assert len(setup["runs"]["steps"]) == 1
    assert "install-cargo-selective.sh" in setup["runs"]["steps"][0]["run"]
    assert setup["runs"]["steps"][0].get("continue-on-error") is not True

    plan = yaml.safe_load((ROOT / "actions/plan-work/action.yml").read_text(encoding="utf-8"))
    assert plan["inputs"]["install-cargo-selective"]["default"] == "false"
    plan_install = next(
        step for step in plan["runs"]["steps"] if "install-cargo-selective.sh" in str(step.get("run", ""))
    )
    assert plan_install["continue-on-error"] is True
    assert "steps.tools.outputs.install-cargo-selective == 'true'" in plan_install["if"]

    run_cargo = yaml.safe_load((ROOT / "actions/run-cargo-tests/action.yml").read_text(encoding="utf-8"))
    assert run_cargo["inputs"]["install-cargo-selective"]["default"] == "false"
    nextest_install = next(
        step for step in run_cargo["runs"]["steps"] if step.get("uses") == "taiki-e/install-action@v2"
    )
    assert nextest_install["with"]["tool"] == "cargo-nextest"
    assert "steps.nextest.outputs.available != 'true'" in nextest_install["if"]
    cargo_install = next(
        step for step in run_cargo["runs"]["steps"] if "install-cargo-selective.sh" in str(step.get("run", ""))
    )
    assert "inputs.install-cargo-selective == 'true'" in cargo_install["if"]


@pytest.mark.parametrize(("os_name", "arch", "triple", "expected_sha"), PINNED_V020_CHECKSUMS)
def test_pinned_v020_all_four_platforms_resolve_exact_url_and_checksum(
    tmp_path: Path, os_name: str, arch: str, triple: str, expected_sha: str
) -> None:
    archive = tmp_path / "tampered.tar.gz"
    _make_tarball(archive)
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    url_log = tmp_path / "url.log"
    (stub_bin / "curl").write_text(
        "#!/usr/bin/env bash\n"
        'out=""; url=""\n'
        'for arg in "$@"; do\n'
        '  if [ "${prev:-}" = "--output" ]; then out="$arg"; fi\n'
        '  prev="$arg"; url="$arg"\n'
        "done\n"
        f'printf "%s\\n" "$url" > {str(url_log)!r}\n'
        f'cp {str(archive)!r} "$out"\n',
        encoding="utf-8",
    )
    (stub_bin / "curl").chmod(0o755)

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    env = {
        **os.environ,
        "PATH": _clean_path_without_cargo_selective(stub_bin),
        "RUNNER_TEMP": str(runner_temp),
        "CARGO_SELECTIVE_OS": os_name,
        "CARGO_SELECTIVE_ARCH": arch,
    }
    res = subprocess.run(["bash", str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert f"expected {expected_sha}" in res.stderr
    assert url_log.read_text(encoding="utf-8").strip() == (
        f"https://github.com/aviadr1/cargo-selective/releases/download/v0.2.0/cargo-selective-0.2.0-{triple}.tar.gz"
    )


def test_install_cargo_selective_downloads_verifies_and_rest_api_falls_back(tmp_path: Path) -> None:
    archive = tmp_path / "fixture.tar.gz"
    digest = _make_tarball(archive)

    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    curl_log = tmp_path / "curl.log"
    # Fail direct release download (simulating GitHub 504), then serve REST API tag + asset endpoints!
    (stub_bin / "curl").write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'out=""\n'
        'url=""\n'
        'for arg in "$@"; do\n'
        '  if [ "${prev:-}" = "--output" ]; then out="$arg"; fi\n'
        '  prev="$arg"\n'
        '  url="$arg"\n'
        "done\n"
        f'printf "%s\\n" "$url" >> {str(curl_log)!r}\n'
        'if [[ "$url" == *"/releases/download/"* ]]; then\n'
        "  exit 22\n"
        "fi\n"
        'if [[ "$url" == *"/releases/tags/v0.3.0" ]]; then\n'
        '  printf \'{"assets":[{"id":4242,"name":"cargo-selective-0.3.0-x86_64-unknown-linux-gnu.tar.gz"}]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$url" == *"/releases/assets/4242" ]]; then\n'
        f'  cp {str(archive)!r} "$out"\n'
        "  exit 0\n"
        "fi\n"
        "exit 99\n",
        encoding="utf-8",
    )
    (stub_bin / "curl").chmod(0o755)

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    gh_path = tmp_path / "gh_path.txt"
    gh_out = tmp_path / "gh_out.txt"
    env = {
        **os.environ,
        "PATH": _clean_path_without_cargo_selective(stub_bin),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_PATH": str(gh_path),
        "GITHUB_OUTPUT": str(gh_out),
        "CARGO_SELECTIVE_VERSION": "0.3.0",
        "CARGO_SELECTIVE_SHA256": digest,
        "CARGO_SELECTIVE_OS": "Linux",
        "CARGO_SELECTIVE_ARCH": "x86_64",
    }
    res = subprocess.run(["bash", str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "::warning::Release download failed" in res.stdout

    installed_dir = Path(gh_path.read_text(encoding="utf-8").strip())
    assert installed_dir == runner_temp / "cargo-selective-bin"
    binary = installed_dir / "cargo-selective"
    assert binary.is_file()
    ver_out = subprocess.check_output([str(binary)], text=True).strip()
    assert ver_out == "cargo-selective 0.3.0"

    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert outputs == {"available": "true", "version": "0.3.0"}
    logged = curl_log.read_text(encoding="utf-8").splitlines()
    assert any("/releases/download/v0.3.0/" in line for line in logged)
    assert any("/releases/tags/v0.3.0" in line for line in logged)
    assert any("/releases/assets/4242" in line for line in logged)


def test_install_cargo_selective_checksum_mismatch_hard_fails(tmp_path: Path) -> None:
    archive = tmp_path / "tampered.tar.gz"
    _make_tarball(archive, "#!/bin/sh\necho tampered\n")

    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    (stub_bin / "curl").write_text(
        "#!/usr/bin/env bash\n"
        'while [ $# -gt 0 ]; do\n'
        '  if [ "$1" = "--output" ]; then cp ' + repr(str(archive)) + ' "$2"; exit 0; fi\n'
        "  shift\n"
        "done\n"
        "exit 1\n",
        encoding="utf-8",
    )
    (stub_bin / "curl").chmod(0o755)

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    gh_path = tmp_path / "gh_path.txt"
    gh_out = tmp_path / "gh_out.txt"
    env = {
        **os.environ,
        "PATH": _clean_path_without_cargo_selective(stub_bin),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_PATH": str(gh_path),
        "GITHUB_OUTPUT": str(gh_out),
        "CARGO_SELECTIVE_OS": "Linux",
        "CARGO_SELECTIVE_ARCH": "x86_64",
    }
    res = subprocess.run(["bash", str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "SHA-256 checksum mismatch" in res.stderr
    assert not (runner_temp / "cargo-selective-bin/cargo-selective").exists()
    assert not (runner_temp / "cargo-selective-downloads/cargo-selective-0.2.0-x86_64-unknown-linux-gnu.tar.gz").exists()


def test_install_cargo_selective_custom_version_requires_sha256(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "CARGO_SELECTIVE_VERSION": "0.3.0",
        "CARGO_SELECTIVE_SHA256": "",
    }
    res = subprocess.run(["bash", str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "requires an explicit sha256" in res.stderr


def test_install_cargo_selective_preserves_preinstalled_binary(tmp_path: Path) -> None:
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    (stub_bin / "cargo-selective").write_text("#!/bin/sh\necho 'cargo-selective 0.9.1'\n", encoding="utf-8")
    (stub_bin / "cargo-selective").chmod(0o755)
    marker = tmp_path / "curl-called"
    (stub_bin / "curl").write_text(f"#!/bin/sh\ntouch {str(marker)!r}\nexit 99\n", encoding="utf-8")
    (stub_bin / "curl").chmod(0o755)

    gh_path = tmp_path / "gh_path.txt"
    gh_out = tmp_path / "gh_out.txt"
    env = {
        **os.environ,
        "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_PATH": str(gh_path),
        "GITHUB_OUTPUT": str(gh_out),
    }
    res = subprocess.run(["bash", str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert not marker.exists(), "Preinstalled cargo-selective must prevent downloads"
    assert not gh_path.exists()
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert outputs == {"available": "true", "version": "0.9.1"}


def test_install_cargo_selective_explicit_version_overrides_mismatched_preinstalled(tmp_path: Path) -> None:
    archive = tmp_path / "fixture-0.3.0.tar.gz"
    digest = _make_tarball(archive, "#!/bin/sh\necho 'cargo-selective 0.3.0'\n")

    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    (stub_bin / "cargo-selective").write_text("#!/bin/sh\necho 'cargo-selective 0.2.0'\n", encoding="utf-8")
    (stub_bin / "cargo-selective").chmod(0o755)
    curl_called = tmp_path / "curl-called"
    (stub_bin / "curl").write_text(
        "#!/usr/bin/env bash\n"
        f"touch {str(curl_called)!r}\n"
        'while [ $# -gt 0 ]; do\n'
        f'  if [ "$1" = "--output" ]; then cp {str(archive)!r} "$2"; exit 0; fi\n'
        "  shift\n"
        "done\n"
        "exit 1\n",
        encoding="utf-8",
    )
    (stub_bin / "curl").chmod(0o755)

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    gh_path = tmp_path / "gh_path.txt"
    gh_out = tmp_path / "gh_out.txt"
    env = {
        **os.environ,
        "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_PATH": str(gh_path),
        "GITHUB_OUTPUT": str(gh_out),
        "CARGO_SELECTIVE_VERSION": "0.3.0",
        "CARGO_SELECTIVE_SHA256": digest,
        "CARGO_SELECTIVE_OS": "Linux",
        "CARGO_SELECTIVE_ARCH": "x86_64",
    }
    res = subprocess.run(["bash", str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert curl_called.exists(), "Mismatched preinstalled binary must not satisfy explicit version request"
    installed_dir = Path(gh_path.read_text(encoding="utf-8").strip())
    assert installed_dir == runner_temp / "cargo-selective-bin"
    assert subprocess.check_output([str(installed_dir / "cargo-selective")], text=True).strip() == "cargo-selective 0.3.0"
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert outputs == {"available": "true", "version": "0.3.0"}

    # Matching explicit version preserves the preinstalled binary without downloading.
    curl_called.unlink()
    gh_path_match = tmp_path / "gh_path_match.txt"
    gh_out_match = tmp_path / "gh_out_match.txt"
    env_match = {
        **env,
        "CARGO_SELECTIVE_VERSION": "0.2.0",
        "CARGO_SELECTIVE_SHA256": "",
        "GITHUB_PATH": str(gh_path_match),
        "GITHUB_OUTPUT": str(gh_out_match),
    }
    res_match = subprocess.run(["bash", str(INSTALL_SCRIPT)], env=env_match, capture_output=True, text=True)
    assert res_match.returncode == 0, res_match.stdout + res_match.stderr
    assert not curl_called.exists()
    assert not gh_path_match.exists()
    outputs_match = dict(line.split("=", 1) for line in gh_out_match.read_text(encoding="utf-8").splitlines())
    assert outputs_match == {"available": "true", "version": "0.2.0"}

    # GV R2 #4: leading digits (10.2.0 vs 0.2.0) must never be truncated to match 0.2.0.
    (stub_bin / "cargo-selective").write_text("#!/bin/sh\necho 'cargo-selective 10.2.0'\n", encoding="utf-8")
    (stub_bin / "cargo-selective").chmod(0o755)
    gh_path_10 = tmp_path / "gh_path_10.txt"
    gh_out_10 = tmp_path / "gh_out_10.txt"
    env_10 = {
        **env,
        "CARGO_SELECTIVE_VERSION": "0.2.0",
        "CARGO_SELECTIVE_SHA256": digest,
        "GITHUB_PATH": str(gh_path_10),
        "GITHUB_OUTPUT": str(gh_out_10),
    }
    res_10 = subprocess.run(["bash", str(INSTALL_SCRIPT)], env=env_10, capture_output=True, text=True)
    assert res_10.returncode == 0, res_10.stdout + res_10.stderr
    assert curl_called.exists(), "10.2.0 must not match explicit 0.2.0"
    assert "Preinstalled cargo-selective (10.2.0) does not match requested v0.2.0" in res_10.stderr
    outputs_10 = dict(line.split("=", 1) for line in gh_out_10.read_text(encoding="utf-8").splitlines())
    assert outputs_10 == {"available": "true", "version": "0.2.0"}


def test_install_cargo_selective_unsupported_platform_warns_and_sets_available_false(tmp_path: Path) -> None:
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    gh_out = tmp_path / "gh_out.txt"
    env = {
        **os.environ,
        "PATH": _clean_path_without_cargo_selective(stub_bin),
        "GITHUB_OUTPUT": str(gh_out),
        "CARGO_SELECTIVE_OS": "Windows_NT",
        "CARGO_SELECTIVE_ARCH": "x86_64",
    }
    res = subprocess.run(["bash", str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "::warning::cargo-selective v0.2.0 has no published binary for platform x86_64-pc-windows-msvc" in res.stdout
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert outputs == {"available": "false", "version": ""}
