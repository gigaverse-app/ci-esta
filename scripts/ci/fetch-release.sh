#!/usr/bin/env bash
# Download a GitHub release asset with retries and REST API fallback.
# Source this file and call `fetch_release_asset <url> <output_path>`, or run it directly.
# Uses GH_TOKEN (or GITHUB_TOKEN) when present for the GitHub REST API fallback.

# github.com's release-download redirect can serve cached 504s for some assets while the asset
# storage and the REST API stay healthy, so a failed download falls back to the API's asset
# endpoint, which redirects to the same file. Callers verify the pinned SHA-256 either way.
fetch_release_asset() {
  local url="$1" out="$2"
  [ -s "$out" ] && return 0
  curl --fail --silent --show-error --location --retry 2 --retry-delay 3 --retry-all-errors \
    --output "$out" "$url" && return 0

  local path="${url#https://github.com/}"
  if [ "$path" = "$url" ] || [[ "$path" != */releases/download/* ]]; then
    echo "Release download failed for $url (not a GitHub release asset URL)" >&2
    return 1
  fi

  local repo="${path%%/releases/download/*}" rest="${path#*/releases/download/}"
  local tag="${rest%%/*}" file="${rest#*/}"
  echo "::warning::Release download failed for $file; retrying through the GitHub REST API"

  local token="${GH_TOKEN:-${GITHUB_TOKEN:-}}"
  local auth=()
  [ -n "$token" ] && auth=(--header "Authorization: Bearer $token")

  local asset_id
  asset_id="$(curl --fail --silent --show-error --retry 3 --retry-delay 3 --retry-all-errors "${auth[@]}" \
    --header "Accept: application/vnd.github+json" "https://api.github.com/repos/$repo/releases/tags/$tag" \
    | python3 -c 'import json, sys; print(next(a["id"] for a in json.load(sys.stdin)["assets"] if a["name"] == sys.argv[1]))' "$file")"
  curl --fail --silent --show-error --location --retry 3 --retry-delay 3 --retry-all-errors "${auth[@]}" \
    --header "Accept: application/octet-stream" \
    --output "$out" "https://api.github.com/repos/$repo/releases/assets/$asset_id"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  if [ "$#" -ne 2 ]; then
    echo "Usage: $0 <github-release-url> <output-path>" >&2
    exit 2
  fi
  fetch_release_asset "$1" "$2"
fi
