# User Journey

This guide documents the primary user flows through the Revel platform, covering both attendee and organizer perspectives.

!!! tip "This guide is a curated overview"
    This page covers the primary flows at a glance. It is **not exhaustive** — for the full, canonical, persona-based user journey map (used to drive E2E test cases), see [`USER_JOURNEYS.md`](https://github.com/letsrevel/revel-backend/blob/main/USER_JOURNEYS.md) in the repository root. Where a subsystem has a dedicated architecture page, the relevant section links to it.

---

## Account Flows

### Registration & Email Verification

New users register via the API, receive a verification email, and confirm their address.

```mermaid
sequenceDiagram
    participant U as User
    participant API as POST /api/account/register
    participant S as register_user()
    participant C as Celery
    participant E as Email
    participant V as POST /api/account/verify

    U->>API: Submit registration (+ Turnstile token)
    API->>S: Validate & create user
    S->>C: Dispatch verification task
    C->>E: Send verification email
    E-->>U: Email with verification link
    U->>V: Click verification link
    V-->>U: Account verified
```

When Cloudflare Turnstile is configured on the instance, registration requires a valid `turnstile_token`; guest RSVP and guest checkout require one too (see [Guest Checkout](#guest-checkout-guest-to-user-upgrade)). The frontend reads the public site key from `GET /api/version` (`turnstile_site_key`, absent when Turnstile is off).

Registering again with the address of an account that is still unverified changes nothing on that account: it is marked as contested and receives a new verification link (the response echoes the submitted details). Verifying a contested account restarts it (password cleared, profile, referral, 2FA and sessions removed) and sends a set-password email. A verified or guest address answers `400`. See [Authentication and sessions](../architecture/auth-sessions.md#unverified-accounts).

### Authentication

=== "Standard Login"

    ```http
    POST /api/auth/token/pair
    Content-Type: application/json

    {
      "username": "user@example.com",
      "password": "secret"
    }
    ```

    Returns an access/refresh JWT token pair. The field is `username` (it holds the email
    address: every account's username is its email). A non-guest account whose email is not
    verified gets `403` with code `email_not_verified` instead (after the password checks out).

=== "With 2FA (TOTP)"

    If the user has TOTP enabled, the initial login returns a partial token. The user must then submit the TOTP code to complete authentication (`POST /api/auth/token/pair/otp`). An unverified account gets `403 email_not_verified` at the password step, before any partial token is issued; `/api/auth/token/pair/otp` answers the same for a partial token issued earlier. The same step applies to every other sign-in that issues tokens: OIDC (`/api/auth/oidc/exchange` answers `{"type": "otp", "token": ..., "return_url": ...}`), email verification and email-change confirmation (both answer `token: {"type": "otp", "token": ...}`). To enable or disable 2FA, the user sends the account `password` with the code.

=== "Google SSO"

    Users can authenticate through any configured OpenID Connect provider (Google on the hosted instance; Keycloak, Authentik, or an institutional IdP on self-hosted ones). The browser is sent to `GET /api/auth/oidc/{provider}/start`, comes back on the provider's callback, and the frontend exchanges the resulting one-time token for Revel JWT tokens via `POST /api/auth/oidc/exchange`.

    !!! note "Configuration"
        Providers are listed in `OIDC_PROVIDERS`; `GET /api/version` exposes them as `sso_providers` so the frontend only shows buttons for what is configured. With no providers configured the routes return `404`.

#### Sessions and instance info

- `POST /api/auth/logout` (`{refresh}`) revokes the presented refresh token and every token rotated from the same login. Other devices stay signed in.
- Refresh tokens rotate on use. Presenting a token again within a short reuse grace after its own rotation (`REFRESH_TOKEN_REUSE_GRACE_SECONDS`, default 30) returns one fresh pair, so a page reload mid-refresh does not sign the user out.
- A password reset, email change, global ban or tenant-domain revoke ends all of the user's sessions, including ones that had already refreshed.
- Emailed links (verification, password reset, email change, account deletion, unsubscribe) answer 400 with a machine-readable `code` (`invalid_token` or `token_expired`), so clients do not match translated messages.
- `GET /api/version` returns `version`, `demo`, `banner`, `demo_booking_url`, `support_email`, `sso_providers`, `turnstile_site_key` and `features` (`organization_creation`, `telegram`, `llm_evaluation`, `referral_applications`, `oauth_provider`), so clients can hide gated UI.

See [Auth & Sessions](../architecture/auth-sessions.md) for rotation, reuse handling and key rotation.

### Profile & Password Management

| Endpoint | Method | Description |
|---|---|---|
| `/api/account/me` | `GET` | Retrieve current user profile |
| `/api/account/me` | `PUT` | Update profile fields |
| `/api/account/password/reset-request` | `POST` | Request password reset email |
| `/api/account/password/reset` | `POST` | Confirm reset with token + new password |

### Account Deletion

```mermaid
sequenceDiagram
    participant U as User
    participant API as API
    participant C as Celery
    participant E as Email

    U->>API: POST /api/account/delete-request
    API->>C: Dispatch confirmation email
    C->>E: Send deletion confirmation
    E-->>U: Email with confirmation link
    U->>API: POST /api/account/delete-confirm
    API-->>U: Account deleted
```

Confirming the deletion deactivates the account at once. The background task then does one of two things:

- **Full delete.** The account holds no issued ticket or series pass that is still in scope. The account row and its data are deleted, and its payment records cascade with it. For the organizer's revenue and the platform fee invoice, Revel keeps a record of each paid ticket and membership for 10 years, without a name or an email address (see [Sales of Deleted Accounts](../architecture/billing-and-vat.md#sales-of-deleted-accounts)).
- **Erase in place.** The account holds an ACTIVE or checked-in ticket for an event that is upcoming or ended less than 120 days ago, or an ACTIVE series pass. The row stays without personal data (`erased_at` is set). The tickets, passes, payments and refunds stay valid, and the holder name and email are kept on them for the organizer. The organizer can still cancel or refund them; those emails go to the kept email. A daily task removes each kept ticket 120 days after its event, and a pass after its last covered event when the series has no upcoming event (a cancelled pass does not wait for upcoming events, or for events that the series pass covers later). The attendee count of that past event then goes down; the revenue does not change. The account row goes when nothing is left. See [Account erasure](../engineering-notes.md#account-erasure-keep-the-holdings-erase-the-person).

---

## Core Flows

### Event Eligibility Check

Before a user can RSVP or purchase a ticket, they must pass the **eligibility pipeline**, a series of gates that check membership, questionnaire status, blacklists, capacity, and more.

!!! info "See Also"
    The eligibility pipeline is documented in detail in the [Architecture section](../architecture/index.md). This section covers only the user-facing flow.

```mermaid
flowchart LR
    A[User requests access] --> B{Eligibility Pipeline}
    B -->|All gates pass| C[Access granted]
    B -->|Gate fails| D[Denied with reason]
```

### Questionnaire Submission & Evaluation

Some events require users to complete a questionnaire before gaining access.

```mermaid
sequenceDiagram
    participant U as User
    participant API as API
    participant C as Celery
    participant SE as SubmissionEvaluator
    participant LLM as LLM Provider

    U->>API: Submit questionnaire answers
    API->>C: Dispatch evaluation task
    C->>SE: Evaluate submission
    SE->>SE: Calculate score
    SE->>LLM: Request AI evaluation (if configured)
    LLM-->>SE: Evaluation result
    SE-->>SE: Determine outcome
    Note over SE: APPROVED / REJECTED / PENDING_REVIEW
    SE-->>U: Notification with result
```

The evaluation mode depends on the questionnaire configuration:

| Mode | Behavior |
|---|---|
| **Automatic** | Score-based with optional LLM evaluation; no human review |
| **Manual** | All submissions go to `PENDING_REVIEW` for organizer review |
| **Hybrid** | LLM evaluates first; edge cases sent to `PENDING_REVIEW` |

---

## Attendee Flows

### Browsing Events & Organizations

Users browse public events and organizations. Visibility is handled by the `for_user` queryset manager, which filters based on:

- Event/organization visibility settings (public, unlisted, members-only, private)
- User membership status
- Event publication state (draft events hidden from non-organizers)

!!! info "Unlisted visibility"
    Organizations and events set to **UNLISTED** are accessible via direct link but hidden from browse/search listings. This is useful for soft launches or invite-link-only events.

### RSVPing to an Event

Logged-in users RSVP with `POST /events/{event_id}/rsvp/{answer}`; guests use the `/public` twin (`/events/{event_id}/rsvp/{answer}/public`), which needs a `turnstile_token` when Turnstile is configured.

```mermaid
sequenceDiagram
    participant U as User
    participant EM as EventManager
    participant EP as Eligibility Pipeline

    U->>EM: Request RSVP
    EM->>EP: Check eligibility
    EP-->>EM: Eligible / Not eligible
    alt Eligible
        EM-->>U: RSVP confirmed
    else Not eligible
        EM-->>U: Denied with reason
    end
```

### Getting Tickets

The ticket acquisition flow depends on the payment method configured for the ticket tier:

=== "Free / Offline"

    Ticket is issued directly upon request (after eligibility check).

=== "Online (Stripe)"

    ```mermaid
    sequenceDiagram
        participant U as User
        participant API as API
        participant S as Stripe

        U->>API: POST /events/{event_id}/checkout (cart)
        API->>S: Create Stripe session
        S-->>API: Checkout URL
        API-->>U: Redirect to Stripe
        U->>S: Complete payment
        S->>API: Webhook confirmation
        API-->>U: Ticket issued
    ```

A purchase is a cart: `POST /events/{event_id}/checkout` takes the items (one or several tickets, with a `pwyc_amount` per pay-what-you-can item) and returns either the issued tickets or a Stripe checkout URL. Guests use `POST /events/{event_id}/checkout/public`, which requires a `turnstile_token` when Turnstile is configured. A tier can be restricted with `purchasable_by=non_members` (optionally excluding specific membership tiers); excluded members still see it but checkout refuses with the `choose_another_tier` next step.

### Series Passes (Season Tickets)

For event series, attendees can buy a [series pass](../architecture/series-passes.md) instead of individual tickets: one purchase (pro-rata priced by how many covered events remain) materializes a real ticket for every covered event, all drawn from the same tier capacity as direct sales. The pass has its own QR (`series:<uuid>`) accepted at check-in for any covered event, plus its own PDF and Apple Wallet downloads.

### Joining an Organization (Membership Applications)

Users join organizations through the membership-eligibility pipeline:

1. `GET /api/me/organizations/{slug}/join-eligibility` previews the outcome —
   the structured `next_step` (submit questionnaire, wait for approval,
   proceed, …) drives which CTA the frontend renders.
2. `POST /api/me/organizations/{slug}/apply` creates the application. A
   gate-free application completes instantly (membership granted); otherwise
   it stays PENDING and advances every time it is read
   (`GET /api/me/applications/{id}` — poll after submitting a questionnaire).
3. Applications can be cancelled; a rejection allows a fresh re-application.
4. **Offline-paid plans.** When the plan is paid directly to the organization, the member is held as
   `awaiting_payment` with a pending subscription and sees `payment_instructions` and
   `payment_due_by` (30 days; the daily sweep cancels an unpaid request after that). No membership
   benefits apply until staff record the first payment. While payment is awaited, `apply` returns
   `200` with the existing application (no second row or staff notification); `409` carries
   `reason_code` and `next_step` (for example when the person is already an active member). The
   member can cancel the pending request themselves.
5. **Complete profile.** An organization can require a complete profile (profile picture, pronouns and
   a name) to join (`requires_full_profile`). Until the profile is complete, the preview answers
   `next_step=complete_profile` with `missing_profile_fields`, and `apply` answers `400` with the same
   body and creates no application. Existing members, pending or approved applications and open
   subscriptions are not affected.

Private organizations answer 404 on both endpoints (no existence leak). See
[Membership Eligibility](../architecture/membership-eligibility.md).

### Membership Subscriptions (Member)

Where an organization sells subscription plans:

1. Public plan listings show price, cadence, and availability — `sold_out`
   (cap reached) and `sales_status` (paused) render distinct states.
2. `POST /api/me/organizations/{org_id}/subscribe` starts an ONLINE
   subscription and returns a hosted Stripe Checkout `checkout_url`; the
   member is redirected there to pay the first invoice (same UX as ticket
   checkout). Abandoning the redirect is harmless — re-subscribing returns
   the same open session's URL, or mints a fresh one if it expired.
3. Members self-serve cancel (immediate or at period end), switch plans
   (upgrades prorate immediately; downgrades apply at the period boundary),
   open the Stripe billing portal, and revive a recently expired ONLINE
   subscription. OFFLINE subscriptions are managed by the organization's staff.
4. Failed or SCA-blocked renewals move the subscription to `PAST_DUE` and
   notify the member with a portal link; after the org's grace period it
   expires with a revival CTA.

See [Membership Subscriptions](../architecture/membership-subscriptions.md), including the offline join flow.

### Managing Potluck Items

For potluck-style events, attendees can:

1. View the potluck item list for the event
2. Claim items they will bring
3. Release items they can no longer bring
4. Add custom items to the list

!!! info "Automatic release"
    If a user cancels their RSVP or ticket, any potluck items they claimed are automatically released back to the pool.

---

## Organizer Flows

### Organization Management

```mermaid
flowchart TD
    A[Create Organization] --> B[Manage Details]
    A --> C[Manage Members & Staff]
    A --> D[Create Events]

    C --> C1[Invite members]
    C --> C2[Assign roles]
    C --> C3[Remove members]

    D --> D1[Configure event settings]
    D --> D2[Set up ticket tiers]
    D --> D3[Build questionnaires]
    D --> D4[Manage invitations]
```

### Managing Members & Staff

| Action | Required Permission |
|---|---|
| Edit organization details | `edit_organization` |
| Invite/remove members | `manage_members` |
| Assign staff roles | `manage_members` |
| Manage subscription plans & subscriptions | `manage_subscriptions` |

### Membership Subscriptions (Organizer)

Organizations can charge recurring membership fees per tier — the "venue card"
model. Staff with `manage_subscriptions` can:

- Create plans on a tier (`Monthly`, `Annual`, …) as **OFFLINE** (cash/bank
  transfer, staff-recorded) or **ONLINE** (Stripe on the org's Connect account).
- Bound and pause sales: `max_subscriptions` caps concurrent non-terminal
  subscriptions (slots free automatically when one cancels or expires);
  `sales_status=PAUSED` stops member self-service sales while staff can still
  manage subscriptions manually. Archived plans are retired outright.
- Drive the lifecycle end-to-end: create OFFLINE subscriptions, record
  payments, cancel/pause/resume/revive, refund (a full-period refund
  auto-cancels the subscription), force-migrate subscribers after a price
  change, and read per-org MRR/churn metrics.
- Move a subscriber to another plan (`change-plan`), and correct or void a manually recorded
  payment (`PATCH /payments/{id}` and `POST /payments/{id}/void`). Only offline, never-refunded, non-voided payments can be edited; otherwise the API answers `409`
  with a stable `code`.
- Organization policy: `membership_grace_period_days` (default 7), `membership_refund_policy`.

See [Membership Subscriptions](../architecture/membership-subscriptions.md)
for the full architecture.

### Member Register (Organizer)

Each organization keeps a legal register of membership periods that outlives platform accounts:
records can be created by hand, edited, ended, exported, linked to a Revel account by invitation,
merged or unlinked, and checked for possible duplicates. A ticket tier can grant a **day
membership**, a temporary register record covering the event window that carries no platform
privileges. Staff can also keep a **private organizer note** about a person; it is shown to staff
(with `check_in_attendees`) and the owner at check-in and never to the person. See
[Member Register](../architecture/member-register.md).

### Membership Applications (Organizer)

Prospective members apply through the membership-eligibility pipeline
(questionnaire and/or manual approval, per-org and per-tier knobs). Staff
review pending applications and approve (member materialized at the tier) or
reject. See [Membership Eligibility](../architecture/membership-eligibility.md).

### Invitations

Organizers can invite users to events in two ways:

- **Direct invitation**: User has an account; invitation is linked immediately
- **Pending invitation**: User does not have an account; invitation is stored by email and linked upon registration. A notification email is sent to the pending invitee with event details.

Organizers can set a custom `invitation_message` on the event. This message is rendered into every invitation (direct, token claim, and pending conversion) using safe string interpolation with placeholders: `{user_name}`, `{event_name}`, `{organization_name}`, `{event_date}`. The message is included in invitation emails (HTML and plain text) and Telegram notifications.

### Building Questionnaires

Organizers create questionnaires with configurable:

- Questions (multiple types: text, choice, scale, etc.)
- Scoring rules per question
- Evaluation mode (automatic, manual, hybrid)
- Pass/fail thresholds

### Reviewing Submissions

For questionnaires in **manual** or **hybrid** mode, organizers review submissions in the admin panel or via the API:

1. View pending submissions
2. Read answers and AI evaluation (if available)
3. Approve or reject each submission

### Event Check-In

```mermaid
sequenceDiagram
    participant S as Staff
    participant App as Check-in App
    participant API as API

    S->>App: Scan attendee QR code
    App->>API: POST check-in request
    API-->>App: Confirmation + attendee details
    App-->>S: Display result
```

!!! note "Permission Required"
    Check-in requires the `check_in_attendees` permission, typically granted to staff members.

Check-in opens at the first of these times that is set:

1. The opening time of the ticket tier (`check_in_opens_offset`).
2. The opening time of the event (`check_in_starts_at`).
3. The event start minus the lead time (`check_in_lead_minutes`, 60 by default, 0 to 1440).

It closes at the closing time of the tier, then of the event, then at the event end. Outside these times, staff can
still check a person in with "check in anyway" (`force`). An edit of the event or of a ticket tier that leaves no time
between the opening and the closing is refused. One case is not checked: an event edit does not check the tiers when
the event has its own opening time (`check_in_starts_at`).

### Organizer Refunds & Event Cancellation

Refunding a payment and cancelling a ticket are orthogonal operations — an organizer can do either
independently. Refund money moves through `Refund` rows (one per attempt); the `charge.refunded` or `refund.updated`
webhook confirms Stripe's side and never touches ticket status or capacity. See
[Refunds](../architecture/billing-and-vat.md#refunds) for the full data-model and webhook detail.

- `POST /event-admin/{event_id}/tickets/{ticket_id}/refund` — refund an online payment, full or
  partial, without cancelling the ticket
- `GET /event-admin/{event_id}/tickets/{ticket_id}/refund-context` — amounts paid/refunded/remaining
  plus a `policy_suggested_amount` (the buyer's own cancellation-policy quote), letting the frontend
  offer quick-select amounts (full remaining, or the policy-suggested one)
- `POST /event-admin/{event_id}/tickets/{ticket_id}/cancel` — cancel a ticket of any payment method,
  with an optional `refund_amount` that issues a Stripe refund (online tickets) or records a manual
  refund note (offline/at-the-door) alongside the cancellation

!!! note "A Stripe-dashboard refund does not cancel the ticket"
    Refunding a charge directly from the Stripe dashboard is recorded — matched back to its
    `Payment`/`Refund` rows via the `charge.refunded` or `refund.updated` webhook — but it never cancels the ticket or
    reclaims tier capacity. The organizer must cancel separately if that's the intent.

#### Cancelling an Entire Event without Refunds

Paid tickets stay as they are. Unpaid reservations, online and offline, are cancelled, and their places and discount
uses go back. A buyer who has not paid gets no payment link, and an online payment that still arrives is refunded. The
organizer returns an offline payment that still arrives. If the event is opened again, these buyers must book again.

#### Cancelling an Entire Event with Refunds

`PATCH /event-admin/{event_id}/update-status` accepts an opt-in `refund_tickets` flag, valid only
together with `status=cancelled`:

1. `GET /event-admin/{event_id}/cancellation-refund-preview` — an advisory pre-flight: total
   refundable per currency vs. the organization's Stripe balance. It never blocks the
   cancellation — a shortfall is surfaced (`balance_sufficient: false`) but the organizer can still
   proceed.
2. `PATCH .../update-status` with `status=cancelled, refund_tickets=true` stamps
   `tickets_refund_started_at` and dispatches a background sweep: a parent task fans out one subtask
   per active ticket, and each subtask refunds (if online) then cancels its ticket independently.
3. Org staff receive a single summary notification once every ticket has settled (or after a bounded
   polling window), reporting cancelled / refunded / failed counts and any tickets still not
   cancelled.
4. **Irreversible once started.** Un-cancelling the event (`update-status` back to a non-cancelled
   status) after `tickets_refund_started_at` is set returns `409` — resuming a crashed or partial
   sweep means re-POSTing the same cancel-with-refund call, not un-cancelling. Every per-ticket
   subtask is idempotent, so re-dispatch safely skips already-cancelled tickets and
   already-fully-refunded payments.

!!! info "`tickets_refund_started_at` is staff-only"
    This timestamp is exposed only in the `cancellation-refund-preview` response (gated by the
    `manage_event` permission) — it must never appear on public/attendee event schemas.

---

## Additional Flows

### Apple Wallet Pass

After obtaining a ticket, users can add it to Apple Wallet:

1. User requests a wallet pass for their ticket via the API
2. The system generates a `.pkpass` file containing event details, QR code, and branding
3. The pass is returned for download and can be added to Apple Wallet

### GDPR Data Export

Users can request a full export of their personal data:

1. User requests data export via `POST /api/account/export-data`
2. A Celery task gathers all personal data (profile, tickets, RSVPs, questionnaire submissions, etc.)
3. The export file is made available for download

### Organization Following

Users can follow organizations and event series to receive notifications about new events:

- Follow/unfollow via the API
- Configure notification preferences (new events, announcements)
- Choose public or private follow visibility

### Waitlist

When an event or ticket tier reaches capacity:

1. User joins the waitlist
2. When a spot opens (cancellation or capacity increase), the next waitlisted user is notified
3. The user can then complete their RSVP or ticket purchase

### Discount Codes

Organizers can create discount codes to offer reduced pricing on ticket purchases:

1. Create code with type (percentage or fixed amount), value, and optional scope (events, series, tiers)
2. Set limits: max uses, per-user limit, minimum purchase amount, validity window
3. Buyer enters code during checkout (`POST /events/{event_id}/checkout`) → validated and applied to price
4. Usage tracked per code and per user
5. A use taken by a checkout that is cancelled or expires before payment completes is given back; a confirmed ticket that is cancelled or refunded later keeps its use

!!! note "Duplicate codes & delete-vs-deactivate"
    Creating a code whose string already exists returns a clear **409 Conflict** (it used to surface as an opaque 500). Deleting a code that has **never been used** hard-deletes it; deleting a code that **has been used** deactivates it instead, preserving usage history.

### Billing Profile Management

Users participating in the referral program can set up a billing profile:

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/me/billing` | Retrieve billing profile |
| `POST` | `/api/me/billing` | Create billing profile |
| `PUT` | `/api/me/billing` | Update billing name, address, and email |
| `DELETE` | `/api/me/billing` | Delete billing profile |
| `PUT` | `/api/me/billing/vat-id` | Add or update VAT ID |
| `DELETE` | `/api/me/billing/vat-id` | Remove VAT ID |

!!! note "Referral payouts"
    A complete billing profile with self-billing agreement and connected Stripe account is required before referral payouts can be processed.

### Bookmarks

Users can privately bookmark events for later. Bookmarks do not sign you up and do not affect eligibility.

- `POST /api/events/{event_id}/bookmark` → `201` for a new bookmark, `200` if it already existed
- `DELETE /api/events/{event_id}/bookmark` is idempotent and works even for events you can no longer see
- `is_bookmarked` is reflected on event list/detail responses; find them via the `bookmarked` facet on `/dashboard/events` (bookmarked **unlisted** events surface there even though they stay hidden from discovery)

### Self-Service Ticket Cancellation & Refunds

Opt-in per ticket tier via `allow_user_cancellation`, `cancellation_deadline_minutes`, and `refund_policy` (tiered % by `minutes_before_event` + flat fee). Both stay relative to the event start. The hour fields (`cancellation_deadline_hours`, `hours_before_event`) are deprecated, kept in sync (rounded down), and lose to the minute fields when both are sent. Buyers see the cancellation terms **before purchase** on `TicketTierSchema`, and the active policy is **snapshotted onto the ticket at purchase** (`refund_policy_snapshot`) so later policy changes never affect issued tickets.

- `GET /events/tickets/{id}/cancellation-preview` — policy windows + a live refund quote for this ticket
- `POST /events/tickets/{id}/cancel` — works for free, offline, at-the-door, and online (Stripe) tickets; online tickets trigger a per-`Payment`, partial-amount-aware Stripe refund
- Blocked cases (already cancelled, checked-in, event started, past deadline) return `409 CancellationBlockedErrorSchema` with a stable `code`; cancelling an already-cancelled ticket returns 409
- Triggers a `TICKET_CANCELLED` / `TICKET_REFUNDED` notification (immediate transactional email) reporting the actual `refund_amount`

### Recurring Events & Series

Organizers can run first-class recurring series: a `RecurrenceRule` + a template event drive rolling-window materialization, where each occurrence is a real, independent `Event`. A daily Celery beat task keeps the window populated; template edits propagate to future occurrences via a field whitelist, and a drift endpoint surfaces occurrences that no longer match the rule after a cadence change. One `SERIES_EVENTS_GENERATED` digest is sent per generated batch for the open occurrences, plus a staff-only notice for draft occurrences.

- Admin: `POST /organization-admin/{slug}/create-recurring-event`, plus `PATCH .../event-series/{id}/template` (with `?propagate=`), `.../recurrence`, `POST .../generate` / `.../pause` / `.../resume` / `.../cancel-occurrence`, and `GET .../event-series/{id}/drift`

!!! info "See Also"
    Full architecture: [Recurring Event Series](../architecture/recurring-series.md).

### Open-Ended Events

An event can be marked `is_open_ended` for ongoing/no-fixed-end events. `end` is still set (defaults to start + 24h) and used internally for ICS/Wallet/upcoming gates; the flag is a display signal so the frontend can render "Ongoing" and hide the end time.

### Polls

Organization-managed polls built on the questionnaire pipeline — a `Poll` is 1:1 with a `Questionnaire` and votes are stored as `QuestionnaireSubmission` rows. Creation and management require the `manage_polls` permission. Polls have a draft/open/closed lifecycle, configurable audience/result visibility, anonymity, and a vote-change policy.

- `/api/polls/` group: list, detail, `GET /{id}/results`, create (`POST /polls/organizations/{org_id}`), patch, `open` / `close` / `reopen`, `duplicate`, delete (owner-only), `POST /{id}/vote`, `DELETE /{id}/vote`

!!! info "See Also"
    Full architecture: [Polls](../architecture/polls.md).

### Content Moderation

Offensive **food-item names** are blocked at creation across all supported languages (the `moderation` app), and staff can delete offensive food items via the admin. Quarantined (malware-flagged) uploads are stored behind a protected, signed-URL media path — never publicly downloadable; staff retrieve them via a signed admin link.

!!! info "See Also"
    Full architecture: [Content Moderation](../architecture/moderation.md).

### Event Schedule / Timeline

Organizers author an ordered list of display-only sessions via `PUT /event-admin/{event_id}/schedule`. Each session has a title, Markdown description, relative start offset, optional duration/location, and an `is_required` badge. The schedule is exposed on the public event detail and copied verbatim on event duplication and recurring-series materialization.

### Revenue & VAT Reporting

A VAT-precise financial-reporting suite for organizers, driven by one tax engine so every view reconciles (online Stripe + offline/at-the-door payments, per currency and per VAT rate; refunds attributed to the period they occurred).

- Live org financials: `GET /organization-admin/{slug}/revenue` (sortable, period- and currency-filtered)
- Downloadable report: `POST /organization-admin/{slug}/revenue-report` → poll `GET .../revenue-reports/{id}`; output is a ZIP bundling an XLSX (Summary + Transactions) and a PDF (per-VAT-rate table)
- Scheduled delivery: org-level `revenue_report_cadence` (`NONE` / `QUARTERLY` / `MONTHLY`, **owner-only** to change) emails the just-closed period's report to the org billing email and owner
- Per-event: `GET /event-admin/{event_id}/tickets/revenue` → `EventFinancialsSchema`

!!! info "See Also"
    Full architecture: [Billing & VAT](../architecture/billing-and-vat.md).

### Guest Checkout & Guest-to-User Upgrade

When an event has `can_attend_without_login=True`, anonymous visitors can attend without an account: a guest RSVP (`POST /events/{event_id}/rsvp/{answer}/public`) or guest ticket checkout (`POST /events/{event_id}/checkout/public`) creates a guest `RevelUser` (`guest=True`) from just a name and email, with optional pronouns. If the guest later registers with the same email, an activation link upgrades the guest account to a full user and all previous guest tickets/RSVPs are preserved. Both guest endpoints require a valid `turnstile_token` when Turnstile is configured (400 otherwise). A guest cart on a free, offline or at-the-door tier, or on an online tier whose total the buyer brings to zero (a 100% code), is only created once the emailed link is clicked. A paid online guest checkout that needs no questionnaire goes straight to Stripe; its tickets are marked `unconfirmed_guest` (the email was never confirmed), which keeps them from making the guest known to the organization. For a cart that needs a questionnaire, see below.

A guest can change a "yes" to "no" or "maybe" also after the invitation link has ended. When the request cannot open the event (for example, the invitation link has ended), the answer to "no" or "maybe" is the same for every request, and the confirmation link goes only to a guest who said "yes" to that event.

The organizer can let guests answer the admission questionnaires of an event with `accept_guest_questionnaires`. The guest sends the answers (`POST /events/{event_id}/questionnaires/public`), confirms them with the link in an email within 24 hours, and gets the result by email. On such an event, a cart that needs a questionnaire is always confirmed by email first, also when it is paid online. The click checks the approval. For a paid online cart, it reserves the tickets and returns the `reservation_id` for the payment. For any other cart, it issues the tickets. When the invitation link waives the questionnaire, a paid online cart goes straight to the payment. The emails about the answers have a link to delete them.

### Self-Served Email Change

Users can change their own email address:

- `POST /account/email-change-request` — requires the current password; sends a single-use confirmation link to the **new** address (proof of control)
- `POST /account/email-change-confirm` — swaps `email` + `username`, **blacklists every outstanding JWT** for the user, and returns a fresh token pair so the confirming device stays signed in (with 2FA on, it returns the OTP challenge `{"type": "otp", "token": ...}` instead, which the client finishes at `POST /auth/token/pair/otp`)

Both addresses receive completion emails; the old address also gets an in-flight notice with a masked rendering of the new address. The flow rejects Google-SSO accounts and same-email / already-taken targets with clear `400`s, and silently no-ops for globally-banned targets. After a confirmed change, the old address gets a single-use undo link, valid for 72 hours. `POST /account/email-change-revert` restores the old address, ends all sessions, removes the password (a reset email goes to the old address), turns 2FA off if it changed after the email change, and removes OIDC identities linked after it. While an undo is possible, a deletion request is refused. Impersonated sessions cannot request an email change.

Confirmation refusals carry a machine-readable `code`: `email_taken` (the address was claimed in the meantime) or `email_change_superseded` (a password reset happened after the link was issued).

---

## Third-Party Apps (OAuth)

Revel is an OAuth 2.1 authorization server and OpenID Provider: a third-party app, script or MCP
host can act on a user's behalf with a token limited to the scopes that user approved. The whole
surface is hidden unless `GET /api/version` reports `features.oauth_provider`. Full developer
reference: [Third-Party Apps (OAuth)](../developer-guide/oauth.md). Persona-level journeys for
E2E: Journey 28 in `USER_JOURNEYS.md`.

```mermaid
sequenceDiagram
    participant App as Third-party app
    participant FE as Revel frontend<br/>/oauth/authorize
    participant API as Revel API
    App->>FE: redirect with client_id, scope, state, PKCE challenge
    FE->>API: GET /api/oauth/authorize?(verbatim query)
    API-->>FE: consent description + consent_ticket<br/>(or redirect_to if already granted)
    FE->>API: POST /api/oauth/authorize?(same query)<br/>{allow, consent_ticket}
    API-->>FE: {redirect_to}
    FE->>App: redirect with ?code=…&state=…
    App->>API: POST /o/token (code + PKCE verifier)
    API-->>App: access token (+ refresh token with offline_access)
```

### Connecting an App

The user reviews the app (name, logo, homepage, privacy policy, and a warning when Revel has not
verified it) and the scopes it asks for, then allows or denies. The consent ticket expires after
five minutes; an expired screen is simply shown again. An app the user already approved for the
same scopes skips the screen.

### Managing Connected Apps

*Settings → Connected apps* (`GET /api/oauth/connections/`) lists each app with the scopes it
holds and when it was last used; **Remove** (`DELETE /api/oauth/connections/{client_id}`) kills
every token it holds. Changing the account email and a global ban also disconnect apps.

### Registering an App (Developers)

*Settings → Developer apps* (`/api/oauth/apps/`, verified email required): public (PKCE-only) or
confidential clients, redirect URIs, and an `allowed_scopes` ceiling. A confidential client's
secret is shown once and can only be rotated. The list shows how many users are connected, never
who.

!!! warning "What an app can never do"
    An app token's power is *granted scopes ∩ the user's current permissions*, and some routes
    accept only the user's own login whatever the scopes: buying, RSVPing and other attendee
    writes, account and security settings, billing, organization finances, Stripe onboarding,
    staff management and organization invitation links. See
    [What app tokens cannot reach](../developer-guide/oauth.md#what-app-tokens-cannot-reach).

---

## Referral Program

### Referral Flow

```mermaid
sequenceDiagram
    participant R as Referrer
    participant N as New User
    participant API as API
    participant S as Stripe

    R->>N: Shares referral code
    N->>API: POST /api/account/register (with referral code)
    API->>API: Validate code, create Referral record
    Note over API: Revenue share % snapshotted

    N->>S: Purchases tickets (over time)
    S->>API: Webhook: payment succeeded
    API->>API: Platform fee recorded on Payment

    Note over API: Monthly (1st): calculate_referral_payouts
    API->>API: Aggregate net platform fees per referral
    API->>API: Create ReferralPayout (CALCULATED)

    Note over API: Monthly (1st, 06:30): process_referral_payouts
    API->>API: Generate statement PDF
    API->>S: Transfer payout amount
    S-->>API: Transfer confirmed
    API-->>R: Email with statement PDF
```

### Joining the Program

Referrers are enrolled through an application (public, gated by
`SiteSettings.referral_applications_enabled`) or an admin invite. Every decision is
taken in the Django admin; the frontend only exposes the apply form and the invite
prefill on the register page.

```mermaid
sequenceDiagram
    participant A as Applicant
    participant API as API
    participant Adm as Platform admin (Django admin)

    A->>API: POST /api/referral/apply {email, code, note}
    API-->>A: 202 (also for blocked / already-enrolled emails)
    API-->>A: "Application received" email
    API-->>Adm: Pushover ping

    alt Approve, verified account exists
        Adm->>API: Approve
        API->>API: Create ReferralCode, link application
        API-->>A: "You're enrolled" email
    else Approve, no verified account
        Adm->>API: Approve (or Invite by email)
        API-->>A: Invite email → /register?referral_invite=<id>
        A->>API: Register / SSO login with that email
        API->>API: Enroll once the email is verified (exact address match)
        API-->>A: "You're enrolled" email
    else Reject / Reject permanently
        Adm->>API: Reject (+ optional note)
        API-->>A: Rejection email (note included when present)
    end
```

| Decision | Effect | Applicant sees |
|---|---|---|
| Approve | Enroll now, or invite email with a register link | Enrolled / invite email |
| Reject | Row closed, may apply again | Rejection email (+ note) |
| Reject permanently | Row closed, future applications from that email silently dropped | Same rejection email |
| Invite by email | Pre-approved application created by the admin | Invite or enrolled email |

Enrollment needs a verified email that matches the invited address exactly (case-insensitive;
plus-tags and dots are not folded). A password signup is enrolled when its email is verified
(or confirmed by a password reset); an SSO account is verified at creation and enrolled then.
Approving an application whose email belongs to an unverified account sends the invite
instead of enrolling. The invitee verifies that account (link or password reset) instead of registering
again, and is enrolled on verification. Guest accounts created by guest checkout are not signups: they are
enrolled when the guest becomes a full user (password set or OIDC login). A verified account that changes its
email is enrolled when the new address holds an approved invite. An email change does not alter an existing
referral code, active or disabled. Enrollment never blocks account
creation — a code taken in the meantime is logged and left for the admin.

### Payout Documents

The document type depends on the referrer's billing profile:

| Referrer Type | Document | VAT Treatment |
|---|---|---|
| B2B (validated VAT ID) | Self-billing invoice (Gutschrift) | Full VAT math with reverse charge for EU cross-border |
| B2C (no VAT ID) | Payout statement | No VAT line |

### Referral Endpoints

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/referral/validate?code=...` | Validate a referral code |
| `GET` | `/api/me` | Includes `referral_code` in response |
| `GET` | `/api/me/referral/payouts` | List referral payout history |
| `GET` | `/api/me/referral/payouts/{id}/statement` | Retrieve payout statement details |
| `GET` | `/api/me/referral/payouts/{id}/statement/download` | Download payout statement PDF |

---

## Attendee Invoicing

Organizations can generate invoices for ticket buyers on their behalf. The invoicing mode is configured per organization.

### Invoicing Modes

| Mode | Invoice Created As | Auto-Emailed | Use Case |
|---|---|---|---|
| `NONE` | — | — | Default (no invoices) |
| `HYBRID` | `DRAFT` | No — org admin issues manually | Org needs review/control |
| `AUTO` | `ISSUED` | Yes | Hands-off automation |

### VAT Preview

Before checkout, the buyer can preview the VAT breakdown based on their billing info:

```mermaid
sequenceDiagram
    participant B as Buyer
    participant API as VAT Preview Endpoint
    participant VIES as VIES (cached)

    B->>API: POST billing info + cart items
    API->>VIES: Validate buyer VAT ID (Redis cache, 30min TTL)
    VIES-->>API: Valid / Invalid
    API->>API: Calculate VAT per item
    API-->>B: Price breakdown (net, VAT, gross per item)
```

| Buyer Scenario | VAT Treatment |
|---|---|
| Physical event — any buyer (domestic, EU cross-border B2B/B2C, non-EU) | Org's VAT rate — admission is taxed where the event takes place (#868) |
| Virtual event — cross-border EU B2B (validated VAT ID) | Reverse charge (buyer pays net, #869) |
| Virtual event — non-EU buyer | No EU VAT (buyer pays net, #869) |
| Virtual event — domestic buyer | Org's VAT rate (correct: buyer residence = org country) |
| Virtual event — cross-border EU B2C | Org's VAT rate as interim treatment — buyer-country rate legally applies via OSS; flagged with `virtual_b2c_disclaimer` (#869) |

For physical events a validated VAT ID never discounts the price; it is only printed on B2B invoices.

### Invoice Lifecycle (HYBRID Mode)

```text
DRAFT → [org edits] → DRAFT → [org issues] → ISSUED → [refund] → CANCELLED
                       ↓
                  [org deletes]
```

### Attendee Invoice Endpoints

#### Buyer-facing

| Method | Path | Description |
|---|---|---|
| `POST` | `/events/{event_id}/tickets/vat-preview` | Preview VAT breakdown |
| `GET` | `/dashboard/invoices` | List issued invoices |
| `GET` | `/dashboard/invoices/{id}/download` | Download PDF |

#### Org admin

| Method | Path | Description |
|---|---|---|
| `PATCH` | `/organization-admin/{slug}/invoicing` | Set invoicing mode |
| `GET` | `/organization-admin/{slug}/attendee-invoices` | List attendee invoices |
| `PATCH` | `/organization-admin/{slug}/attendee-invoices/{id}` | Edit draft |
| `POST` | `/organization-admin/{slug}/attendee-invoices/{id}/issue` | Issue draft |
| `DELETE` | `/organization-admin/{slug}/attendee-invoices/{id}` | Delete draft |

!!! tip "See also"
    For full architectural details including credit notes, numbering, and PDF rendering, see [Billing & VAT](../architecture/billing-and-vat.md#attendee-invoicing).

---

## EU Country Compliance

Revel blocks only the feature a country's law makes non-compliant, only for the sales that law
reaches and only from the date it applies:

- online card payment for events held in Italy;
- attendee invoicing for organizers in Croatia, Portugal, Romania, Slovenia, Greece, Hungary and the Basque Country, and in the rest of Spain from 2027-01-01;
- business-buyer invoices in Belgium and Poland.

Austria, Denmark and Poland get non-blocking organizer notices; Croatia, Slovenia, Greece and Hungary
add one next to the attendee-invoicing setting, and Spain (Navarre with its own wording) does until its 2027 block starts.

The organization and event-detail responses expose a `compliance` object, so the UI can hide what
would be refused. Refused writes answer `422 {"detail"}`.

Every ticket carries the EU fiscal lines: organizer, VAT ID, ticket number, issue time, price and the notice.

Reference: [Compliance](../compliance/index.md). Persona-level journeys for E2E: Journey 29 in
`USER_JOURNEYS.md`.
