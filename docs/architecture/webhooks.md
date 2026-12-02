# Outbound Webhooks

The `webhooks` app sends platform events to external destinations: Discord and Pushover in this release.
It is separate from `notifications`, which sends messages to users. Only the `test.ping` event exists so far.
The admin, the organization API and the real events come in later releases (epic #1677).

## Models

| Model | Purpose |
|---|---|
| `Destination` | A Discord webhook or a Pushover user. `scope` is `operator` (no organization) or `organization` (an organization is required). A check constraint enforces this pair. The credentials are in an encrypted field (`credentials`, a JSON string). `target_hint` holds the host and the last 4 characters for display. The history table does not store the credentials. |
| `OutboundEvent` | The outbox. One row per event. `dedup_key` is unique. `fanned_out_at` is set when the deliveries exist. |
| `Delivery` | One event for one destination (unique pair). It holds the status, the attempt count, `next_attempt_at`, the last HTTP status, the error class and the duration. |

## Flow

1. A service calls `webhooks.service.emit.emit(type, organization, payload, dedup_key)`. The row is written in the caller's transaction. A duplicate `dedup_key` does nothing and does not break the transaction. Inside `events.suppression.suppress_outbound_events()` nothing is written.
2. After the commit, `webhooks.fan_out` creates one delivery for each enabled destination that subscribes to the type and is in scope. A destination created after the fan-out does not get the event. A worker that does not know the type (an old worker during a rolling deploy) leaves the event for the relay, and the relay picks up only the types its own release knows. A drain that does not know the type gives the delivery back without counting an attempt and tries again a minute later. A delivery of a known type that cannot render fails alone; the rest of its batch is still sent.
3. `webhooks.drain` sends the due deliveries of one destination.
4. `webhooks.relay` runs every minute. It fans out events that were not fanned out after 120 s (a lost post-commit dispatch). It starts a drain for each enabled, unpaused destination with due deliveries. The relay is the only retry scheduler: no Celery countdowns are used (`ACKS_LATE` with Redis would run a long countdown twice).
5. `webhooks.retention` runs at 03:30 (Europe/Vienna). It deletes events older than `WEBHOOK_DELIVERY_RETENTION_DAYS`, and their deliveries.

Tasks take IDs only and return counts only, because `CELERY_RESULT_EXTENDED` stores the arguments and the results.

## Drain

- **Lock.** A cache lock per destination, with a random token, lets one drain run at a time. Its TTL (310 s) is longer than the Celery hard time limit (300 s). The release deletes the lock only if the token is still ours.
- **Claim.** Each batch is claimed in a short transaction with `select_for_update(skip_locked=True)`. The claim sets `status=sending`, adds one attempt and sets `next_attempt_at` to the end of a 360 s lease. The HTTP requests run after the commit, outside any transaction. A row whose lease ran out is claimed again. A row whose lease ran out after its last allowed attempt is failed (`lease_expired`).
- **At-least-once.** A crash between a 2xx and the result write sends the message again after the lease, unless that was the last allowed attempt: then the row is failed (`lease_expired`). A rare duplicate chat message is accepted.
- **Bounds.** A drain runs at most 5 batches or 60 s. If due rows remain, it starts a new drain.
- **Coalescing.** Discord sends up to 10 embeds per request and at most 6000 characters. Pushover sends one message for the whole batch.
- **Rate limits.** At most 30 requests per minute and 1000 per day per destination. When a limit is reached, the destination gets `paused_until`. The relay skips a paused destination.

## Outcomes

| Response | Result |
|---|---|
| 2xx | Succeeded. The failure counters of the destination are reset. |
| Timeout, network error, host that does not resolve, 5xx | Retried after 30 s, 2 min, 10 min, 1 h and 6 h, then failed. |
| 429 | The destination is paused for `retry_after` (Pushover: `Retry-After`, else `X-Limit-App-Reset`). The pause is 1 s to 6 h. Without a value, the pause starts at 60 s and doubles for each 429 in a row, up to 6 h. A success resets it. The attempt is not counted, and it is not a failure. |
| Other 4xx, refused target, redirect | Failed. A batch that gets a 400 or 413 is sent again one delivery at a time. |
| Gone (Discord 401/404, Pushover invalid token or user) | The destination is disabled at once. Its open deliveries are skipped. |

A destination is also disabled after 15 consecutive failed requests that span more than 24 hours.

## Providers

All requests go through `common.safe_http.safe_request` with a fixed set of headers.

- **Discord:** the host must be `discord.com` or `discordapp.com` (or their `ptb.` and `canary.` variants). The path must be `/api[/vN]/webhooks/<id>/<token>`. Mentions are disabled. A thread id is optional.
- **Pushover:** the destination brings its own app token and user or group key. The priority is -2 to 1. `validate_pushover_credentials()` checks them with Pushover.

`WEBHOOKS_ALLOW_PRIVATE_TARGETS` lets operator destinations reach private addresses (local development). It never applies to organization destinations.

## Secrets

Credentials never go into task arguments, logs, history rows or error fields. The `httpx` and `httpcore` loggers are set to `WARNING`, because their INFO request lines contain the full URL.

## Settings

| Variable | Default | Purpose |
|---|---|---|
| `WEBHOOKS_QUEUE` | `celery` | The Celery queue of every `webhooks.*` task. |
| `WEBHOOK_DELIVERY_RETENTION_DAYS` | `30` | The age at which events and deliveries are deleted. |
| `WEBHOOKS_MAX_DESTINATIONS_PER_ORG` | `10` | The destination limit for an organization (used by the organization API, later). |
| `WEBHOOKS_GENERIC_ENABLED` | `false` | Turns on the generic signed webhook (later). |
| `WEBHOOKS_ALLOW_PRIVATE_TARGETS` | `false` | Lets operator destinations reach private addresses. |

`reboot_check` counts the tasks on `WEBHOOKS_QUEUE` as well as on the default queue.
