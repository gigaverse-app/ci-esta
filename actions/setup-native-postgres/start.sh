#!/usr/bin/env bash
set -euo pipefail

pg_version="${NATIVE_PG_VERSION-}"
pg_install_missing="${NATIVE_PG_INSTALL_MISSING-true}"
pg_database="${NATIVE_PG_DATABASE-ci_test}"
pg_user="${NATIVE_PG_USER-postgres}"
pg_password="${NATIVE_PG_PASSWORD-postgres}"
pg_port="${NATIVE_PG_PORT-5432}"
pg_data_dir="${NATIVE_PG_DATA_DIR-/tmp/ci-pgdata}"
pg_export_env="${NATIVE_PG_EXPORT_ENV-true}"
pg_root="${NATIVE_PG_ROOT:-/usr/lib/postgresql}"
pg_host="127.0.0.1"
pg_ready_timeout=30

fail() {
  echo "setup-native-postgres: $*" >&2
  exit 1
}

validate_boolean() {
  local name="$1" value="$2"
  case "$value" in
    true|false) ;;
    *) fail "Invalid $name: expected 'true' or 'false'" ;;
  esac
}

validate_identifier() {
  local name="$1" value="$2"
  if [[ ! "$value" =~ ^[a-zA-Z_][a-zA-Z0-9_-]{0,62}$ ]]; then
    fail "Invalid $name: must match ^[a-zA-Z_][a-zA-Z0-9_-]{0,62}\$"
  fi
}

url_encode() {
  local raw="$1"
  local i char hex out=""
  local LC_ALL=C
  for ((i = 0; i < ${#raw}; i++)); do
    char="${raw:i:1}"
    case "$char" in
      [a-zA-Z0-9._~-]) out+="$char" ;;
      *)
        printf -v hex '%%%02X' "'$char"
        out+="$hex"
        ;;
    esac
  done
  printf '%s' "$out"
}

validate_inputs() {
  validate_boolean "install-missing" "$pg_install_missing"
  validate_boolean "export-env" "$pg_export_env"

  if [[ -n "$pg_version" && ! "$pg_version" =~ ^[1-9][0-9]*$ ]]; then
    fail "Invalid version: must be a positive integer major version (e.g. 15, 16, 17)"
  fi

  validate_identifier "database" "$pg_database"
  validate_identifier "user" "$pg_user"

  if [[ -z "$pg_password" || "$pg_password" == *$'\n'* || "$pg_password" == *$'\r'* ]]; then
    fail "Invalid password: must be non-empty and single-line"
  fi

  if [[ ! "$pg_port" =~ ^[1-9][0-9]*$ ]]; then
    fail "Invalid port: must be an integer between 1024 and 65535"
  fi
  if (( 10#$pg_port < 1024 || 10#$pg_port > 65535 )); then
    fail "Invalid port: must be between 1024 and 65535"
  fi

  while [[ "$pg_data_dir" != "/" && "$pg_data_dir" == */ ]]; do
    pg_data_dir="${pg_data_dir%/}"
  done
  if [[ -z "$pg_data_dir" || "$pg_data_dir" != /* || "$pg_data_dir" == *$'\n'* || "$pg_data_dir" == *$'\r'* ]]; then
    fail "Invalid data-dir: must be a single-line absolute path"
  fi
  if [[ "$pg_data_dir" == *"'"* || "$pg_data_dir" == *"\\"* ]]; then
    fail "Invalid data-dir: must not contain single quotes or backslashes"
  fi
  if [[ "$pg_data_dir" == *"//"* ]]; then
    fail "Invalid data-dir: must not contain repeated slashes"
  fi
  if [[ "$pg_data_dir" =~ (^|/)\.\.?(/|$) ]]; then
    fail "Invalid data-dir: must not contain '.' or '..' segments"
  fi
  if [[ ! "$pg_data_dir" =~ ^/(tmp|var/tmp|dev/shm|run)/[^/]+ ]]; then
    fail "Invalid data-dir: must live under an ephemeral root (/tmp, /var/tmp, /dev/shm, or /run), e.g. /tmp/ci-pgdata"
  fi
  if (( ${#pg_data_dir} + 25 > 107 )); then
    fail "Invalid data-dir: socket path '${pg_data_dir}.sock/.s.PGSQL.${pg_port}' may exceed Unix 107-byte limit"
  fi
}

run_root() {
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    "$@"
  else
    sudo -n "$@"
  fi
}

run_as_postgres() {
  if [[ "$(id -un)" == "postgres" ]]; then
    "$@"
  elif [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    runuser -u postgres -- "$@"
  else
    sudo -n -u postgres -- "$@"
  fi
}

find_highest_installed_version() {
  local highest="" entry ver
  if [[ ! -d "$pg_root" ]]; then
    return 0
  fi
  for entry in "$pg_root"/*; do
    [[ -d "$entry" ]] || continue
    ver="$(basename "$entry")"
    if [[ "$ver" =~ ^[1-9][0-9]*$ && -x "$entry/bin/initdb" && -x "$entry/bin/pg_ctl" ]]; then
      if [[ -z "$highest" ]] || (( 10#$ver > 10#$highest )); then
        highest="$ver"
      fi
    fi
  done
  printf '%s' "$highest"
}

install_postgres_package() {
  local requested="$1"
  command -v apt-get >/dev/null 2>&1 || fail "apt-get is required to install PostgreSQL automatically"

  run_root env DEBIAN_FRONTEND=noninteractive apt-get update -qq

  if [[ -z "$requested" ]]; then
    run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      postgresql postgresql-client >/dev/null
    return 0
  fi

  local pkg="postgresql-${requested}"
  if ! apt-cache show "$pkg" >/dev/null 2>&1; then
    run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      ca-certificates curl postgresql-common >/dev/null
    local pgdg_script="/usr/share/postgresql-common/pgdg/apt.postgresql.org.sh"
    [[ -x "$pgdg_script" ]] || fail "Package $pkg is unavailable and $pgdg_script was not found"
    run_root "$pgdg_script" -y >/dev/null
    run_root env DEBIAN_FRONTEND=noninteractive apt-get update -qq
  fi

  run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
    "$pkg" >/dev/null
}

resolve_postgres_version() {
  local resolved=""
  if [[ -n "$pg_version" ]]; then
    if [[ -x "$pg_root/$pg_version/bin/initdb" && -x "$pg_root/$pg_version/bin/pg_ctl" ]]; then
      resolved="$pg_version"
    else
      if [[ "$pg_install_missing" != "true" ]]; then
        fail "PostgreSQL $pg_version is not installed under $pg_root/$pg_version/bin and install-missing is false"
      fi
      install_postgres_package "$pg_version"
      if [[ -x "$pg_root/$pg_version/bin/initdb" && -x "$pg_root/$pg_version/bin/pg_ctl" ]]; then
        resolved="$pg_version"
      else
        fail "PostgreSQL $pg_version installation succeeded but binaries were not found under $pg_root/$pg_version/bin"
      fi
    fi
  else
    resolved="$(find_highest_installed_version)"
    if [[ -z "$resolved" ]]; then
      if [[ "$pg_install_missing" != "true" ]]; then
        fail "No PostgreSQL installation found under $pg_root and install-missing is false"
      fi
      install_postgres_package ""
      resolved="$(find_highest_installed_version)"
      [[ -n "$resolved" ]] || fail "PostgreSQL installation succeeded but no binaries were found under $pg_root"
    fi
  fi
  printf '%s' "$resolved"
}

stop_conflicting_clusters() {
  local pg_bin="$1"

  # Stop any prior ephemeral cluster at the same data-dir first.
  if [[ -f "$pg_data_dir/postmaster.pid" ]]; then
    run_as_postgres "$pg_bin/pg_ctl" -D "$pg_data_dir" -m immediate stop >/dev/null 2>&1 || true
  fi

  if ! "$pg_bin/pg_isready" -h "$pg_host" -p "$pg_port" >/dev/null 2>&1; then
    return 0
  fi

  # Stop any Debian/Ubuntu managed cluster listening on the target port.
  if command -v pg_lsclusters >/dev/null 2>&1 && command -v pg_ctlcluster >/dev/null 2>&1; then
    local c_ver c_name c_port c_status _rest
    while read -r c_ver c_name c_port c_status _rest; do
      if [[ "$c_port" == "$pg_port" && "$c_status" == online* ]]; then
        run_root pg_ctlcluster --force "$c_ver" "$c_name" stop >/dev/null 2>&1 || true
      fi
    done < <(pg_lsclusters -h 2>/dev/null || true)
  fi

  # Fall back to stopping the system postgresql service if the port is still occupied.
  if "$pg_bin/pg_isready" -h "$pg_host" -p "$pg_port" >/dev/null 2>&1; then
    if command -v systemctl >/dev/null 2>&1; then
      run_root systemctl stop postgresql >/dev/null 2>&1 || true
    elif command -v service >/dev/null 2>&1; then
      run_root service postgresql stop >/dev/null 2>&1 || true
    fi
  fi

  if "$pg_bin/pg_isready" -h "$pg_host" -p "$pg_port" >/dev/null 2>&1; then
    fail "Port $pg_port on $pg_host is already in use by another PostgreSQL server"
  fi
}

main() {
  validate_inputs

  if [[ "$(uname -s)" != "Linux" ]]; then
    fail "setup-native-postgres requires a Linux runner"
  fi

  local encoded_password pg_url
  encoded_password="$(url_encode "$pg_password")"
  pg_url="postgresql://${pg_user}:${encoded_password}@${pg_host}:${pg_port}/${pg_database}"

  if [[ "$pg_password" != "postgres" ]]; then
    printf '::add-mask::%s\n' "$pg_password"
    if [[ "$encoded_password" != "$pg_password" ]]; then
      printf '::add-mask::%s\n' "$encoded_password"
    fi
    printf '::add-mask::%s\n' "$pg_url"
  fi

  local resolved_version pg_bin
  resolved_version="$(resolve_postgres_version)"
  pg_bin="$pg_root/$resolved_version/bin"

  [[ -x "$pg_bin/pg_isready" && -x "$pg_bin/psql" ]] || fail "Missing pg_isready or psql under $pg_bin"
  id -u postgres >/dev/null 2>&1 || fail "OS user 'postgres' does not exist"

  stop_conflicting_clusters "$pg_bin"

  local pg_parent pg_socket_dir pg_log resolved_data_dir
  pg_parent="$(dirname "$pg_data_dir")"
  pg_socket_dir="${pg_data_dir}.sock"
  pg_log="$pg_data_dir/postgresql.log"

  if [[ -L "$pg_data_dir" || -L "$pg_socket_dir" ]]; then
    fail "Refusing to overwrite symlinked data-dir or socket-dir: $pg_data_dir"
  fi
  resolved_data_dir="$(realpath -m "$pg_data_dir")"
  if [[ ! "$resolved_data_dir" =~ ^/(tmp|var/tmp|dev/shm|run)/[^/]+ ]]; then
    fail "Resolved data-dir '$resolved_data_dir' escapes ephemeral root"
  fi

  if [[ -d "$pg_parent" ]] && ! run_as_postgres test -x "$pg_parent"; then
    fail "Parent directory $pg_parent is not traversable by OS user 'postgres' (avoid RUNNER_TEMP under /home/runner; use /tmp/ci-pgdata)"
  fi

  run_root rm -rf -- "$pg_data_dir" "$pg_socket_dir"
  run_root install -d -o postgres -g postgres -m 0700 "$pg_data_dir"
  run_root install -d -o postgres -g postgres -m 0755 "$pg_socket_dir"

  if ! run_as_postgres test -x "$pg_data_dir"; then
    fail "Directory $pg_data_dir is not traversable by OS user 'postgres' (avoid RUNNER_TEMP under /home/runner; use /tmp/ci-pgdata)"
  fi

  local initdb_err
  if ! initdb_err="$(run_as_postgres "$pg_bin/initdb" \
    -D "$pg_data_dir" \
    -U postgres \
    --encoding=UTF8 \
    --locale=C \
    --auth-local=peer \
    --auth-host=scram-sha-256 \
    2>&1 >/dev/null)"; then
    printf '%s\n' "$initdb_err" | tail -n 20 >&2
    fail "initdb failed for $pg_data_dir"
  fi

  run_as_postgres tee -a "$pg_data_dir/postgresql.conf" >/dev/null <<EOF
listen_addresses = '${pg_host}'
port = ${pg_port}
unix_socket_directories = '${pg_socket_dir}'
fsync = off
synchronous_commit = off
full_page_writes = off
EOF

  if ! run_as_postgres "$pg_bin/pg_ctl" -D "$pg_data_dir" -l "$pg_log" -w -t "$pg_ready_timeout" start >/dev/null 2>&1; then
    echo "setup-native-postgres: pg_ctl failed to start cluster; tail of log:" >&2
    run_as_postgres tail -n 50 "$pg_log" >&2 || true
    exit 1
  fi

  local deadline=$((SECONDS + pg_ready_timeout))
  until "$pg_bin/pg_isready" -h "$pg_host" -p "$pg_port" >/dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
      echo "setup-native-postgres: PostgreSQL on ${pg_host}:${pg_port} did not become ready within ${pg_ready_timeout}s" >&2
      run_as_postgres tail -n 50 "$pg_log" >&2 || true
      run_as_postgres "$pg_bin/pg_ctl" -D "$pg_data_dir" -m immediate stop >/dev/null 2>&1 || true
      exit 1
    fi
    sleep 0.2
  done

  local escaped_password
  escaped_password="${pg_password//\'/\'\'}"

  # Feed role/database DDL over stdin so credentials never appear in process argv or logs.
  if ! {
    printf 'SET standard_conforming_strings = on;\n'
    if [[ "$pg_user" == "postgres" ]]; then
      printf "ALTER ROLE \"postgres\" WITH PASSWORD '%s';\n" "$escaped_password"
    else
      printf "CREATE ROLE \"%s\" WITH LOGIN SUPERUSER PASSWORD '%s';\n" "$pg_user" "$escaped_password"
    fi
    if [[ "$pg_database" != "postgres" ]]; then
      printf 'CREATE DATABASE "%s" OWNER "%s";\n' "$pg_database" "$pg_user"
    fi
  } | run_as_postgres "$pg_bin/psql" \
    -h "$pg_socket_dir" \
    -p "$pg_port" \
    -U postgres \
    -d postgres \
    -v ON_ERROR_STOP=1 \
    --quiet \
    >/dev/null 2>&1; then
    run_as_postgres "$pg_bin/pg_ctl" -D "$pg_data_dir" -m immediate stop >/dev/null 2>&1 || true
    fail "Failed to initialize PostgreSQL role or database"
  fi

  if ! PGPASSWORD="$pg_password" "$pg_bin/psql" \
    -h "$pg_host" \
    -p "$pg_port" \
    -U "$pg_user" \
    -d "$pg_database" \
    -v ON_ERROR_STOP=1 \
    --quiet \
    -c "SELECT 1;" \
    >/dev/null 2>&1; then
    run_as_postgres "$pg_bin/pg_ctl" -D "$pg_data_dir" -m immediate stop >/dev/null 2>&1 || true
    fail "TCP verification failed for PostgreSQL on ${pg_host}:${pg_port} (database=${pg_database}, user=${pg_user})"
  fi

  if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    {
      printf 'host=%s\n' "$pg_host"
      printf 'port=%s\n' "$pg_port"
      printf 'database=%s\n' "$pg_database"
      printf 'user=%s\n' "$pg_user"
      printf 'url=%s\n' "$pg_url"
      printf 'version=%s\n' "$resolved_version"
      printf 'data-dir=%s\n' "$pg_data_dir"
    } >> "$GITHUB_OUTPUT"
  fi

  if [[ "$pg_export_env" == "true" && -n "${GITHUB_ENV:-}" ]]; then
    printf 'DATABASE_URL=%s\n' "$pg_url" >> "$GITHUB_ENV"
  fi

  echo "Started native PostgreSQL ${resolved_version} on ${pg_host}:${pg_port} (database=${pg_database}, user=${pg_user}, data-dir=${pg_data_dir})"
}

main "$@"
