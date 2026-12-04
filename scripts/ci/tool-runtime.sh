#!/usr/bin/env bash
# Share locked dependencies across CI-esta actions, never the consumer venv.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
export UV_PROJECT_ENVIRONMENT="${RUNNER_TEMP:?}/ci-esta-reporting-runtime"
export PYTHONPATH="$root/src"
stamp_file="$UV_PROJECT_ENVIRONMENT/.ci-esta-runtime-stamp"
fingerprint_runtime() {
  if command -v sha256sum >/dev/null 2>&1; then
    { printf '%s\n' "$root"; cat "$root/pyproject.toml" "$root/uv.lock"; } | sha256sum | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    { printf '%s\n' "$root"; cat "$root/pyproject.toml" "$root/uv.lock"; } | shasum -a 256 | awk '{print $1}'
  else
    printf ''
  fi
}
fingerprint="$(fingerprint_runtime)"
python_bin=""
if [[ -n "$fingerprint" && -f "$stamp_file" ]]; then
  IFS=$'\t' read -r stamped_hash stamped_python < "$stamp_file" || true
  stamped_python="${stamped_python%$'\r'}"
  if [[ "$stamped_hash" == "$fingerprint" && -n "$stamped_python" && -x "$stamped_python" ]]; then
    python_bin="$stamped_python"
  fi
fi
if [[ -z "$python_bin" ]]; then
  uv sync --project "$root" --locked --no-dev --no-install-project --extra selection --python 3.14
  # Let uv resolve the platform's interpreter layout from the environment it owns.
  python_bin="$(uv run --project "$root" --no-sync --no-env-file python -c 'import sys; print(sys.executable)')"
  python_bin="${python_bin%$'\r'}"
  if [[ -n "$fingerprint" && -n "$python_bin" ]]; then
    tmp_stamp="$stamp_file.$$"
    printf '%s\t%s\n' "$fingerprint" "$python_bin" > "$tmp_stamp"
    mv -f "$tmp_stamp" "$stamp_file"
  fi
fi
if [[ "${1:-}" == --prepare ]]; then
  printf '%s\n' "$python_bin"
else
  exec "$python_bin" -m "$@"
fi
