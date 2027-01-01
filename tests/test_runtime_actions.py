"""Tests for actions/docker-stage-key and actions/setup-native-postgres."""

# gv:test-dependency: actions/docker-stage-key/action.yml
# gv:test-dependency: actions/docker-stage-key/stage_key.py
# gv:test-dependency: actions/setup-native-postgres/action.yml
# gv:test-dependency: actions/setup-native-postgres/start.sh

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCKER_STAGE_KEY_DIR = ROOT / "actions/docker-stage-key"
DOCKER_STAGE_KEY_SCRIPT = DOCKER_STAGE_KEY_DIR / "stage_key.py"
NATIVE_PG_DIR = ROOT / "actions/setup-native-postgres"
NATIVE_PG_SCRIPT = NATIVE_PG_DIR / "start.sh"
VALIDATE_ACTIONS_SCRIPT = ROOT / "actions/lint-ci-code/validate_actions.py"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _load_stage_key_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("docker_stage_key_module", DOCKER_STAGE_KEY_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


STAGE_KEY = _load_stage_key_module()


def _create_sample_context(tmp_path: Path) -> tuple[Path, Path]:
    """Create a realistic multi-stage Dockerfile and build context for stage-key tests."""
    context = tmp_path / "repo"
    (context / "deps").mkdir(parents=True)
    (context / "scripts").mkdir(parents=True)
    (context / "app").mkdir(parents=True)

    (context / "deps/requirements.lock").write_text("httpx==0.28.1\n", encoding="utf-8")
    (context / "deps/extra.cfg").write_text("mode=fast\n", encoding="utf-8")
    (context / "deps/alt.cfg").write_text("mode=alt\n", encoding="utf-8")
    (context / "deps/unreferenced.txt").write_text("unused\n", encoding="utf-8")

    build_script = context / "scripts/build.sh"
    build_script.write_text("#!/bin/sh\necho build\n", encoding="utf-8")
    build_script.chmod(0o644)

    (context / "scripts/active.cfg").symlink_to("../deps/extra.cfg")
    (context / "app/main.py").write_text("print('runtime v1')\n", encoding="utf-8")

    dockerfile = context / "Dockerfile"
    dockerfile.write_text(
        """# syntax=docker/dockerfile:1.7
ARG BASE_IMAGE=python:3.12-slim
ARG BUILD_TOOL_VERSION=1.0.0
ARG RUNTIME_ONLY_ARG=v1

FROM ${BASE_IMAGE} AS base-toolchain
ARG BUILD_TOOL_VERSION
RUN echo "toolchain=${BUILD_TOOL_VERSION}"

FROM base-toolchain AS asset-prep
COPY deps/requirements.lock /tmp/requirements.lock
COPY scripts/build.sh /tmp/build.sh
COPY scripts/active.cfg /tmp/active.cfg

FROM base-toolchain AS wheel-builder
COPY --from=asset-prep /tmp/requirements.lock /tmp/requirements.lock
RUN --mount=type=bind,from=asset-prep,source=/tmp,target=/mnt <<EOF
#!/bin/sh
# build wheels comment
set -eu
echo "building" \\
  "wheels"
EOF

FROM python:3.12-slim AS runtime
ARG RUNTIME_ONLY_ARG
COPY --from=wheel-builder /tmp /tmp
COPY app/main.py /app/main.py
CMD ["python3", "/app/main.py"]
""",
        encoding="utf-8",
    )
    return dockerfile, context


# ---------------------------------------------------------------------------
# actions/docker-stage-key tests
# ---------------------------------------------------------------------------


def test_docker_stage_key_positive_controls_ignore_unrelated_changes(tmp_path: Path) -> None:
    dockerfile, context = _create_sample_context(tmp_path)
    baseline = STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",))
    assert HEX64_RE.fullmatch(baseline)

    # Editing an unrelated runtime stage and its copied file keeps the exact same hash.
    (context / "app/main.py").write_text("print('runtime v2 with major edits')\n", encoding="utf-8")
    updated_df = dockerfile.read_text(encoding="utf-8").replace(
        'CMD ["python3", "/app/main.py"]',
        'RUN echo "runtime only change"\nCMD ["python3", "-u", "/app/main.py"]',
    )
    dockerfile.write_text(updated_df, encoding="utf-8")
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) == baseline

    # Editing an unreferenced global ARG keeps the exact same hash.
    updated_df = dockerfile.read_text(encoding="utf-8").replace(
        "ARG RUNTIME_ONLY_ARG=v1",
        "ARG RUNTIME_ONLY_ARG=v999",
    )
    dockerfile.write_text(updated_df, encoding="utf-8")
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) == baseline

    # Changing non-executable read/write mode bits (umask difference) does not bust cache.
    (context / "scripts/build.sh").chmod(0o600)
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) == baseline

    # Editing the target of a symlink that is NOT directly copied does not change the symlink hash.
    (context / "deps/extra.cfg").write_text("mode=changed-target-content\n", encoding="utf-8")
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) == baseline


def test_docker_stage_key_negative_controls_detect_all_closure_and_input_changes(tmp_path: Path) -> None:
    dockerfile, context = _create_sample_context(tmp_path)
    baseline = STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",))
    original_df = dockerfile.read_text(encoding="utf-8")

    # 1. Editing target stage instruction changes hash.
    dockerfile.write_text(original_df.replace('"wheels"', '"wheels-v2"'), encoding="utf-8")
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) != baseline
    dockerfile.write_text(original_df, encoding="utf-8")

    # 2. Editing transitive FROM base stage changes hash.
    dockerfile.write_text(
        original_df.replace('echo "toolchain=${BUILD_TOOL_VERSION}"', 'echo "toolchain-v2=${BUILD_TOOL_VERSION}"'),
        encoding="utf-8",
    )
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) != baseline
    dockerfile.write_text(original_df, encoding="utf-8")

    # 3. Editing transitive COPY --from= / RUN --mount=...,from= stage changes hash.
    dockerfile.write_text(
        original_df.replace("COPY deps/requirements.lock /tmp/requirements.lock", "COPY deps/requirements.lock /tmp/req.lock"),
        encoding="utf-8",
    )
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) != baseline
    dockerfile.write_text(original_df, encoding="utf-8")

    # 4. Editing referenced global ARG changes hash.
    dockerfile.write_text(
        original_df.replace("ARG BUILD_TOOL_VERSION=1.0.0", "ARG BUILD_TOOL_VERSION=2.0.0"),
        encoding="utf-8",
    )
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) != baseline
    dockerfile.write_text(original_df, encoding="utf-8")

    # 5. Editing COPY file content changes hash.
    (context / "deps/requirements.lock").write_text("httpx==0.28.2\n", encoding="utf-8")
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) != baseline
    (context / "deps/requirements.lock").write_text("httpx==0.28.1\n", encoding="utf-8")

    # 6. Changing executable bit (chmod +x) changes hash.
    (context / "scripts/build.sh").chmod(0o755)
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) != baseline
    (context / "scripts/build.sh").chmod(0o644)

    # 7. Changing symlink target changes hash.
    link = context / "scripts/active.cfg"
    link.unlink()
    link.symlink_to("../deps/alt.cfg")
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) != baseline
    link.unlink()
    link.symlink_to("../deps/extra.cfg")

    # 8. Adding and editing extra-files changes hash.
    with_extra = STAGE_KEY.compute_stage_key(
        dockerfile, context, ("wheel-builder",), extra_files=("deps/unreferenced.txt",)
    )
    assert with_extra != baseline
    (context / "deps/unreferenced.txt").write_text("updated-extra\n", encoding="utf-8")
    with_extra_edited = STAGE_KEY.compute_stage_key(
        dockerfile, context, ("wheel-builder",), extra_files=("deps/unreferenced.txt",)
    )
    assert with_extra_edited != with_extra


def test_docker_stage_key_heredoc_bodies_preserve_comments_and_backslashes(tmp_path: Path) -> None:
    dockerfile, context = _create_sample_context(tmp_path)
    original_df = dockerfile.read_text(encoding="utf-8")
    baseline = STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",))

    # Editing a `#` shebang or `#` comment line inside a RUN <<EOF heredoc MUST change the hash.
    shebang_changed = original_df.replace("#!/bin/sh", "#!/usr/bin/env bash")
    dockerfile.write_text(shebang_changed, encoding="utf-8")
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) != baseline

    comment_changed = original_df.replace("# build wheels comment", "# changed comment inside heredoc")
    dockerfile.write_text(comment_changed, encoding="utf-8")
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) != baseline

    # Trailing backslash inside a heredoc must not be stripped/joined like a Dockerfile continuation.
    backslash_changed = original_df.replace('echo "building" \\\n  "wheels"', 'echo "building" "wheels"')
    dockerfile.write_text(backslash_changed, encoding="utf-8")
    assert STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",)) != baseline

    # Quoted and tab-chomped heredocs (COPY <<"EOF" and RUN <<-EOF) also preserve bodies verbatim.
    heredoc_df = context / "Dockerfile.heredoc"
    heredoc_df.write_text(
        """# syntax=docker/dockerfile:1.7
FROM alpine:3.20 AS tool
COPY <<"SCRIPT" /usr/local/bin/tool.sh
#!/bin/sh
# don't strip quotes or comments
echo "ok"
SCRIPT
RUN <<-DONE
\t#!/bin/sh
\t# indented comment
\techo done
\tDONE
""",
        encoding="utf-8",
    )
    h1 = STAGE_KEY.compute_stage_key(heredoc_df, context, ("tool",))
    heredoc_df.write_text(
        heredoc_df.read_text(encoding="utf-8").replace("# indented comment", "# different indented comment"),
        encoding="utf-8",
    )
    h2 = STAGE_KEY.compute_stage_key(heredoc_df, context, ("tool",))
    assert h1 != h2

    # Backslash-quoted heredoc delimiter (`<<\EOF`) and `COPY . /app` context-root copy.
    dot_context = tmp_path / "dot-ctx"
    dot_context.mkdir()
    (dot_context / "file.txt").write_text("v1\n", encoding="utf-8")
    dot_df = dot_context / "Dockerfile"
    dot_df.write_text(
        """FROM alpine:3.20 AS app
COPY . /app
RUN <<\\EOF
#!/bin/sh
# backslash-quoted heredoc comment
echo ok
EOF
""",
        encoding="utf-8",
    )
    dot_h1 = STAGE_KEY.compute_stage_key(dot_df, dot_context, ("app",))
    (dot_context / "file.txt").write_text("v2\n", encoding="utf-8")
    dot_h2 = STAGE_KEY.compute_stage_key(dot_df, dot_context, ("app",))
    assert dot_h1 != dot_h2
    dot_df.write_text(
        dot_df.read_text(encoding="utf-8").replace("# backslash-quoted heredoc comment", "# edited"),
        encoding="utf-8",
    )
    dot_h3 = STAGE_KEY.compute_stage_key(dot_df, dot_context, ("app",))
    assert dot_h3 != dot_h2


def test_docker_stage_key_fail_loud_controls(tmp_path: Path) -> None:
    dockerfile, context = _create_sample_context(tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("secret\n", encoding="utf-8")

    # 1. Empty targets fails loudly (both API and CLI).
    with pytest.raises(ValueError, match="target"):
        STAGE_KEY.compute_stage_key(dockerfile, context, ())
    empty_cli = subprocess.run(
        [sys.executable, str(DOCKER_STAGE_KEY_SCRIPT), "--dockerfile", str(dockerfile), "--context", str(context)],
        capture_output=True,
        text=True,
    )
    assert empty_cli.returncode != 0

    # 2. Missing target stage fails loudly.
    missing_stage_cli = subprocess.run(
        [
            sys.executable,
            str(DOCKER_STAGE_KEY_SCRIPT),
            "--dockerfile",
            str(dockerfile),
            "--context",
            str(context),
            "--target",
            "does-not-exist",
        ],
        capture_output=True,
        text=True,
    )
    assert missing_stage_cli.returncode != 0
    assert "does-not-exist" in missing_stage_cli.stderr

    # 3. Missing COPY file fails loudly.
    missing_file_df = context / "Dockerfile.missing"
    missing_file_df.write_text("FROM alpine:3.20 AS broken\nCOPY no-such-file.txt /tmp/\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="no-such-file.txt"):
        STAGE_KEY.compute_stage_key(missing_file_df, context, ("broken",))

    # 4. Path traversal (`../`) escapes build context and fails loudly.
    traversal_df = context / "Dockerfile.escape"
    traversal_df.write_text("FROM alpine:3.20 AS escape\nCOPY ../outside-secret.txt /tmp/\n", encoding="utf-8")
    with pytest.raises(ValueError, match="escapes build context"):
        STAGE_KEY.compute_stage_key(traversal_df, context, ("escape",))

    # 5. Symlink escaping build context fails loudly.
    bad_link = context / "scripts/escape-link"
    bad_link.symlink_to("../../outside-secret.txt")
    symlink_escape_df = context / "Dockerfile.symescape"
    symlink_escape_df.write_text("FROM alpine:3.20 AS sym\nCOPY scripts/escape-link /tmp/\n", encoding="utf-8")
    with pytest.raises(ValueError, match="escapes build context"):
        STAGE_KEY.compute_stage_key(symlink_escape_df, context, ("sym",))

    # 6. Extra-file escaping build context fails loudly.
    with pytest.raises(ValueError, match="escapes build context"):
        STAGE_KEY.compute_stage_key(dockerfile, context, ("wheel-builder",), extra_files=("../outside-secret.txt",))

    # 7. Unterminated heredoc fails loudly.
    unterminated_df = context / "Dockerfile.unterminated"
    unterminated_df.write_text("FROM alpine:3.20 AS bad\nRUN <<EOF\necho never closed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unterminated"):
        STAGE_KEY.compute_stage_key(unterminated_df, context, ("bad",))


def test_docker_stage_key_action_metadata_and_github_output(tmp_path: Path) -> None:
    action = yaml.safe_load((DOCKER_STAGE_KEY_DIR / "action.yml").read_text(encoding="utf-8"))
    assert action["runs"]["using"] == "composite"
    assert set(action["inputs"]) == {"dockerfile", "context", "targets", "extra-files", "prefix"}
    assert action["inputs"]["targets"]["required"] is True
    assert set(action["outputs"]) == {"hash", "key"}

    dockerfile, context = _create_sample_context(tmp_path)
    gh_output = tmp_path / "github_output.txt"
    env = dict(
        os.environ,
        STAGE_KEY_DOCKERFILE=str(dockerfile),
        STAGE_KEY_CONTEXT=str(context),
        STAGE_KEY_TARGETS="asset-prep,\nwheel-builder",
        STAGE_KEY_EXTRA_FILES="deps/unreferenced.txt",
        STAGE_KEY_PREFIX="docker-parts",
        GITHUB_OUTPUT=str(gh_output),
    )
    result = subprocess.run(
        [sys.executable, str(DOCKER_STAGE_KEY_SCRIPT), "--from-env"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    outputs = dict(line.split("=", 1) for line in gh_output.read_text(encoding="utf-8").splitlines())
    assert HEX64_RE.fullmatch(outputs["hash"])
    assert outputs["key"] == f"docker-parts-{outputs['hash']}"
    assert result.stdout.strip() == outputs["key"]

    # Without prefix, key equals hash directly.
    gh_output_plain = tmp_path / "github_output_plain.txt"
    env_plain = dict(env, STAGE_KEY_PREFIX="", GITHUB_OUTPUT=str(gh_output_plain))
    result_plain = subprocess.run(
        [sys.executable, str(DOCKER_STAGE_KEY_SCRIPT), "--from-env"],
        env=env_plain,
        capture_output=True,
        text=True,
        check=True,
    )
    outputs_plain = dict(line.split("=", 1) for line in gh_output_plain.read_text(encoding="utf-8").splitlines())
    assert outputs_plain["hash"] == outputs["hash"]
    assert outputs_plain["key"] == outputs_plain["hash"]
    assert result_plain.stdout.strip() == outputs_plain["hash"]


# ---------------------------------------------------------------------------
# actions/setup-native-postgres tests
# ---------------------------------------------------------------------------


def test_setup_native_postgres_action_metadata() -> None:
    action = yaml.safe_load((NATIVE_PG_DIR / "action.yml").read_text(encoding="utf-8"))
    assert action["runs"]["using"] == "composite"
    expected_inputs = {
        "version",
        "install-missing",
        "database",
        "user",
        "password",
        "port",
        "data-dir",
        "export-env",
    }
    assert set(action["inputs"]) == expected_inputs
    assert action["inputs"]["data-dir"]["default"] == "/tmp/ci-pgdata"
    assert "RUNNER_TEMP" not in action["inputs"]["data-dir"]["default"]
    assert set(action["outputs"]) == {"host", "port", "database", "user", "url", "version", "data-dir"}


def test_setup_native_postgres_shell_syntax_and_shellcheck() -> None:
    syntax = subprocess.run(["bash", "-n", str(NATIVE_PG_SCRIPT)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr

    shellcheck = shutil.which("shellcheck")
    if shellcheck is not None:
        sc = subprocess.run([shellcheck, str(NATIVE_PG_SCRIPT)], capture_output=True, text=True)
        assert sc.returncode == 0, sc.stdout + sc.stderr

        # Also run the repository's composite-action ShellCheck validator on both action manifests.
        validate = subprocess.run(
            [
                sys.executable,
                str(VALIDATE_ACTIONS_SCRIPT),
                str(NATIVE_PG_DIR / "action.yml"),
                str(DOCKER_STAGE_KEY_DIR / "action.yml"),
            ],
            capture_output=True,
            text=True,
        )
        assert validate.returncode == 0, validate.stdout + validate.stderr


@pytest.mark.parametrize(
    ("env_overrides", "expected_error"),
    [
        ({"NATIVE_PG_PORT": "80"}, "Invalid port"),
        ({"NATIVE_PG_PORT": "0"}, "Invalid port"),
        ({"NATIVE_PG_PORT": "65536"}, "Invalid port"),
        ({"NATIVE_PG_PORT": "05432"}, "Invalid port"),
        ({"NATIVE_PG_PORT": "notaport"}, "Invalid port"),
        ({"NATIVE_PG_PORT": "5432;id"}, "Invalid port"),
        ({"NATIVE_PG_DATABASE": "ci_test; DROP DATABASE postgres;"}, "Invalid database"),
        ({"NATIVE_PG_DATABASE": 'bad"db'}, "Invalid database"),
        ({"NATIVE_PG_DATABASE": "bad'db"}, "Invalid database"),
        ({"NATIVE_PG_DATABASE": "$(id)"}, "Invalid database"),
        ({"NATIVE_PG_DATABASE": "9numeric"}, "Invalid database"),
        ({"NATIVE_PG_USER": "postgres; --"}, "Invalid user"),
        ({"NATIVE_PG_USER": "bad'user"}, "Invalid user"),
        ({"NATIVE_PG_USER": "user$(whoami)"}, "Invalid user"),
        ({"NATIVE_PG_USER": "bad user"}, "Invalid user"),
        ({"NATIVE_PG_VERSION": "16.1"}, "Invalid version"),
        ({"NATIVE_PG_VERSION": "0"}, "Invalid version"),
        ({"NATIVE_PG_VERSION": "-16"}, "Invalid version"),
        ({"NATIVE_PG_VERSION": "latest"}, "Invalid version"),
        ({"NATIVE_PG_VERSION": "16; id"}, "Invalid version"),
        ({"NATIVE_PG_DATA_DIR": "/"}, "Invalid data-dir"),
        ({"NATIVE_PG_DATA_DIR": "/tmp"}, "Invalid data-dir"),
        ({"NATIVE_PG_DATA_DIR": "relative/pgdata"}, "Invalid data-dir"),
        ({"NATIVE_PG_DATA_DIR": "/tmp/../etc/pg"}, "Invalid data-dir"),
        ({"NATIVE_PG_DATA_DIR": "/tmp/."}, "Invalid data-dir"),
        ({"NATIVE_PG_DATA_DIR": "/tmp//ci-pgdata"}, "Invalid data-dir"),
        ({"NATIVE_PG_DATA_DIR": "/tmp/ci'pgdata"}, "Invalid data-dir"),
        ({"NATIVE_PG_INSTALL_MISSING": "yes"}, "Invalid install-missing"),
        ({"NATIVE_PG_EXPORT_ENV": "1"}, "Invalid export-env"),
        ({"NATIVE_PG_PASSWORD": ""}, "Invalid password"),
        ({"NATIVE_PG_PASSWORD": "line1\nINJECT=1"}, "Invalid password"),
        ({"NATIVE_PG_DATABASE": ""}, "Invalid database"),
        ({"NATIVE_PG_PORT": ""}, "Invalid port"),
    ],
)
def test_setup_native_postgres_input_validation_rejects_bad_inputs_before_initdb(
    tmp_path: Path,
    env_overrides: dict[str, str],
    expected_error: str,
) -> None:
    # Plant a spy initdb binary under a fake NATIVE_PG_ROOT to guarantee validation fails first.
    marker = tmp_path / "initdb-was-called"
    fake_bin = tmp_path / "pgroot/16/bin"
    fake_bin.mkdir(parents=True)
    for tool in ("initdb", "pg_ctl", "pg_isready", "psql"):
        exe = fake_bin / tool
        exe.write_text(f"#!/usr/bin/env bash\ntouch {str(marker)!r}\nexit 0\n", encoding="utf-8")
        exe.chmod(0o755)

    env = {
        **os.environ,
        "NATIVE_PG_ROOT": str(tmp_path / "pgroot"),
        "NATIVE_PG_VERSION": "16",
        "NATIVE_PG_INSTALL_MISSING": "false",
        "NATIVE_PG_DATABASE": "ci_test",
        "NATIVE_PG_USER": "postgres",
        "NATIVE_PG_PASSWORD": "secret-custom-password",
        "NATIVE_PG_PORT": "5432",
        "NATIVE_PG_DATA_DIR": "/tmp/ci-pgdata-test",
        "NATIVE_PG_EXPORT_ENV": "true",
        **env_overrides,
    }
    result = subprocess.run(["bash", str(NATIVE_PG_SCRIPT)], env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert expected_error in result.stderr
    assert not marker.exists(), "initdb must never execute when input validation fails"
    assert "secret-custom-password" not in result.stdout
    assert "secret-custom-password" not in result.stderr


def test_setup_native_postgres_missing_version_fails_cleanly_when_install_disabled(tmp_path: Path) -> None:
    env = dict(
        os.environ,
        NATIVE_PG_ROOT=str(tmp_path / "empty-pgroot"),
        NATIVE_PG_VERSION="17",
        NATIVE_PG_INSTALL_MISSING="false",
        NATIVE_PG_DATABASE="ci_test",
        NATIVE_PG_USER="postgres",
        NATIVE_PG_PASSWORD="custom-pw-value",
        NATIVE_PG_PORT="5432",
        NATIVE_PG_DATA_DIR="/tmp/ci-pgdata-test",
        NATIVE_PG_EXPORT_ENV="true",
    )
    result = subprocess.run(["bash", str(NATIVE_PG_SCRIPT)], env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "install-missing is false" in result.stderr
    # Custom password should be masked via GitHub Actions workflow command, never echoed in stderr.
    assert "::add-mask::custom-pw-value" in result.stdout
    assert "custom-pw-value" not in result.stderr


def test_setup_native_postgres_lifecycle_with_stubbed_binaries(tmp_path: Path) -> None:
    """Exercise start.sh end-to-end with stubbed OS/PG binaries to verify version selection, config, and secret safety."""
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    records = tmp_path / "records.log"
    stdin_sql = tmp_path / "bootstrap.sql"
    pg_state = tmp_path / "started"

    # Stub id/sudo/runuser/install so start.sh runs entirely inside tmp_path without root privileges.
    (stub_bin / "id").write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "-un" ]]; then echo "postgres"; exit 0; fi\n'
        'if [[ "${1:-}" == "-u" && "${2:-}" == "postgres" ]]; then echo "1000"; exit 0; fi\n'
        'if [[ "${1:-}" == "-u" ]]; then echo "0"; exit 0; fi\n'
        "exec /usr/bin/id \"$@\"\n",
        encoding="utf-8",
    )
    (stub_bin / "sudo").write_text(
        "#!/usr/bin/env bash\n"
        'while [[ $# -gt 0 ]]; do\n'
        '  case "$1" in\n'
        '    -n) shift ;;\n'
        '    -u) shift 2 ;;\n'
        '    --) shift; break ;;\n'
        '    *) break ;;\n'
        '  esac\n'
        'done\n'
        'exec "$@"\n',
        encoding="utf-8",
    )
    (stub_bin / "install").write_text(
        "#!/usr/bin/env bash\n"
        "dirs=()\n"
        'while [[ $# -gt 0 ]]; do\n'
        '  case "$1" in\n'
        '    -d) shift ;;\n'
        '    -o|-g|-m) shift 2 ;;\n'
        '    *) dirs+=("$1"); shift ;;\n'
        '  esac\n'
        'done\n'
        'mkdir -p "${dirs[@]}"\n',
        encoding="utf-8",
    )
    for name in ("id", "sudo", "install"):
        (stub_bin / name).chmod(0o755)

    # Create two installed versions (15 and 17) to verify empty version picks highest (17).
    for ver in ("15", "17"):
        vbin = tmp_path / f"pgroot/{ver}/bin"
        vbin.mkdir(parents=True)
        (vbin / "initdb").write_text(
            "#!/usr/bin/env bash\n"
            f'printf "initdb:%s:%s\\n" "{ver}" "$*" >> {str(records)!r}\n'
            'while [[ $# -gt 0 ]]; do\n'
            '  if [[ "$1" == "-D" ]]; then touch "$2/postgresql.conf"; fi\n'
            '  shift\n'
            'done\n',
            encoding="utf-8",
        )
        (vbin / "pg_ctl").write_text(
            "#!/usr/bin/env bash\n"
            f'printf "pg_ctl:%s:%s\\n" "{ver}" "$*" >> {str(records)!r}\n'
            f'touch {str(pg_state)!r}\n',
            encoding="utf-8",
        )
        (vbin / "pg_isready").write_text(
            "#!/usr/bin/env bash\n"
            f'[[ -f {str(pg_state)!r} ]] && exit 0 || exit 1\n',
            encoding="utf-8",
        )
        (vbin / "psql").write_text(
            "#!/usr/bin/env bash\n"
            f'printf "psql:%s:%s\\n" "{ver}" "$*" >> {str(records)!r}\n'
            'if [[ "$*" != *"-c SELECT 1;"* ]]; then\n'
            f'  cat > {str(stdin_sql)!r}\n'
            "fi\n",
            encoding="utf-8",
        )
        for tool in ("initdb", "pg_ctl", "pg_isready", "psql"):
            (vbin / tool).chmod(0o755)

    data_dir = tmp_path / "pgdata"
    gh_output = tmp_path / "gh_output.txt"
    gh_env = tmp_path / "gh_env.txt"
    custom_pw = "p@ss'word/1"
    env = {
        **os.environ,
        "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
        "NATIVE_PG_ROOT": str(tmp_path / "pgroot"),
        "NATIVE_PG_VERSION": "",
        "NATIVE_PG_INSTALL_MISSING": "false",
        "NATIVE_PG_DATABASE": "app_ci",
        "NATIVE_PG_USER": "app_user",
        "NATIVE_PG_PASSWORD": custom_pw,
        "NATIVE_PG_PORT": "55432",
        "NATIVE_PG_DATA_DIR": str(data_dir),
        "NATIVE_PG_EXPORT_ENV": "true",
        "GITHUB_OUTPUT": str(gh_output),
        "GITHUB_ENV": str(gh_env),
    }
    result = subprocess.run(["bash", str(NATIVE_PG_SCRIPT)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr

    # Verify highest version (17) was chosen and ephemeral CI flags were written to postgresql.conf.
    recorded = records.read_text(encoding="utf-8")
    assert "initdb:17:" in recorded
    assert "initdb:15:" not in recorded
    assert custom_pw not in recorded, "Password must never appear in process argv"

    conf = (data_dir / "postgresql.conf").read_text(encoding="utf-8")
    assert "fsync = off" in conf
    assert "synchronous_commit = off" in conf
    assert "full_page_writes = off" in conf
    assert "port = 55432" in conf

    # Verify single quote inside password was safely escaped in stdin DDL.
    ddl = stdin_sql.read_text(encoding="utf-8")
    assert "SET standard_conforming_strings = on;" in ddl
    assert "CREATE ROLE \"app_user\" WITH LOGIN SUPERUSER PASSWORD 'p@ss''word/1';" in ddl
    assert 'CREATE DATABASE "app_ci" OWNER "app_user";' in ddl

    # Verify outputs, URL-encoding, GITHUB_ENV export, and log masking.
    expected_url = "postgresql://app_user:p%40ss%27word%2F1@127.0.0.1:55432/app_ci"
    outputs = dict(line.split("=", 1) for line in gh_output.read_text(encoding="utf-8").splitlines())
    assert outputs == {
        "host": "127.0.0.1",
        "port": "55432",
        "database": "app_ci",
        "user": "app_user",
        "url": expected_url,
        "version": "17",
        "data-dir": str(data_dir),
    }
    assert gh_env.read_text(encoding="utf-8").strip() == f"DATABASE_URL={expected_url}"
    assert f"::add-mask::{custom_pw}" in result.stdout
    assert f"::add-mask::{expected_url}" in result.stdout
    # Non-mask log lines must never contain password or URL.
    non_mask_lines = [line for line in result.stdout.splitlines() if not line.startswith("::add-mask::")]
    assert all(custom_pw not in line and expected_url not in line for line in non_mask_lines)
    assert result.stderr == ""

    # Verify export-env=false does not write GITHUB_ENV and default password 'postgres' does not emit ::add-mask::.
    pg_state.unlink()
    gh_env_off = tmp_path / "gh_env_off.txt"
    gh_out_off = tmp_path / "gh_out_off.txt"
    env_off = {
        **env,
        "NATIVE_PG_PASSWORD": "postgres",
        "NATIVE_PG_EXPORT_ENV": "false",
        "GITHUB_OUTPUT": str(gh_out_off),
        "GITHUB_ENV": str(gh_env_off),
    }
    result_off = subprocess.run(["bash", str(NATIVE_PG_SCRIPT)], env=env_off, capture_output=True, text=True)
    assert result_off.returncode == 0, result_off.stdout + result_off.stderr
    assert not gh_env_off.exists()
    assert "::add-mask::" not in result_off.stdout

