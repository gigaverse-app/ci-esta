# Start native PostgreSQL

Start a fast, ephemeral runner-local PostgreSQL cluster on Linux (`ubuntu-latest`)
in ~3–5 seconds instead of waiting ~25–30 seconds for GitHub's `services: postgres`
Docker container pull and health startup.

## Usage

```yaml
- name: Start native PostgreSQL
  id: pg
  uses: gigaverse-app/ci-esta/actions/setup-native-postgres@v1
  with:
    version: '16'
    database: ci_test
    user: postgres
    password: postgres
    port: '5432'

- name: Run database tests
  run: uv run pytest
  # DATABASE_URL is automatically exported when export-env is 'true' (default).
```

## Inputs

| Input | Default | Description |
| --- | --- | --- |
| `version` | `''` | PostgreSQL major version (e.g. `15`, `16`, `17`). Empty selects the highest version already installed under `/usr/lib/postgresql`. |
| `install-missing` | `'true'` | Install the requested major version via `apt-get` (adding PGDG when needed) if not already installed. Set `'false'` to fail instead of installing. |
| `database` | `'ci_test'` | Database name to create (validated PostgreSQL identifier). |
| `user` | `'postgres'` | Superuser role name to configure (validated PostgreSQL identifier). |
| `password` | `'postgres'` | Role password. Custom non-default passwords are automatically masked via `::add-mask::`. |
| `port` | `'5432'` | TCP port on `127.0.0.1` (`1024`–`65535`). |
| `data-dir` | `'/tmp/ci-pgdata'` | Ephemeral `PGDATA` directory. Must be traversable by OS user `postgres` — **never** use `$RUNNER_TEMP` on GitHub-hosted runners because `/home/runner` is `0750`. |
| `export-env` | `'true'` | Export `DATABASE_URL` to `$GITHUB_ENV`. |

## Outputs

| Output | Description |
| --- | --- |
| `host` | Listen host (`127.0.0.1`). |
| `port` | Configured TCP port. |
| `database` | Created database name. |
| `user` | Configured role name. |
| `url` | Connection URL (`postgresql://<user>:<encoded-password>@127.0.0.1:<port>/<database>`). |
| `version` | Resolved PostgreSQL major version. |
| `data-dir` | Path to the initialized `PGDATA` directory. |

## Design notes

- **Ephemeral CI tuning:** Configures `fsync=off`, `synchronous_commit=off`, and
  `full_page_writes=off` for fast test execution. Use only for disposable CI databases.
- **Port isolation:** Stops any pre-running cluster on the target port before
  initializing so multiple clusters on different ports can coexist when given distinct
  `data-dir` paths.
- **Credential safety:** Never prints passwords or `DATABASE_URL` to stdout/stderr,
  passes DDL over stdin rather than process arguments, and masks custom passwords with
  `::add-mask::`.
