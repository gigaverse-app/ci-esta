#!/usr/bin/env bash
set -euo pipefail
parts_check="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)/shard_parts.py"

# Receipts must be written by ci_esta.testing.pytest_completion, not by
# a shell exit-code echo: pytest --maxfail also exits 1 without finishing.
# JUNIT_NAME_TEMPLATE and EVIDENCE_DIRECTORY adapt consumer artifact layouts.
[[ "$PLAN_SHARD_COUNT" =~ ^[1-9][0-9]*$ ]]
first="${PLAN_FIRST_SHARD:-1}"
last="${PLAN_LAST_SHARD:-$PLAN_SHARD_COUNT}"
[[ "$first" =~ ^[1-9][0-9]*$ && "$last" =~ ^[1-9][0-9]*$ ]]
(( first <= last && last <= PLAN_SHARD_COUNT ))
cd "${EVIDENCE_DIRECTORY:-.}"
parts=false
template="${JUNIT_NAME_TEMPLATE:-}"
if [ -z "$template" ]; then template='junit-group-{shard}.xml'; fi
for ((shard = first; shard <= last; shard++)); do
  report="${template//\{shard\}/$shard}"
  [ -s "$report" ]
  [ -s "pytest-status-group-${shard}" ]
  status="$(< "pytest-status-group-${shard}")"
  # Lines after the status name the parts of divided files this shard ran.
  if [[ "$status" == *$'\n'* ]]; then
    parts=true
    status="${status%%$'\n'*}"
  fi
  case "$status" in
    0|1) ;;
    5) [ "$PLAN_MODE" = scoped ] ;;
    *) exit 1 ;;
  esac
done
if [ "$parts" = true ]; then
  python="$(type -P python3 || type -P python)"
  "$python" "$parts_check" "$first" "$last" "$PLAN_SHARD_COUNT"
fi
