#!/usr/bin/env bash
# Install a pinned, SHA-256-verified cargo-selective binary into $RUNNER_TEMP and append to $GITHUB_PATH.
# Preserves any preinstalled cargo-selective on PATH.
# Hard-fails on custom version without sha256 or on checksum mismatch.
# Warns and emits available=false on unsupported platforms so callers can fall back to package precision.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/ci/fetch-release.sh disable=SC1091
source "$SCRIPT_DIR/fetch-release.sh"

# Single home of the default pinned cargo-selective release version and per-target SHA-256 checksums.
DEFAULT_VERSION="0.2.0"
DEFAULT_REPO="aviadr1/cargo-selective"

pinned_sha256_for_target() {
  local ver="$1" target="$2"
  if [ "$ver" != "$DEFAULT_VERSION" ]; then
    return 1
  fi
  case "$target" in
    x86_64-unknown-linux-gnu)
      echo "18cd889de36cf12fcf9cd5f65cc5b9d08d73c1b3af70eab792f0bea4e84dbb68"
      ;;
    aarch64-unknown-linux-gnu)
      echo "e72fe19025f503c5e4159bccd06a0880c52e33b1ad3e2e26c9b1fd27dc434bc6"
      ;;
    aarch64-apple-darwin)
      echo "70d534b0de67f08a2f194fbf625d9c665f9900911b3d1e3479075f9eb9ee607b"
      ;;
    x86_64-apple-darwin)
      echo "56f06098e91b4f5fcea2f32787439855f8be97982c00db7bbf95b211a25231ff"
      ;;
    *)
      return 1
      ;;
  esac
}

detect_target_triple() {
  local os arch
  os="${CARGO_SELECTIVE_OS:-$(uname -s)}"
  arch="${CARGO_SELECTIVE_ARCH:-$(uname -m)}"
  case "${os}:${arch}" in
    Linux:x86_64|Linux:amd64) echo "x86_64-unknown-linux-gnu" ;;
    Linux:aarch64|Linux:arm64) echo "aarch64-unknown-linux-gnu" ;;
    Darwin:arm64|Darwin:aarch64) echo "aarch64-apple-darwin" ;;
    Darwin:x86_64|Darwin:amd64) echo "x86_64-apple-darwin" ;;
    MINGW*:x86_64|MSYS*:x86_64|CYGWIN*:x86_64|Windows_NT:x86_64|Windows_NT:AMD64) echo "x86_64-pc-windows-msvc" ;;
    *) echo "unsupported:${os}:${arch}" ;;
  esac
}

write_output() {
  local available="$1" ver="$2"
  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    {
      echo "available=$available"
      echo "version=$ver"
    } >> "$GITHUB_OUTPUT"
  fi
}

verify_sha256() {
  local expected="$1" file="$2" actual
  if command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "$file" | awk '{print $1}')"
  elif command -v shasum >/dev/null 2>&1; then
    actual="$(shasum -a 256 "$file" | awk '{print $1}')"
  else
    actual="$(python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$file")"
  fi
  actual="$(printf '%s' "$actual" | tr '[:upper:]' '[:lower:]')"
  expected="$(printf '%s' "$expected" | tr '[:upper:]' '[:lower:]')"
  if [ "$actual" != "$expected" ]; then
    echo "SHA-256 checksum mismatch for $file: expected $expected, got $actual" >&2
    rm -f "$file"
    return 1
  fi
}

raw_version="${CARGO_SELECTIVE_VERSION:-}"
explicit_version=0
if [ -n "$raw_version" ]; then
  explicit_version=1
fi
version="${raw_version#v}"
if [ -z "$version" ]; then
  version="$DEFAULT_VERSION"
fi
if ! [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9._-]+)?$ ]]; then
  echo "Invalid cargo-selective version: '$raw_version'" >&2
  exit 1
fi

custom_sha256="${CARGO_SELECTIVE_SHA256:-}"
if [ "$version" != "$DEFAULT_VERSION" ] && [ -z "$custom_sha256" ]; then
  echo "Custom cargo-selective version '$version' requires an explicit sha256 checksum" >&2
  exit 1
fi
if [ -n "$custom_sha256" ] && ! [[ "$custom_sha256" =~ ^[0-9a-fA-F]{64}$ ]]; then
  echo "Invalid cargo-selective sha256 checksum: expected 64 hex characters" >&2
  exit 1
fi

# Preserve a preinstalled cargo-selective on PATH when no explicit version was requested,
# or when the preinstalled binary already matches the explicitly requested version.
if existing="$(type -P cargo-selective 2>/dev/null)" && [ -x "$existing" ]; then
  detected_version="$("$existing" --version 2>/dev/null | head -n 1 | awk '{for (i=1; i<=NF; i++) { tok=$i; sub(/^v/, "", tok); if (tok ~ /^[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9._-]+)?$/) { print tok; exit } }}' || true)"
  if [ "$explicit_version" -eq 0 ]; then
    write_output "true" "${detected_version:-preinstalled}"
    exit 0
  fi
  if [ -n "$detected_version" ] && [ "$detected_version" = "$version" ]; then
    write_output "true" "$detected_version"
    exit 0
  fi
  echo "Preinstalled cargo-selective (${detected_version:-unknown}) does not match requested v$version; installing v$version" >&2
fi

target="$(detect_target_triple)"
expected_sha256="$custom_sha256"
if [ -z "$expected_sha256" ] && [[ "$target" != unsupported:* ]]; then
  expected_sha256="$(pinned_sha256_for_target "$version" "$target" || true)"
fi

if [[ "$target" == unsupported:* ]] || [ -z "$expected_sha256" ]; then
  echo "::warning::cargo-selective v$version has no published binary for platform $target; falling back to package precision"
  write_output "false" ""
  exit 0
fi

repo="${CARGO_SELECTIVE_REPO:-$DEFAULT_REPO}"
base_temp="${RUNNER_TEMP:-$(mktemp -d)}"
download_dir="$base_temp/cargo-selective-downloads"
tool_dir="$base_temp/cargo-selective-bin"
mkdir -p "$download_dir" "$tool_dir"

archive_name="cargo-selective-${version}-${target}.tar.gz"
archive_path="$download_dir/$archive_name"
url="https://github.com/${repo}/releases/download/v${version}/${archive_name}"

fetch_release_asset "$url" "$archive_path"
verify_sha256 "$expected_sha256" "$archive_path"

extract_dir="$(mktemp -d "$base_temp/cargo-selective-extract.XXXXXX")"
trap 'rm -rf "$extract_dir"' EXIT
tar -xzf "$archive_path" -C "$extract_dir"

binary_path="$(find "$extract_dir" -type f -name 'cargo-selective' | head -n 1 || true)"
if [ -z "$binary_path" ]; then
  echo "cargo-selective binary not found inside $archive_name" >&2
  exit 1
fi

install -m 0755 "$binary_path" "$tool_dir/cargo-selective"
if [ -n "${GITHUB_PATH:-}" ]; then
  echo "$tool_dir" >> "$GITHUB_PATH"
fi
write_output "true" "$version"
