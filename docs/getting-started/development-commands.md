# Development Commands

All development tasks are driven through `make` targets. This page is the complete reference.

!!! tip "Before every commit"
    Run `make check` to catch formatting, linting, type errors, migration issues, missing or untranslated i18n strings, unpinned Celery task names, and file length violations before they hit CI:

    ```bash
    make check
    ```

## Primary Commands

These are the commands you will use most often during day-to-day development.

| Command | Description |
|---------|-------------|
| `make setup` | Complete one-time setup (first time only): installs deps, copies `.env.example` over any existing `.env`, recreates Docker services with `docker compose down -v` (deletes local DB data), bootstraps database, starts server |
| `make run` | Start the Django development server (also generates test JWTs) |
| `make run-e2e` | Start a prod-like gunicorn server behind PgBouncer, plus a Keycloak container for OIDC, for frontend E2E under load (see below) |
| `make check` | Run **all** code quality checks (see below) |
| `make test` | Run the full pytest suite in parallel (`pytest -n auto`) with coverage reporting. Compiles `.mo` catalogs first; on failure it saves the failures section to `.tests.output` |
| `make test-linear` | Run the full test suite sequentially (single process, useful for debugging) |
| `make test-failed` | Re-run only previously failed tests |

!!! tip "`make run-e2e` — prod-like server for E2E under load"
    Parallel frontend E2E runs can open enough concurrent connections to a plain `make run`
    backend to exhaust Postgres (`FATAL: sorry, too many clients already`). `make run-e2e`
    reproduces the production runtime instead: it starts the **PgBouncer** pooler from
    `docker-compose-e2e.yml` and runs **gunicorn** (gthread workers, mirroring infra's
    command) routed through it on port `6432`. This matches where the pressure actually comes
    from — `ATOMIC_REQUESTS` pins one connection per in-flight request across every gunicorn
    worker/thread — and multiplexes those onto a small server pool.

    The same target also starts the **Keycloak** container from `docker-compose-e2e.yml` and sets `OIDC_PROVIDERS=keycloak` (plus the matching `OIDC_KEYCLOAK_*` vars) inline, so the E2E server, and only it, exposes an OIDC provider.

    Only this target opts into PgBouncer (via `DB_USE_PGBOUNCER=True DB_PORT=6432` set inline);
    `make run` and `make test` stay on a direct `5432` connection. Unlike `make run`, gunicorn
    does not serve Django static files, so admin/Swagger pages are unstyled — irrelevant for
    frontend E2E, which only hits `/api/*`. Tune load with `GUNICORN_WORKERS` / `GUNICORN_THREADS`.

    `make run-e2e-daemon` is the same server daemonized (pid in `.e2e-gunicorn.pid`, log in `.e2e-gunicorn.log`); it kills any stale backend first and returns once `GET /api/version` answers. `make stop-e2e` stops it. `make e2e-seed` is the canonical E2E reseed: it recreates Keycloak, runs `migrate --no-input`, runs `reset_events`, then `seed`, then `bootstrap-tests` (in that order, never reorder), then `VACUUM ANALYZE`. These are normally driven from `revel-frontend` (`make e2e-setup` / `make e2e-run`).

## Code Quality and Formatting

`make check` runs all of the following in sequence:

| Step | Command | What It Does |
|------|---------|-------------|
| 1 | `make format` | Auto-format code with ruff |
| 2 | `make lint` | Lint with ruff and auto-fix issues |
| 3 | `make mypy` | Run strict type checking with mypy |
| 4 | `make migration-check` | Verify no migrations are missing (`makemigrations --check`) |
| 5 | `make i18n-check` | Verify the `.po` catalog is complete (keys extracted + translated) |
| 6 | `make i18n-literals` | Verify user-facing error messages are translatable (`scripts/check_i18n_literals.py`) |
| 7 | `make file-length` | Verify no source file exceeds 1,000 lines |
| 8 | `make task-names` | Verify every `@shared_task` pins an explicit `name=` (`scripts/check_task_names.py`) |
| 9 | `make compat-range` | Verify the frontend compatibility range (`scripts/compat_range.py`) |

!!! info "Custom checks"
    `scripts/check_i18n_literals.py` rejects f-strings and untranslated literals in `HttpError(...)` and in exceptions mapped to HTTP handlers; `scripts/check_task_names.py` fails on a bare `@shared_task`. See [Code Style](../contributing/code-style.md).

!!! info "Why a custom file length check?"
    Ruff doesn't currently enforce a maximum file length. Rather than pulling in another linter just for this one rule, we use a lightweight shell script (`scripts/check-file-length.sh`) that fails if any Python file exceeds 1,000 lines.

!!! info "Ruff handles both formatting and linting"
    This project uses [ruff](https://docs.astral.sh/ruff/) as the single tool for both code formatting and linting, replacing the older black + flake8 + isort combination.

## Internationalization (i18n)

| Command | Description |
|---------|-------------|
| `make makemessages` | Extract translatable strings from code and templates, updating `.po` files (deterministic — no `POT-Creation-Date` churn) |
| `make compilemessages` | Compile `.po` files into `.mo` binaries (not committed; built here for local runs) |
| `make i18n-check` | Verify the `.po` catalog is complete: every code string extracted, every entry translated (no empty/`fuzzy`) |

!!! warning "Don't commit compiled translations"
    `.mo` binaries are git-ignored and built during the Docker image build (and before
    tests). Commit only the `.po` sources. The CI pipeline runs `make i18n-check`
    (`scripts/check_translations.py`) and fails on missing keys or untranslated
    entries. See [ADR-0011](../adr/0011-mo-files-built-not-committed.md).

## Database Management

| Command | Description |
|---------|-------------|
| `make migrations` | Create new Django migration files for model changes |
| `make migrate` | Apply all pending migrations |
| `make bootstrap` | Full database initialization: runs `migrate`, creates admin user, loads sample events, the demo personas (only in `DEMO_MODE`) and test data, generates test JWTs |
| `make seed` | Populate the database with large-scale faker-generated data (useful for load testing) |
| `make reset-events` | Reset event data to bootstrap defaults (requires `DEMO_MODE=True`) |

!!! danger "Destructive database commands"
    The following commands will **destroy data**. Use them only when you need a completely fresh start.

    | Command | Description |
    |---------|-------------|
    | `make nuke-db` | Deletes the database and migration files (preserving special data migrations), regenerates migrations, restarts Docker, and runs migrate |
    | `make restart` | **Most destructive**: Deletes the database, removes **all** migration files, regenerates them, restarts Docker, and runs bootstrap |
    | `make flush` | Flushes all data from the database (keeps schema) |

    After running `make nuke-db` or `make restart`, run `make bootstrap` to restore a working database.

## Background Services

Revel uses Celery for asynchronous task processing. In development, Celery runs in **eager mode** by default (`CELERY_TASK_ALWAYS_EAGER=True` when `DEBUG=True`), meaning tasks execute synchronously in the same process. No separate workers needed.

To test with real async processing, set `CELERY_TASK_ALWAYS_EAGER=False` in your `.env` and start the workers:

| Command | Description |
|---------|-------------|
| `make run-celery` | Start a Celery worker to process background tasks |
| `make run-celery-beat` | Start the Celery beat scheduler for periodic tasks |
| `make run-flower` | Start the Flower web UI for monitoring Celery workers and tasks |
| `make run-telegram` | Start the Telegram bot (long-polling mode) |
| `make run-stripe` | Start the Stripe webhook listener (forwards to localhost) |

!!! tip "Running the full stack locally"
    For a complete local environment with real async processing, open separate terminal tabs:

    ```bash
    # Tab 1: Django server
    make run

    # Tab 2: Celery worker
    make run-celery

    # Tab 3: Celery beat (if you need periodic tasks)
    make run-celery-beat

    # Tab 4: Telegram bot (if working on Telegram features)
    make run-telegram
    ```

## Testing

| Command | Description |
|---------|-------------|
| `make test` | Run the full test suite in parallel (`pytest -n auto`) with coverage reporting |
| `make test-linear` | Run the full test suite sequentially (single process, useful for debugging) |
| `make test-failed` | Re-run only tests that failed in the previous run |
| `make test-integration` | Run only tests marked with `@pytest.mark.integration` |
| `make store-durations` | Refresh `.test_durations`, which `scripts/ci_shards.py` uses to balance CI shards (also refreshed weekly by CI) |

All test targets depend on `make compilemessages`, because the i18n tests assert translated strings.

## Security Scanning

| Command | Description |
|---------|-------------|
| `make bandit` | Run [Bandit](https://bandit.readthedocs.io/) static security analysis on `src/` |
| `make audit` | `pip-audit` against the locked dependency graph (known CVEs) |
| `make licensecheck` | Check dependency licenses against the policy in `pyproject.toml` |
| `make deps-check` | `licensecheck` + `audit` |

## Authentication

| Command | Description |
|---------|-------------|
| `make jwt EMAIL=user@example.com` | Generate JWT access and refresh tokens for a given user |

!!! info "Using JWT tokens"
    The generated access token can be used in the Swagger UI or with `curl`:

    ```bash
    curl -H "Authorization: Bearer <access_token>" http://localhost:8000/api/...
    ```

## Documentation

| Command | Description |
|---------|-------------|
| `make serve-docs` | Serve the MkDocs documentation site locally at [localhost:8800](http://localhost:8800) |
| `make build-docs` | Build the static documentation site for deployment |

## Utility Commands

| Command | Description |
|---------|-------------|
| `make shell` | Open the Django interactive shell |
| `make reset-db` | Reset the database using the `reset_db` management command |
| `make db-diagram` | Generate a database entity-relationship diagram (requires `django-extensions`) |
| `make demo-video` | Create pre-arranged scenarios for recording product demo videos (`bootstrap_demo_video`; idempotent) |
| `make bootstrap-tests` | Run only the `bootstrap_test_events` management command (test events for eligibility gates) |
| `make check-version` | Print the deployed prod and demo versions (`/api/version` on `api.letsrevel.io` and `demo-api.letsrevel.io`) |
| `make count-lines` | Count non-blank, non-comment Python lines in `src/` |
| `make tree` | Print the project directory tree (excludes `__pycache__`, images, htmlcov) |
| `make dump-openapi` | Dump the OpenAPI schema to a file |
| `make dump-issues` | Export all open GitHub issues to `issues.md` |
| `make release` | Manual fallback: creates the GitHub release `vX.Y.Z` from the current `pyproject.toml` version (`gh release create --generate-notes`). Normally the release workflow below does this |

## Releases

Releases are PR-driven; `make release` is only the manual fallback. The `/release` skill reconciles `CHANGELOG.md`, bumps the version with `uv version --bump <part>` (never hand-edit `version` in `pyproject.toml`, so `uv.lock` stays in sync) and opens a `release/vX.Y.Z` PR. A release that adds migration files since the previous tag must be at least a minor bump: the `release-bump` job (`release-check.yaml`, script `scripts/check_release_bump.sh`) fails a patch release that adds migrations. When that PR merges, `.github/workflows/release.yaml` tags and creates the GitHub release, which triggers `publish.yaml` to build and push the image.

## Common Workflows

### Starting fresh after a `main` rebase

```bash
make migrate          # Apply any new migrations from main
make bootstrap        # Re-seed base data if needed
make run              # Start the server
```

### Full reset when things go wrong

```bash
make restart          # Nuke Docker + DB, regenerate migrations, run bootstrap (no separate make bootstrap needed)
make run              # Start the server
```

!!! warning "Ephemeral database"
    In development, PostgreSQL uses **tmpfs** (in-memory storage). All database data is lost when the Docker container stops. After any `docker compose down`, you'll need to run `make bootstrap` to restore the database.

### Pre-commit checklist

```bash
make check            # Format + lint + mypy + migration-check + i18n-check + i18n-literals + file-length + task-names + compat-range
make test             # (or make test-linear for sequential execution)
```
