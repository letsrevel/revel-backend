# Notifications

Revel has a multi-channel notification system that delivers messages through **in-app notifications**, **email**, and **Telegram**. The system is designed to be extensible, user-configurable, and respectful of user preferences.

## Architecture

```mermaid
flowchart LR
    Trigger["Event Trigger<br/>(service layer)"] --> Dispatcher["Notification Dispatcher"]
    Dispatcher --> InApp["In-App Channel"]
    Dispatcher --> Email["Email Channel"]
    Dispatcher --> Telegram["Telegram Channel"]

    InApp --> DB[(Database)]
    Email --> Celery["Celery Worker"]
    Telegram --> Celery

    Celery --> SMTP["SMTP Server"]
    Celery --> TGBot["Telegram Bot API"]

    Prefs["User Preferences"] -.->|"filter channels"| Dispatcher
```

## Channels

| Channel | Delivery | Templates | Notes |
|---|---|---|---|
| **In-App** | Immediate (database) | `notifications/templates/notifications/in_app/` | Stored as model instances, queryable via API |
| **Email** | Async (Celery) | Django email templates | Supports HTML and plain text |
| **Telegram** | Async (Celery) | `notifications/templates/notifications/telegram/` | Markdown-formatted messages via bot |

!!! tip "User preferences control everything"
    Users can configure which channels receive which notification types. The dispatcher respects these preferences before sending. Notifications also support **digest mode** for batching.

## Notification Types

The following notification types are supported across all channels:

### Event Notifications

| Type | Description |
|---|---|
| `event_cancelled` | An event the user RSVP'd to has been cancelled |
| `event_open` | An event is now open for registration. The user who published it gets none (#1769) |
| `event_reminder` | Reminder before an upcoming event |
| `event_updated` | Event details have changed. None for a draft event, and none to the user who made the change (#1769) |
| `event_refund_summary` | A bulk cancel-and-refund sweep on a cancelled event finished (staff only) |

### Invitation & Membership

| Type | Description |
|---|---|
| `invitation_received` | User received an event invitation |
| `invitation_request_created` | Someone requested an invitation (staff notification) |
| `membership_promoted` | User's membership role was upgraded |
| `membership_removed` | User was removed from an organization |
| `membership_request_approved` | Membership request was approved |
| `membership_request_rejected` | Membership request was rejected |
| `membership_request_created` | Someone applied for membership and the application waits for a staff decision (staff notification). Not sent when the application completes or is approved at once |
| `membership_granted` | User was granted membership directly |
| `membership_card_updated` | The member's tier changed, so the wallet card needs re-adding |
| `membership_payment_requested` | A membership on an offline plan is awaiting payment (to the member). Transactional and mandatory |
| `membership_invitation_received` | Staff invited the user's account to become a member; it carries the personal accept link (valid 14 days). Delivered immediately, can be turned off |
| `membership_offline_joined` | Staff heads-up: someone joined an offline plan (directly, or through an application no staff member decided) and now owes a payment |
| `membership_joined` | Staff heads-up: an application completed and the person is now a member (free tier at once, or the first payment of a free or online plan). Sent only on a first join (no member row before): not for an offline plan, a plan change, or a revival of a CANCELLED member |
| `member_record_linked` | To the person: a verified email linked their account to an organization's member-register entries and they now hold an ACTIVE membership there (one per organization; replaces `membership_granted` on this path). Links to the organization page. See [Member register](member-register.md) |
| `staff_member_record_auto_linked` | Staff heads-up: a member-register entry was linked to an account by verified-email match. See [Member register](member-register.md) |

`membership_payment_requested` and `membership_offline_joined` belong to the offline-paid flow
(join or apply, awaiting payment, active); see
[Membership subscriptions](membership-subscriptions.md).

### Tickets & Payments

| Type | Description |
|---|---|
| `ticket_created` | Ticket was successfully created |
| `ticket_cancelled` | Ticket was cancelled |
| `ticket_refunded` | Ticket payment was refunded |
| `ticket_updated` | Ticket details were updated |
| `payment_confirmation` | Payment was processed successfully |
| `rsvp_confirmation` | RSVP was confirmed |
| `rsvp_updated` | RSVP details were updated |
| `rsvp_cancelled` | RSVP was cancelled |
| `staff_ticket_created` | A ticket was sold (org staff and owners) |
| `staff_ticket_cancelled` | An attendee cancelled their ticket (org staff and owners) |
| `staff_ticket_refunded` | A ticket was refunded to the attendee (org staff and owners) |
| `staff_payment_disputed` | A card dispute was opened or closed on an organizer payment; evidence deadlines are time-boxed. See [Disputes](billing-and-vat.md#disputes) |
| `staff_banned_buyer_paid` | A payment for a ticket or a series pass arrived from a person who is banned from the organization. The ticket or pass is valid; staff keep it, or cancel and refund it (organization owner and staff with `manage_tickets`) |
| `refund_unmatched` | An inbound Stripe refund Revel refused to auto-match to a ticket (staff only) |
| `refund_failed` | A refund failed or was canceled at Stripe after Revel recorded it, also when its ticket is no longer in Revel (organization owner and staff with `manage_tickets`) |
| `ticket_refund_failed` | The buyer's refund failed after an earlier "ticket refunded" email (buyer only) |

!!! note "`ticket_checked_in` is no longer dispatched (1.64.0)"
    The `ticket_checked_in` enum value (and its template/context scaffolding) still
    exists, but no notification is sent on check-in — the holder is already at the
    event, so the message was pure noise.

### Transactional types (bypass the digest)

The **transactional** types (`TRANSACTIONAL_TYPES` in `notifications/enums.py`) are the
payment, ticket and subscription lifecycle types, and the event types with a deadline. They are time- and
money-sensitive, so they **always deliver immediately and bypass the digest cadence**:

- `payment_confirmation`, `ticket_created`, `ticket_cancelled`, `ticket_refunded`, `ticket_refund_failed`
- `staff_ticket_created`, `staff_ticket_cancelled`, `staff_ticket_refunded`, `staff_payment_disputed`, `staff_banned_buyer_paid`, `refund_failed`
- `org_custom_domain_active`, `org_custom_domain_failed` ([White-Label](white-label.md))
- `webhook_destination_changed`, `webhook_destination_disabled` ([Outbound Webhooks](webhooks.md#organization-scope))
- `subscription_renewal_succeeded`, `subscription_payment_failed`, `subscription_expired`,
  `subscription_cancellation_confirmed`, `subscription_revival_checkout`
- `membership_payment_requested`
- `membership_invitation_received` (its link expires, so it must not wait for a digest)
- `event_reminder`, `event_cancelled`, `event_updated` (the event can start before the next digest). `event_updated` is
  sent only when the name, start, end, address or city changes
- `waitlist_spot_available` (the offer expires)

`subscription_renewal_reminder` and `subscription_price_migration_notice` are advance notices
with days of slack and stay on the digest cadence.

A subset of these, `MANDATORY_TYPES`, can't be opted out of:

- `payment_confirmation`, `ticket_created`, `ticket_cancelled`, `ticket_refunded`, `ticket_refund_failed`
- `subscription_renewal_succeeded`, `subscription_payment_failed`, `subscription_expired`,
  `subscription_cancellation_confirmed`, `subscription_revival_checkout`
- `membership_payment_requested`
- `account_banned`, `system_announcement`
- for a guest only, and by email only: `questionnaire_evaluation_result` (`GUEST_REQUIRED_EMAIL_TYPES`)

See [Email Sending & Opt-Out Policy](email-sending.md#mail-users-cant-opt-out-of). Every other type
honours the user's digest setting: the digest delays only the email. In-app and Telegram go out at once, and
the email waits for the next digest sweep. When the email channel is off, there is no digest, and an email that a
per-type setting asks for goes out at once.

The staff ticket and payment alert types, `refund_failed`, the two `org_custom_domain_*` owner types, the two `webhook_destination_*` owner types,
`membership_invitation_received`, the three `event_*` types above and `waitlist_spot_available` are transactional (they
skip the digest) but **not** mandatory: the recipient can opt out of them.

### Waitlist & Availability

| Type | Description |
|---|---|
| `waitlist_spot_available` | A reserved offer was issued to the user (carries `offer_id`, `expires_at`, `is_cutoff_batch` and event context), or a full event got a free seat that is not reserved (no `offer_id`). See [Advanced Waitlist](waitlist.md). |

### Questionnaires

| Type | Description |
|---|---|
| `questionnaire_submitted` | A questionnaire submission was received (staff notification) |
| `questionnaire_evaluation_result` | Evaluation result sent to the user |

### Potluck

| Type | Description |
|---|---|
| `potluck_item_created` | A new potluck item was added |
| `potluck_item_created_and_claimed` | A potluck item was added and claimed in one action |
| `potluck_item_claimed` | Someone claimed a potluck item |
| `potluck_item_unclaimed` | A potluck claim was removed |
| `potluck_item_updated` | Reserved. Not sent: a plain edit is silent, only a claim, unclaim or reassignment notifies |
| `potluck_item_deleted` | A potluck item was deleted |

### Whitelist Requests

| Type | Description |
|---|---|
| `whitelist_request_created` | User requested whitelist access (staff notification) |
| `whitelist_request_approved` | Whitelist request was approved |
| `whitelist_request_rejected` | Whitelist request was rejected |

### Account

| Type | Description |
|---|---|
| `account_banned` | User's account has been banned from the platform |

### Organization setup

| Type | Description |
|---|---|
| `org_setup_nudge` | Capped reminder to the owner of a stalled organization (forgotten draft, private profile, no events, check-in, gone quiet). Opt-out-able. See [Org setup nudges](email-sending.md#org-setup-nudges) |
| `org_custom_domain_active` | The organization's white-label custom domain went live (PENDING to ACTIVE). To the owner only; opt-out-able and transactional (skips the digest). See [White-Label](white-label.md) |
| `org_custom_domain_failed` | The custom domain failed (PENDING or ACTIVE to FAILED), with Cloudflare's messages and DNS hints. To the owner only; opt-out-able and transactional. The settings link always points to the platform |
| `webhook_destination_changed` | An organization webhook destination was created, got a new target, or got a new signing secret. To the owner only; opt-out-able and transactional. Shows the target hint, never the credentials. See [Outbound Webhooks](webhooks.md#organization-scope) |
| `webhook_destination_disabled` | An organization destination was disabled: by the webhooks engine (gone or failing), by a Revel admin, or by an ownership change (to the new owner). To the owner only; opt-out-able and transactional |
| `org_contact_message_received` | A contact-form submission for the organization (org admins) |
| `fiscal_document_skipped` | Daily digest of invoices or credit notes a country policy made Revel skip (staff only). See [Compliance](../compliance/index.md) |

### Announcements

| Type | Description |
|---|---|
| `org_announcement` | Organization-wide announcement |
| `system_announcement` | Platform-wide notice (Terms of Service, privacy policy, operational). Can't be opted out of, so never promotional |

!!! note "System announcements are sent by Revel staff"
    `system_announcement` is sent from the Django admin ("Send System Announcement") or with
    `python manage.py send_system_announcement`, both through
    `notifications/service/system_announcement.py`. Recipients come from one query
    (`get_recipients`): active users, guests only with `include_guests`. The admin form
    also offers an **owners-only** filter (users who own at least one organization); the
    command has `--dry-run`, `--to-email` (preview to named addresses) and needs `--confirm`
    to send to everyone.

!!! note "Announcements can be sent now or scheduled"
    Org announcements can be **sent immediately**, **scheduled** for a future absolute
    or event-relative time, and optionally **re-sent** to attendees who sign up after the
    first send — all delivered as `org_announcement` notifications through this dispatcher.
    See [Scheduled Announcements](scheduled-announcements.md).

### Series and series passes

| Type | Description |
|---|---|
| `series_events_generated` | Digest: N events were generated for a recurring series. See [Recurring Series](recurring-series.md) |
| `series_pass_purchased` | The holder's series pass activated |
| `series_pass_extended` | The holder's pass gained newly covered events |
| `series_pass_cancelled` | The holder's pass was cancelled |
| `staff_series_pass_purchased` | A series pass was sold (org staff and owners) |
| `staff_series_pass_cancelled` | A holder cancelled their series pass (org staff and owners) |

See [Series Passes](series-passes.md).

### Subscriptions

| Type | Description |
|---|---|
| `subscription_renewal_succeeded` | A membership subscription renewed |
| `subscription_payment_failed` | A renewal payment failed |
| `subscription_expired` | The subscription expired |
| `subscription_cancellation_confirmed` | A cancellation was confirmed |
| `subscription_renewal_reminder` | Advance notice of an upcoming renewal |
| `subscription_price_migration_notice` | Advance notice of a price change |
| `subscription_revival_checkout` | Staff revived a subscription; the member gets the checkout link |

See [Membership subscriptions](membership-subscriptions.md).

### Following

| Type | Description |
|---|---|
| `new_event_from_followed_org` | A followed organization published a new event |
| `new_event_from_followed_series` | A new event was added to a followed series |
| `organization_followed` | Someone followed an organization (org staff notification) |
| `event_series_followed` | Someone followed an event series (org staff notification) |

## Template Structure

Templates are organized by channel under `src/notifications/templates/notifications/`:

```
notifications/
  templates/
    notifications/
      in_app/
        event_cancelled.md
        event_open.md
        ...
      email/
        event_cancelled.html
        event_cancelled.txt
        ...
      emails/
        digest.html
        digest.txt
      telegram/
        event_cancelled.md
        event_open.md
        ...
```

!!! note "Template formats"
    Both in-app and Telegram templates use Markdown (`.md` files). Email templates use Django's standard template system with `.html` and `.txt` variants.

## User Preferences

Users configure their notification preferences per channel and per type. The preference model supports:

- **Per-channel toggles**: Enable/disable each channel independently
- **Per-type toggles**: Fine-grained control over which notifications to receive
- **Digest mode**: Batch the notification emails into periodic summaries. Telegram and in-app notifications still go out one by one, at once (does not apply to the [transactional types](#transactional-types-bypass-the-digest), which always deliver immediately)
- **Per-organization announcement mute**: Stop one organization's announcements without touching anything else

!!! info "Defaults"
    New users receive most notification types on all available channels by default. Exceptions: **potluck notifications** are restricted to in-app only (no email or Telegram) and **guest users** have potluck notifications disabled entirely. Telegram notifications always require the user to have linked their Telegram account.

## Implementation Details

The notification system is implemented in `notifications/service/`, which includes:

- **Dispatcher**: Routes notifications to the appropriate channels based on user preferences
- **Eligibility checks**: Determines which users should receive a given notification (e.g., only attendees of an event)
- **Reminder scheduling**: Schedules event reminders via Celery Beat periodic tasks
- **Digest batching**: Aggregates notifications into periodic digest emails
- **Unsubscribe handling**: Manages per-type and per-channel opt-outs, one-click `List-Unsubscribe`, the per-organization announcement mute and the email suppression list (see [Email Sending & Opt-Out Policy](email-sending.md))

Email is rendered in the **recipient's language**. Celery workers have no active language, so the
email channel wraps rendering in `translation.override(user.language)`, and account and guest
emails resolve it with `recipient_language` (#1372). Notification type labels are translatable
too, so digest group headers follow the recipient's language.

Notifications are triggered from the service layer via Django signals and direct dispatcher calls. Delivery for email and Telegram channels is always asynchronous via Celery tasks.

!!! info "Digest email (overhauled in 1.64.0)"
    The digest groups its notifications by **human-readable type label** (e.g. "Event
    Reminder"). Each item carries its body, a timestamp, and a **"View details"** link
    derived from the notification's context, and the whole email is restyled to match
    the transactional email templates. See `NotificationDigest._build_notification_groups`
    in `notifications/service/digest.py`.

### Digest sweep

`send_notification_digests` runs every hour. `NotificationPreference.last_digest_at` records the last sweep that served
the user, also when there was nothing to send (#2105).

- **Slot:** the current clock hour (hourly), or the latest send time (daily; weekly on Mondays). A daily or weekly slot
  starts 30 minutes before the send time. It stays due until a sweep serves it, so a late sweep still sends the digest.
- **First sweep that sees a digest user:** it sets an empty `last_digest_at` to one hour ago. A slot that is at most 30 minutes
  past is due, and there is no older one to catch up with.
- **No digest wanted** (immediate mode, all notifications silenced, or email off): the sweep clears `last_digest_at`. If the
  user turns the digest on again, they wait for the next send time.
- **Lookback:** one period, or the time since `last_digest_at` if that is longer, plus one hour for rows that were committed
  late. A notification that has an email delivery in any status is never in a digest, so the overlap repeats nothing.
- **One transaction per user** (`send_due_digest`): lock the preferences, read the settings again, lock the
  notifications, write the deliveries, publish the email, commit. The publish comes before the commit, on purpose: a stop
  in the middle can repeat a digest once, but it cannot lose one that is recorded as sent.
- **A notification that cannot be rendered** is left out and logged as `digest_item_failed`, with its id and type. It gets no
  delivery and stays unread in the app. If no notification can be rendered, no email goes out, the slot is served, and the task
  fails at the end.
- **Any other error for one user** rolls back, so the next sweep tries again. It is logged as `digest_failed`.
  The sweep goes on, and the task fails at the end.

!!! info "Event times render in the event's timezone (1.64.0)"
    Event times in notifications and emails are always rendered in the **event's own
    timezone** (via `format_event_datetime`), not the recipient's or the server's.

!!! warning "`FEATURE_TELEGRAM` strips the Telegram channel platform-wide"
    When `FEATURE_TELEGRAM` is off (self-host without a bot), the dispatcher strips the
    Telegram channel from every notification's delivery list — no Telegram delivery is
    ever enqueued, regardless of a user's per-channel preference. See
    [Telegram Bot → Configuration](../guides/telegram-bot.md).

## Admin Pings (Pushover & Discord)

The operator pings (new user, new guest, new organization, referral application) and the daily recap
are sent by the outbound webhooks engine since #1680. Configure them as operator destinations in Django
admin (**Webhook Destinations**). See [Outbound Webhooks → Operator scope](webhooks.md#operator-scope).

The `SiteSettings.notify_*` flags, the backend `PUSHOVER_*` settings and `DISCORD_ADMIN_WEBHOOK_URL` do not
exist any more (removed in #1685). Migration `webhooks/0003` imported them once. `PUSHOVER_*` stays in the
infra `.env`, because Alertmanager uses it. The admin sidebar link **Webhook Deliveries** opens a read-only
list of the deliveries of the webhooks engine.
