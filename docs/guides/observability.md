# Observability

Revel uses **Loki, Grafana, Tempo, and Prometheus** plus Pyroscope for comprehensive observability across logs, traces, metrics, and profiling.

---

## Architecture Overview

```mermaid
flowchart TB
    subgraph Application
        DJ[Django] --> SL[structlog]
        DJ --> OT[OpenTelemetry]
        DJ --> PM[django-prometheus]
        CL[Celery] --> SL
        CL --> OT
    end

    subgraph Observability Stack
        SL --> LK[Loki<br/>Log Aggregation]
        OT --> TP[Tempo<br/>Distributed Tracing]
        PM --> PR[Prometheus]
        AL[External Profiler<br/>e.g. Alloy eBPF] -.-> PY[Pyroscope<br/>Continuous Profiling]
    end

    subgraph Visualization
        LK --> GF[Grafana]
        TP --> GF
        PR --> GF
        PY --> GF
        GF --> ALR[Alerting]
    end
```

| Component | Purpose | Retention |
|---|---|---|
| **Loki** | Log aggregation | 30 days |
| **Tempo** | Distributed tracing (OpenTelemetry) | 30 days |
| **Prometheus** | Time-series metrics | 30 days |
| **Pyroscope** | Continuous profiling (flamegraphs) | 30 days |
| **Grafana** | Unified visualization & alerting | N/A |

---

## Quick Start

After `make setup`, only the core services (PostgreSQL, Redis, ClamAV, Mailpit) are running.
To switch to the full observability stack:

```bash
docker compose down                                      # stop compose.yaml first
docker compose -f docker-compose-observability.yml up -d
make run                                                 # with FEATURE_OBSERVABILITY=True in .env
```

!!! note "Standalone, not additive"
    `docker-compose-observability.yml` bundles the core services *and* the observability stack,
    so it **replaces** `compose.yaml` (same container names, so don't run both). It does **not**
    include Mailpit, so email testing is unavailable while it's running.

!!! note "`FEATURE_OBSERVABILITY` after `make setup`"
    `make setup` runs the server with `FEATURE_OBSERVABILITY=False` to avoid connection errors to
    services that aren't running. Once the observability stack is up, set
    `FEATURE_OBSERVABILITY=True` in your `.env`. The old `ENABLE_OBSERVABILITY` name is still
    honoured as a deprecated alias.

| Service | Purpose | URL | Credentials |
|---|---|---|---|
| **Grafana** | Dashboards for logs, traces and metrics | http://localhost:3000 | admin / admin |
| **Prometheus** | Metrics collection and querying | http://localhost:9090 | - |
| **Loki** | Log aggregation | http://localhost:3100 | - |
| **Tempo** | Distributed tracing | http://localhost:3200 | - |
| **Pyroscope** | Profiling UI | http://localhost:4040 | - |
| **Django metrics** | Application metrics endpoint | http://localhost:8000/metrics | - |

### Verifying the setup

1. **Check startup logs** for the initialization line:
   ```
   OpenTelemetry tracing initialized: service=revel, sample_rate=1.0, endpoint=http://localhost:4318
   ```
2. **Check the metrics endpoint**: http://localhost:8000/metrics should return Prometheus metrics.
3. **Generate some traffic**, e.g. `curl http://localhost:8000/api/docs`.
4. **Check Grafana** (http://localhost:3000, Explore):
    - **Loki** for logs: `{service="revel"} | json`, or errors only: `{service="revel"} | json | level="error"`
    - **Tempo** for traces: search by service name `revel`
    - **Prometheus** for metrics: `rate(django_http_requests_total[5m])`

### Further reading

These live in the repository's `observability/` directory:

- [OBSERVABILITY_SPEC.md](https://github.com/letsrevel/revel-backend/blob/main/observability/OBSERVABILITY_SPEC.md): full specification and implementation plan
- [OBSERVABILITY_IMPLEMENTATION.md](https://github.com/letsrevel/revel-backend/blob/main/observability/OBSERVABILITY_IMPLEMENTATION.md): what's implemented and how to use it
- [GRAFANA_ALERTING.md](https://github.com/letsrevel/revel-backend/blob/main/observability/GRAFANA_ALERTING.md): alert rules and notification setup (Email, Slack, Discord, PagerDuty)
- [ASYNC_LOGGING.md](https://github.com/letsrevel/revel-backend/blob/main/observability/ASYNC_LOGGING.md): async logging architecture

---

## Structured Logging

Revel uses **structlog** with JSON output, optimized for Loki ingestion.

### Key Features

- **JSON output**: Machine-parseable log events for Loki
- **PII scrubbing**: Automatic redaction of passwords, card numbers, and SSNs. Email-shaped text is replaced with `[EMAIL]` in every string value (any field name, nested dicts and lists, event text and exception text). The mask also covers a URL-encoded or full-width at sign, encoded dots, double encoding, a domain without a dot and an IP address in brackets. This is a safety net with known limits: `=`, `/` and `?` end a local part, because they are URL syntax, and a quoted local part (`"a b"@x.com`) is not masked. A `name@host` text such as a Celery worker name is masked too. Do not put addresses into log calls: log lines name an account by id (`user_id`).
- **Failure logs**: Write `error=error_summary(exc)` and, when a traceback helps, `exception=traceback_without_text(exc)` (`common/exception_logging.py`). The first gives the type name and the error codes (Stripe code, parameter, HTTP or SMTP status, request id). The second gives the frames and types without the exception text. Keep these two field names: Alloy ships only the fields that it lists, and `error_type` is not one of them. `exc_info` and `logger.exception` print the exception text. A database error also gives its SQLSTATE and, when available, the constraint, table and column.
- **Unhandled errors**: The `unhandled_exception` log of the API handler and of the request middleware follows this rule. The API handler also logs the request headers, query, form and JSON body, and hides the values of the keys in `SENSITIVE_KEYS` (`api/exception_handlers.py`): credentials, personal data and private typed text. Add a key there when a new request field holds one of these. The keys are exact. Published organizer text such as a name or a description stays. Alloy does not ship these request fields, so they are only in the container output.
- **Library failure lines**: Django (`django.request`, `django.security.*`, and `django.db.backends.base` for a failed `on_commit(robust=True)` callback) and Celery (`celery.app.trace`, and the Celery warning for a failure outside the task body) write their own failure lines. The processor `redact_failure_text` (`common/observability/log_redaction.py`) replaces the exception text in the message with the type and the codes, and passes the path of a `django.request` line through `redact_url_value`. A line with a traceback also gets the same two fields. Celery retry and expected-failure lines have no traceback. The level and the task name and id stay. If the processor cannot redact a line, the event is `log_redaction_failed`, with the same level and logger. Another library logger that writes exception text needs its name in this processor.
- **Paths**: The request context, the handlers in `api/exception_handlers.py` and the request middleware log the path through `redact_url_value` (`common/observability/tracing.py`), which hides token segments. Add a new token route to `_SECRET_PATH_SEGMENT`.
- **Log output**: The handlers write JSON directly to the console (and to `revel.log` when `DEBUG` is on). Alloy reads the container output.
- **Automatic context enrichment**: Every log event includes contextual fields from middleware

### Enriched Fields

=== "HTTP Requests"

    Fields automatically added by the logging middleware (`StructlogContextMiddleware`):

    | Field | Description |
    |---|---|
    | `request_id` | Unique ID per request |
    | `user_id` | Authenticated user's ID |
    | `ip_address` | Client IP address |
    | `method` | HTTP method (GET, POST, etc.) |
    | `path` | Request path |
    | `trace_id` | OpenTelemetry trace ID (for log-to-trace correlation) |
    | `endpoint` | Resolved Django view name |
    | `organization_id` | Organization context (when available) |

=== "Celery Tasks"

    Fields automatically added for background tasks:

    | Field | Description |
    |---|---|
    | `task_id` | Celery task ID |
    | `task_name` | Task function name |
    | `queue` | Queue the task runs on |
    | `retries` | Current retry count |

### Usage

```python
import structlog

logger = structlog.get_logger(__name__)

# Structured key-value logging
logger.info("ticket_purchased", user_id=user.id, event_id=event.id, tier=tier.name)

# Automatic PII scrubbing
logger.info("login_attempt", user_id=str(user.id), password=password, note="sent to user@example.com")
# Output: {"event": "login_attempt", "user_id": "...", "password": "[REDACTED]", "note": "sent to [EMAIL]"}
# Email-shaped text in any field, at any depth, is replaced with [EMAIL] (known limits: see above). Log the user id
# instead of an address; the scrubber is a safety net, not a licence to log addresses.
# Passwords, cards and SSNs are redacted by key name.
```

---

## Distributed Tracing

OpenTelemetry provides end-to-end tracing across Django requests, Celery tasks, and database queries.

### Auto-Instrumented Components

- Django HTTP requests
- Celery task execution
- PostgreSQL queries
- Redis operations

### Sampling Configuration

| Environment | Sample Rate | Rationale |
|---|---|---|
| Development | 100% | Full visibility for debugging |
| Production | 10% | Balance between visibility and overhead |

Traces are exported via OTLP protocol to Tempo.

### Text in Spans

A span follows the failure log rule. `init_tracing` calls `redact_span_exception_text` (`common/observability/tracing.py`). It changes the SDK `Span` so that:

- an exception event holds the type, the error codes (for a database error: SQLSTATE, constraint, table, column) and the stack frames, but not the exception text;
- a status description is the same summary, or empty;
- the Celery attribute `celery.retry.reason` is the type name only.

The URL attributes of the server span go through `redact_url_value`. It masks the values of the query parameters in `REDACTED_QUERY_PARAMS`: credentials and typed text. Add a new parameter there when it holds one of these. Do not put typed text into a span attribute or event yourself.

---

## Metrics

### Sources

- **django-prometheus**: HTTP request duration, status codes, database connection pool, active requests
- **PostgreSQL exporter**: Database-level metrics (connections, query performance, replication)
- **Redis exporter**: Memory usage, connected clients, command stats

### Metrics Endpoint

```
http://localhost:8000/metrics
```

Exposes Prometheus-format metrics from the Django application.

### Telegram bot heartbeat

The `telegram` container exports no metrics. The bot logs one INFO line, `telegram_bot_heartbeat`, every 5 minutes while its event loop runs (`telegram/bot.py`). A Loki rule alerts when the line is absent for 15 minutes. Keep the event name in sync with the rule in the infra repository.

### Custom Business Metrics

Custom metrics live in `common/observability/metrics.py`, on the default
`prometheus_client` registry that `django_prometheus` already exposes at `/metrics` — no
extra wiring. **Only add one if someone is going to alert on it**, and keep labels
low-cardinality (never a session id, user id, or event id — those belong on the log line).

| Metric | Meaning |
|---|---|
| `revel_stripe_session_total_mismatch_total{call_site}` | Stripe's session total disagreed with `sum(Payment.amount)`. `call_site="preflight"`: caught before the session existed, nobody charged. `call_site="webhook"`: **the buyer has been charged**. |
| `revel_stripe_session_paid_without_payments_total` | A session that captured money was confirmed with no `Payment` rows to confirm — charged buyer, no record. It also counts a session that has only the released rows of a cancelled event left and charged more than they record. For a Revel ticket or series-pass session the full refund is automatic (`refund_eligible=true` on the log line, then `orphaned_checkout_refund_queued` and `orphaned_checkout_refunded`, or `orphaned_checkout_refund_pending` while Stripe has not finished the refund). Refund by hand in Stripe only when the line says `refund_eligible=false`, or when a refund-failure alert below fires (#1489). |
| `revel_orphaned_checkout_refund_dispatch_failed_total` | The automatic refund of such a session (either case) could not be queued after commit. Nothing retries it: refund the payment intent by hand in Stripe, with the `session_id`, `payment_intent_id` and `organization_id` from the `orphaned_checkout_refund_dispatch_failed` ERROR line. |

| `revel_post_deploy_tasks_failed{task_id}` | Gauge. 1 when the latest run of a post-deploy task FAILED, else 0 (#1715). A SKIPPED run (precondition missing), a run still in progress and a task that is no longer registered all read 0. The `/metrics` view reads `PostDeployTaskRun` at scrape time, because the post-deploy runner is a one-shot container that Prometheus never scrapes. It is served in multiprocess mode too (`common/observability/views.py`). Alert: `max(revel_post_deploy_tasks_failed) > 0` for 10 minutes. |

The first three are **one-occurrence incidents**, so they alert with no `for:` delay:

```promql
increase(revel_stripe_session_total_mismatch_total[5m]) > 0
increase(revel_stripe_session_paid_without_payments_total[5m]) > 0
increase(revel_orphaned_checkout_refund_dispatch_failed_total[5m]) > 0
```

Each increment is paired with a self-contained `ERROR` log line carrying the identifiers to
act on — see [the money-correctness runbook](#money-correctness-stripe-session-total-mismatch).

!!! note "Counters are aggregated across gunicorn workers"
    Production sets `PROMETHEUS_MULTIPROC_DIR` on the `web` container, backed by a
    per-container tmpfs ([letsrevel/infra#76](https://github.com/letsrevel/infra/pull/76),
    closing the deployment half of [#757](https://github.com/letsrevel/revel-backend/issues/757)),
    so `/metrics` reports the sum over every worker of the running container and rates are
    trustworthy. That holds within one gunicorn master's lifetime: `on_starting` wipes the
    files on every container restart, so an increment made after the last scrape before a
    restart is lost, and counters start again from zero after each deploy.

    Before that, each worker kept its own registry and a scrape read a random one, so the
    counters looked like they reset constantly. `increase()`/`rate()` over that history are
    inflated (the request counters read ~100x high in Nov 2026), while single-scrape ratios
    such as `_sum / _count` or `histogram_quantile` still describe one worker correctly.

    Only the **web** process is covered. Celery workers export no metrics, so a business
    counter incremented inside a Celery task never reaches Prometheus; rely on its paired
    `ERROR` log line for those.

    How the pieces fit:

    - `prometheus_client` switches metric storage to per-process mmap files in that
      directory automatically (the env var is read at import time, so it must be set in the
      container environment — it cannot be turned on from Django settings).
    - `django_prometheus`' `/metrics` view detects the env var per request and serves the
      aggregated `MultiProcessCollector` registry instead of the in-process one.
    - `src/gunicorn.conf.py` (auto-loaded by gunicorn from its working directory) wipes
      stale metric files when the master starts and runs
      `multiprocess.mark_process_dead()` on `child_exit`.

    Trade-off: the default per-process collectors (`process_*`, `python_gc_*`,
    `python_info`) are absent from the web app's `/metrics`, as they only exist on the
    in-process registry.

---

## Profiling

Revel uses **Pyroscope** for continuous profiling with flamegraph visualization.

!!! warning "Pyroscope SDK Incompatibility"
    The Pyroscope Python SDK (`pyroscope-io`) is currently disabled due to incompatibility with Grafana Pyroscope 1.6+. Profiling can be provided externally (e.g., via a Grafana Alloy eBPF agent at the infrastructure level) without requiring SDK integration. This may change when the SDK is updated.

---

## Alerting

Grafana provides the alerting layer, replacing the previous database-based error tracking system.

### Alert Types

| Alert | Trigger |
|---|---|
| Stripe session total mismatch | `revel_stripe_session_total_mismatch_total` increases (see [runbook](#money-correctness-stripe-session-total-mismatch)) |
| Paid session with no payments | `revel_stripe_session_paid_without_payments_total` increases |
| Automatic refund not queued | `revel_orphaned_checkout_refund_dispatch_failed_total` increases: refund by hand in Stripe |
| Automatic refund failed (Celery) | Loki rule on the ERROR log events `orphaned_checkout_refund_failed` and `late_payment_refund_failed` (Celery exports no metrics, so these are not Prometheus counters). Two cases: (1) the refund could not be created (the line has no `refund_id`, or comes from the Celery task with an error `code`): refund by hand in Stripe with the ids on the line. (2) a refund was created but failed, at once or later (the line has `refund_id`, `status` and `failure_reason`; it comes from the task or from the `refund.failed` / `refund.updated` webhook): do not refund again in Stripe. Read `failure_reason`; when the buyer's card or bank account cannot receive the money (for example a closed account), pay the buyer back another way and record it. `orphaned_checkout_refund_pending` is not an alert. |
| Refund failed after Revel recorded it | Loki rule on the ERROR log events `ticket_refund_failed` and `membership_refund_failed` (#1507). A refund that Stripe failed or canceled, also after it had succeeded; the buyer did not get that refund. The log line does not give the final payment status: another refund of the same payment can have succeeded. Check the payment status and the other refunds of the payment before you act. The line has `refund_id`, `status`, `failure_reason`, `previous_status` and, for a ticket, `credit_note_issued`. Staff with `manage_tickets` and the owner also get the `refund_failed` notification. Do not refund again before you read `failure_reason`. Revel does not reverse an issued credit note: correct it by hand. A cancelled membership subscription stays cancelled. The ERROR log event `removed_ticket_refund_failed` is the same failure for a ticket that is no longer in Revel; the Loki rule does not match it yet. |
| High error rate | 5xx responses exceed threshold |
| Auth failures | Repeated failed login attempts |
| Database errors | Connection pool exhaustion, slow queries |
| Payment failures | Stripe webhook errors or checkout failures *(planned)* |
| Celery task failures | Task error rate exceeds threshold *(planned)* |
| GDPR export failures | Data export tasks failing *(planned)* |
| LLM evaluation failures | AI evaluation errors or timeouts *(planned)* |

### Notification Channels

Grafana supports multiple notification channels:

- Email
- Slack
- Discord
- PagerDuty

### Money-correctness: Stripe session total mismatch

`severity: critical`, **no `for:` delay — one occurrence is the incident.**

The checkout path refuses to write a ledger entry it cannot reconcile: if Stripe's session
total disagrees with `sum(Payment.amount)`, the webhook raises, the whole transaction rolls
back, and Stripe redelivers. That is the correct failure mode, but the rollback discards
every database trace of *the attempt* — so detection does two things at once:

- **The implicated `Payment`/`Ticket` rows are placed under an incident hold** (#756):
  `record_session_total_mismatch` dispatches `events.hold_mismatch_payments` (a bare
  `.delay()` — the broker message survives the rollback), which stamps
  `Payment.incident_hold_at`. `events.cleanup_expired_payments` retains held rows instead of
  deleting them on the normal ~hourly schedule, so you find real rows to reconcile against.
  The hold is bounded: it lapses after `INCIDENT_HOLD_RETENTION` (30 days,
  `events/tasks/payments.py`), after which the sweep reclaims the rows normally.
- Everything needed to recover the buyer is still emitted **at the moment of detection**, on
  one self-contained log line — the only record in the rare race where the sweep locked the
  rows before the hold landed:

```logql
{service_name="web", level="error"} |= "stripe_session_total_mismatch"
{service_name="web", level="error"} |= "stripe_session_paid_without_payments"
```

The line carries `session_id`, `payment_intent_id`, `user_id`,
`charged_minor_units` vs `recorded_minor_units`, and a `payments[]` breakdown of
`ticket_id` / `event_id` / `tier_id` / `guest_name` / `amount`.

**Remediation** (`call_site="webhook"` — the buyer *has* been charged):

1. Find the session/PaymentIntent in Stripe and confirm the captured amount.
2. Refund it.
3. Reconcile against the retained rows: filter the Payment admin by
   "incident hold" (or look up the `payment_ids` from the log line). Re-issue the tickets
   from those rows — or from the `payments[]` breakdown on the log line if the sweep won
   the race before the hold landed.
4. Diff `charged_minor_units` against `recorded_minor_units` to find the pricing bug.
5. **Resolve the hold**: clear `incident_hold_at` on the retained payments in the Payment
   admin. The next sweep run reclaims the rows and releases their tier capacity. An
   unresolved hold lapses on its own after 30 days — the rows are never immortal, but
   resolving explicitly is what keeps the tier's `quantity_sold` honest sooner.

`call_site="preflight"` is the safe half: it fires before a payable session exists, so nobody
has been charged. Still critical — it means a pricing bug shipped — but there is no money to
chase, only a 500 the buyer saw.

!!! note "Do not alert on `stripe_session_rounding_drift`"
    That `WARNING` is structurally unavoidable rounding on zero-decimal currencies, and paging
    on it would page on every reverse-charge cart.

---

## Configuration

The observability stack is controlled by these environment variables:

```bash
# Enable/disable observability (default: varies by environment)
# (legacy name ENABLE_OBSERVABILITY is still honoured as a deprecated alias)
FEATURE_OBSERVABILITY=True
TRACING_SAMPLE_RATE=1.0            # default: 1.0 when DEBUG, 0.1 otherwise
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
```

| Environment | Default | Rationale |
|---|---|---|
| Development | `True` | Full observability for debugging |
| Production | `True` | Required for monitoring |
| CI | `False` | Speed + avoids connection errors to non-existent services |

!!! info "CI Behavior"
    Observability is disabled in CI to prevent connection errors (no Loki/Tempo/Prometheus running) and to keep test execution fast. The `FEATURE_OBSERVABILITY=False` flag disables all exporters and the async log queue.

---

## Reading Production Logs

For day-to-day operations, prefer the operator CLI over hand-writing LogQL:

```bash
# last hour of web errors
.venv/bin/python scripts/loki_logs.py web --level error

# everything for one request, across services, last 6h
.venv/bin/python scripts/loki_logs.py --request-id 9f3c... --since 6h --forward

# 500s in the API, last 2h
.venv/bin/python scripts/loki_logs.py web --status-code 500 --since 2h
```

`scripts/loki_logs.py` talks to Loki through the Grafana datasource proxy (Loki
itself is not exposed publicly) using a Grafana service-account token read from
`GRAFANA_TOKEN`. It filters by service, level, status code, user id, request/trace
id, path, IP, and free-text grep, and has a `-q/--query` raw-LogQL escape hatch.

!!! tip "`loki-logs` skill"

    The `loki-logs` Claude skill wraps this CLI for log investigations (a prod
    error, a stuck Celery task, tracing one request/trace_id/user across services).

---

## Example Queries

=== "Loki (LogQL)"

    Since 1.62.4 each event is a single JSON render, and the request-metadata fields
    (`status_code`, `user_id`, `method`, `path`, `request_id`, `trace_id`,
    `ip_address`, `user_agent`) are promoted to **structured metadata** (1.62.5) —
    filter them with `| field="value"`, no `| json` parse needed. Stream **labels**
    are `service_name`, `level`, and `environment`.

    ```logql
    # All web errors in the last hour
    {service_name="web", level="error"}

    # Errors for a specific user (structured-metadata label filter)
    {service_name="web", level="error"} | user_id="<uuid>"

    # 500s in the API (status_code is a structured-metadata label)
    {service_name="web"} | status_code="500"

    # Celery task failures
    {service_name="celery_default"} |= "task_failure"

    # Payment-related logs
    {service_name="web"} |= "stripe"
    ```

=== "Prometheus (PromQL)"

    ```promql
    # Request rate by status code (5m window)
    rate(django_http_responses_total_by_status_total[5m])

    # 95th percentile request duration
    histogram_quantile(0.95, rate(django_http_requests_latency_seconds_by_view_method_bucket[5m]))

    # Active database connections
    django_db_connections_total

    # Celery task success rate
    rate(celery_task_succeeded_total[5m]) / rate(celery_task_received_total[5m])

    # Error rate percentage
    100 * rate(django_http_responses_total_by_status_total{status=~"5.."}[5m])
      / rate(django_http_responses_total_by_status_total[5m])
    ```

=== "Tempo (Traces)"

    Search for traces in Grafana's Tempo data source:

    - **By service**: `service.name = "revel"`
    - **By endpoint**: `http.target = "/api/events/"`
    - **By status**: `status.code = error`
    - **By duration**: `duration > 1s`
    - **By user**: Tag `user.id = "<uuid>"`

    Traces can be correlated with logs via the `request_id` field, which appears in both Loki logs and Tempo trace attributes.
