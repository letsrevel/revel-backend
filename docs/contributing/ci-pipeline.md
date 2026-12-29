# CI Pipeline

The Revel backend uses **GitHub Actions** for continuous integration. Every pull request
(and manual dispatch) triggers the pipeline to verify code quality, type safety,
translations, and test coverage.

---

## Pipeline Stages

### 1. Code Quality (`make check`)

The `make check` command runs nine checks in sequence:

| Check | Tool | What It Does |
|---|---|---|
| **Format** | ruff | Auto-formats code to match project style (`ruff format .`) |
| **Lint** | ruff | Catches code quality issues and anti-patterns |
| **Type check** | mypy (strict) | Validates type annotations across the entire codebase |
| **Migration check** | Django | Verifies no migrations are missing (`makemigrations --check`) |
| **i18n check** | custom | Ensures every `_()` string is extracted and every `.po` entry is translated (no empty `msgstr` / fuzzy) — no `.mo` involved |
| **i18n literals** | custom | Ensures user-facing error messages are wrapped in `str(_(...))` (`scripts/check_i18n_literals.py`) |
| **File length** | custom | Ensures no source file exceeds 1,000 lines |
| **Task names** | custom | Ensures every `@shared_task` pins an explicit `name=` (`scripts/check_task_names.py`) |
| **Compat range** | custom | Checks the frontend compatibility range (`scripts/compat_range.py`) |

!!! tip "Run Locally First"

    Always run `make check` before pushing. It catches the same issues CI will flag,
    saving you a round-trip.

!!! note "Local vs CI Behavior"

    Locally, `make check` **auto-fixes** formatting and lint issues (`ruff format .` and `ruff check . --fix`).
    In CI, formatting is checked with `ruff format --check .` (read-only) and linting with `ruff check .` (no `--fix`). Both will fail if any changes are needed.
    This means running `make check` locally may modify files. Review and commit any changes before pushing.

    Ruff rejects an import inside a function (`PLC0415`). Import at the top of the file. If that is not possible (import cycle, task -> service), add the file to the allowlist in `pyproject.toml`; delete the entry when you hoist the file's last such import.

### 2. Tests

CI splits the unit suite into **8 shards**. `scripts/ci_shards.py` gives each shard whole test
files, balanced by the committed `.test_durations` file (refreshed weekly). A new file counts as an
average one. Each shard runs
`-m "not integration and not einvoice_conformance"` and uploads its coverage data. A separate
**Combined coverage gate** job then runs `coverage combine` and
`coverage report --fail-under=90` (branch coverage), so any drop below 90% fails the pipeline.
No single shard enforces the threshold on its own. The gate also fails when a shard fails, is
cancelled or is skipped.

Two steps keep the startup of a shard short:

- **Collection**: a shard imports only its own test files (`--ci-shard 3/8`).
- **Database**: the setup action applies the migrations once, to the `revel` database, while the
  translations compile. Each worker then copies that database: `TEST_DB_TEMPLATE` sets Django's
  `TEST["TEMPLATE"]` in `src/conftest.py`. Django still runs `migrate` on the copy. Nothing is
  cached between runs. Without the variable (local runs), each worker runs the migrations.
  If you make a template locally, set `PUSHOVER_APP_TOKEN`, `PUSHOVER_USER_KEY` and
  `DISCORD_ADMIN_WEBHOOK_URL` to an empty value for `migrate`. If not, `webhooks/0003` imports a
  destination from your `.env`, and tests fail.

Each shard records the tests that it ran. The **Test collection** job lists the full suite without
the split. The coverage gate compares the two, and fails when a test did not run or ran more than once.

The warning "Error when trying to teardown test databases" at the end of a shard is known, and it does not
come from the template. The async telegram tests use the database in a thread that asgiref keeps until the
process ends. Its idle connection to the database of its own worker stays open, so the worker cannot drop
that database. The database goes away with the job.

Measurements of these two steps on 2026-12-29 (same runners and shards, 26222 tests on both sides,
paired runs, no job queued for more than 3 s). Times are in seconds, as "before / after":

| Pair | Slowest shard, pytest step | Slowest shard, setup + pytest | Sum, setup + pytest | Workflow wall time |
|---|---|---|---|---|
| 1 | 490 / 317 | 522 / 445 | 3308 / 2557 | 656 / 537 |
| 2 | 457 / 309 | 489 / 434 | 3018 / 2642 | 583 / 529 |
| 3 | 479 / 323 | 510 / 444 | 3216 / 2869 | 622 / 532 |
| Median | 479 / 317 | 510 / 444 | 3216 / 2642 | 622 / 532 |

- Compare setup + pytest: the migration moved from the pytest step into the setup step.
- By that measure the slowest shard is 11% to 15% faster (median 13%), and the wall time 9% to 18%.
- The setup step now takes 80 to 128 s (before: 20 to 35 s). Most of it is the migration, which uses one CPU.

Each shard runs 3 pytest-xdist workers (`-n 3`). The canary and duration-refresh workflows run
the whole suite on one runner and use 2 workers (`-n 2`). Their workers live longer, and nobody
measured 3 workers there. Do not use `-n auto`: its result depends on whether `psutil` is
installed.

Measurements of the worker count on 2026-12-29, before the two startup steps above (GitHub `ubuntu-24.04` runner, 4 vCPUs, 16 GB, 8 shards). Each pair
ran the same code and the same 26539 tests at about the same time. Times are in seconds, as
"2 workers / 3 workers":

| Pair | Slowest shard step | Sum of shard steps | Workflow wall time |
|---|---|---|---|
| 1 | 525 / 487 | 3173 / 3378 | 679 / 619 |
| 2 | 503 / 437 | 3244 / 2921 | 1189 / 702 |
| 3 | 543 / 447 | 3328 / 2728 | 665 / 580 |
| Median | 525 / 447 | 3244 / 2921 | 679 / 619 |

- The slowest shard was faster with 3 workers in all 3 pairs (7%, 13% and 18%).
- The wall time gain is about 7% to 9%. In pair 2, one job of the 2-worker run stalled for 594 s in
  the checkout step. With the stall in the data the median gain is 9%, and without it about 7%.
- Runner speed changes a lot from run to run. An earlier run with 3 workers, not paired, took 557 s
  for its slowest shard, which is in the range of 2 workers.
- 4 workers gave no gain for the slowest shard: each worker collects the tests and creates its own
  database, and that startup time removes most of the faster execution (2 runs, not paired).
- The lowest available memory was 44% with 3 workers and 33% with 4. Postgres had 12 connections
  or fewer (limit: 100).

A separate **EN 16931 conformance (Factur-X)** job runs `pytest -m einvoice_conformance`,
validating generated Factur-X documents against the CEN rules with the pinned `euinvoice`
artifacts.

### 3. Lockfile Consistency

CI verifies that `uv.lock` is consistent with `pyproject.toml`. If you've changed
dependencies, make sure to run `uv sync` and commit the updated lockfile.

### Other workflows

| Workflow | Trigger | Purpose |
|---|---|---|
| `deps.yaml` / `deps-noop.yaml` | PRs and pushes to `main` touching `pyproject.toml`, `uv.lock`, `Makefile` (the no-op twin reports success when they are untouched) | `make licensecheck` and `make audit` |
| `nightly-audit.yml` | Daily 03:17 UTC | `pip-audit` and `licensecheck` on `main`; opens a tracker issue on failure |
| `bandit.yaml` | PRs and pushes touching `src/**/*.py` or dependencies | Bandit security scan |
| `django-canary.yml` | Weekly (Monday 04:41 UTC) and manual | Runs the tests on Django 6.1 with `DeprecationWarning` as an error. It blocks nothing. Django's own 6.1 deprecations are pending deprecations: they are listed and never fail a test. Read the result in the run summary and the warning annotation. |
| `refresh-test-durations.yaml` | Weekly (Monday) | Refreshes `.test_durations` for shard balancing |
| `publish.yaml` | GitHub release published | Builds and pushes the multi-arch image (amd64 + best-effort arm64) to GHCR |
| `release-check.yaml` | PRs from a `release/vX.Y.Z` branch | `release-bump` job: fails a patch release that adds migrations since the previous tag |
| `release.yaml` | Merge of a `release/vX.Y.Z` PR | Re-checks the bump level, then tags and creates the GitHub release |
| `docs.yaml` | PRs and pushes touching `docs/**`, `src/events/access_rules.md`, `mkdocs.yml`, `pyproject.toml`, `uv.lock`, `.python-version` or the workflow file | Builds the docs with `--strict` from the locked `docs` group in a read-only job; on `main`, a separate deploy job rsyncs the built site and installs no Python packages. |

---

## CI Environment

### Container Image

The lint, test and conformance jobs run inside a pre-built image
(`ghcr.io/letsrevel/revel-backend-ci`, defined by `ci.Dockerfile`) that carries every
system package (GDAL, gettext, WeasyPrint libs), so CI never runs `apt-get`. The image
is tagged by the hash of `ci.Dockerfile` and rebuilt by `.github/workflows/ci-image.yaml`
only when that file changes. Bump its "Security refresh" date to pick up fresh packages.

### Services

Jobs start these as GitHub Actions `services:` (reached by service name, e.g. `DB_HOST=postgres`):

| Service | Purpose |
|---|---|
| **PostgreSQL** (with PostGIS) | Database |
| **Redis** | Cache and Celery broker |

ClamAV is not started: the autouse `mock_clamav` fixture in `src/conftest.py` mocks it.
`docker-compose-ci.yml` is no longer used by GitHub Actions.

!!! note "No Observability Stack in CI"

    The observability services (Loki, Tempo, Prometheus, Grafana, Pyroscope) are
    **not** started in CI. The environment variable `FEATURE_OBSERVABILITY=False`
    disables all observability instrumentation during test runs.

---

## Commit Conventions

!!! info "Recommended"

    The project follows [Conventional Commits](https://www.conventionalcommits.org/)
    for commit messages, though this is not enforced by a pre-commit hook.

Common prefixes:

| Prefix | Usage |
|---|---|
| `feat:` | New feature |
| `fix:` | Bug fix |
| `refactor:` | Code restructuring without behavior change |
| `test:` | Adding or updating tests |
| `docs:` | Documentation changes |
| `chore:` | Maintenance tasks (deps, config, CI) |
| `dev:` | Developer tooling and experience improvements |

Example:

```
feat(events): add waitlist support for sold-out tiers

Allows users to join a waitlist when all tickets for a tier are sold out.
Waitlisted users are notified automatically when spots open up.
```

---

## Quick Checklist

Before opening a pull request, verify locally:

- [ ] `make check`: format + lint + mypy + migration-check + i18n-check + i18n-literals + file-length + task-names + compat-range
- [ ] `make test`: all tests pass with 90%+ coverage
- [ ] No file exceeds 1,000 lines
