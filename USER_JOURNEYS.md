# Revel User Journeys V2

This document maps every user journey through the Revel platform, organized by persona. Its purpose is to serve as the source of truth for Playwright E2E test cases on the frontend. Each journey describes the **what** and **why** from the user's perspective — the exact UI steps and assertions will live in the test suite.

> **Last updated**: 2026-10-02 (EU country compliance: per-country gates, `compliance` objects, ticket fiscal lines, organizer notices: #1069; Journey 29)

---

## Table of Contents

- [Platform Overview](#platform-overview)
- [Personas](#personas)
- [Journey 1: Guest / Anonymous User](#journey-1-guest--anonymous-user)
- [Journey 2: New User Registration & Onboarding](#journey-2-new-user-registration--onboarding)
- [Journey 3: Authenticated User (No Organization)](#journey-3-authenticated-user-no-organization)
- [Journey 4: Organization Member](#journey-4-organization-member)
- [Journey 5: Event Attendee (RSVP Flow)](#journey-5-event-attendee-rsvp-flow)
- [Journey 6: Event Attendee (Ticket Flow)](#journey-6-event-attendee-ticket-flow)
- [Journey 7: Guest Attendee (No Account)](#journey-7-guest-attendee-no-account)
- [Journey 8: Organization Owner](#journey-8-organization-owner)
- [Journey 9: Organization Staff](#journey-9-organization-staff)
- [Journey 10: Event Administration](#journey-10-event-administration)
- [Journey 11: Questionnaire Flows](#journey-11-questionnaire-flows)
- [Journey 12: Invitation & Token Flows](#journey-12-invitation--token-flows)
- [Journey 13: Blacklist, Whitelist & Moderation](#journey-13-blacklist-whitelist--moderation)
- [Journey 14: Potluck Coordination](#journey-14-potluck-coordination)
- [Journey 15: Notifications & Communication](#journey-15-notifications--communication)
- [Journey 16: Billing, Payments & VAT](#journey-16-billing-payments--vat)
- [Journey 17: Account Lifecycle (Security, GDPR, Deletion)](#journey-17-account-lifecycle-security-gdpr-deletion)
- [Journey 18: Event Series, Recurring Events & Following](#journey-18-event-series-recurring-events--following)
- [Journey 19: Venue & Seating](#journey-19-venue--seating)
- [Journey 20: Discount Codes](#journey-20-discount-codes)
- [Journey 21: Referral Program](#journey-21-referral-program)
- [Journey 22: Attendee Invoicing](#journey-22-attendee-invoicing)
- [Journey 23: Membership Subscriptions](#journey-23-membership-subscriptions)
- [Journey 24: Polls](#journey-24-polls)
- [Journey 25: Revenue & VAT Reporting](#journey-25-revenue--vat-reporting)
- [Journey 26: Series Passes (Season Tickets)](#journey-26-series-passes-season-tickets)
- [Journey 27: Membership Applications (Join Eligibility & Apply)](#journey-27-membership-applications-join-eligibility--apply)
- [Journey 28: Third-Party Apps (OAuth 2.1 / OpenID Connect)](#journey-28-third-party-apps-oauth-21--openid-connect)
- [Journey 29: EU Country Compliance](#journey-29-eu-country-compliance)
- [Cross-Cutting Concerns](#cross-cutting-concerns)
- [Gap-Fill Interview Questions](#gap-fill-interview-questions)

---

## Platform Overview

Revel is a privacy-focused, community-first event management and ticketing platform. It serves organizers who run community events — from queer meetups and kink parties to tech conferences and potluck dinners.

**Core differentiators** (inferred — to be validated):
- Privacy-first: no tracking, minimal data collection, GDPR-native
- Self-hostable: organizations own their data and infrastructure; single-org instances run without ClamAV, Telegram, or the full geo dataset, tailored via feature flags
- Questionnaire-based access control: events can screen attendees via questionnaires
- Flexible attendance models: free RSVP, ticketed (fixed, PWYC, offline, at-the-door), invitation-only, members only
- Recurring events: first-class recurring series with rolling-window materialization (each occurrence is a real, independent event)
- Community features: potluck coordination, dietary tracking, membership tiers, recurring membership subscriptions, organization-managed polls
- Blacklist/whitelist system with fuzzy name matching for safer spaces
- Organizer financial tooling: VAT-precise revenue reporting, attendee invoicing, referral payouts
- Multi-channel notifications: in-app, email, Telegram (immediate transactional emails + grouped digests)
- Internationalized: English, German, Italian, French

---

## Personas

| Persona | Description | Auth State |
|---------|-------------|------------|
| **Guest** | Anonymous visitor browsing events/orgs | Not logged in |
| **New User** | Just registered, verifying email | Partially authenticated |
| **Authenticated User** | Logged in, no org affiliation | Fully authenticated |
| **Organization Member** | Member of one or more orgs (ACTIVE/PAUSED status, optional tier) | Fully authenticated |
| **Event Attendee** | Has RSVP'd YES or holds an active ticket | Fully authenticated |
| **Guest Attendee** | Attends event without account (guest checkout / guest RSVP) | Not logged in |
| **Organization Owner** | Created the org, has all permissions implicitly | Fully authenticated |
| **Organization Staff** | Assigned staff role with granular JSON-based permissions | Fully authenticated |
| **Waitlisted User** | Joined waitlist for a full event; may hold a time-limited waitlist offer | Fully authenticated |
| **Referrer** | Has a referral code and earns payouts from referred users' ticket purchases | Fully authenticated |
| **Subscriber** | Member with an active recurring membership subscription (ONLINE/Stripe self-service or OFFLINE/staff-managed) tied to a plan/tier | Fully authenticated |
| **App Developer** | Registers third-party apps (scripts, integrations, MCP hosts) that call the API on other users' behalf | Fully authenticated, verified email |
| **Connected App** | A third-party client acting for a user with a scoped app token — not a person, but every organizer and dashboard journey must behave correctly for it | App token (OAuth) |

---

## Journey 1: Guest / Anonymous User

### 1.1 Browse Public Events
- Land on `/events`
- See list/calendar toggle view
- Filter by: category, date range, price type, location
- Sort by distance (if location shared)
- Paginate through results
- Click event → navigate to `/events/[org_slug]/[event_slug]`

### 1.2 View Event Details (Public Event)
- See: cover art, name, dates, location (address visibility rules apply), organizer info
- See: description, ticket tiers (public tiers only), attendee count
- See: resources (PUBLIC visibility only)
- See: potluck items (if potluck_open and event is public)
- See: announcements (if any public ones exist)
- Do NOT see: full attendee list (requires auth), private resources, member-only tiers
- CTA: "Log in to RSVP" or "Log in to buy tickets" or "Register"

### 1.3 Browse Organizations
- Navigate to `/organizations`
- See public organizations with search/filter
- Click org → `/org/[slug]`
- See: org profile, public events, public resources, social links

### 1.4 View Event Series
- Navigate to `/events/[org_slug]/series/[series_slug]`
- See series info + list of events in the series

### 1.5 Preview Invitation Token
- Visit `/join/event/[token_id]` or `/join/org/[token_id]`
- See what the token grants (staff, member, attendee, etc.)
- See token expiration and usage limits
- CTA: "Log in to claim" or "Register to claim"

### 1.6 Legal Pages
- Visit `/legal/privacy` and `/legal/terms`
- Content is localized (en/de/it)

### 1.7 Marketing Pages
- Visit various marketing pages (`/community-first-event-platform`, etc.)
- Localized variants exist for de/it/fr

### 1.8 Contact an Organization
- Org has `contact_method` set to `email` or `form` (with a verified contact email)
- `none` → no contact UI shown; `email` → org's verified address is exposed on the public org schema
- Submit a message via the public contact form (`POST /organizations/{slug}/contact`)
  - Requires a verified-email account; throttled
  - Delivered as a single transactional email to the org's mailbox (`Reply-To: <sender>`)
  - Org staff with `edit_organization` also receive an in-platform `ORG_CONTACT_MESSAGE_RECEIVED` notification

### 1.9 Feature-Flag-Aware UI
- `GET /version` (anonymous) returns a `features` object: `organization_creation`, `telegram`, `llm_evaluation`, `referral_applications` (the last one comes from `SiteSettings`, not an env setting), `oauth_provider` (gates the consent page, Connected apps and Developer apps — see [Journey 28](#journey-28-third-party-apps-oauth-21--openid-connect))
- Frontend hides gated UI (e.g. Google SSO button, "Create organization" CTA, Telegram linking) instead of letting users hit a 403/404

---

## Journey 2: New User Registration & Onboarding

### 2.1 Email Registration
- Navigate to `/register`
- Fill: email, password (8+ chars, uppercase, lowercase, number, special char)
- Accept terms of service
- Submit → redirected to `/register/check-email`
- Receive verification email
- Click verification link → account verified → auto-login → redirected to dashboard
- Registering from a deep page (e.g. OAuth consent, event invite, gated tier) can send an optional relative `return_url`; the verification link then carries it as `returnUrl` so the user lands back where they started. Absolute or protocol-relative URLs are rejected. The `check-email` resend action accepts the same `return_url`, so a re-sent link keeps the destination

### 2.2 Google SSO Registration
- Navigate to `/login`
- Click "Sign in with Google"
- Complete Google OAuth flow
- If new user: account created automatically from Google profile (name, picture, locale)
- If existing user: linked/logged in
- Redirected to dashboard

### 2.3 Registration with Pending Invitation
- User received invitation email for an event/org before registering
- Register → verify email → pending invitations auto-linked
- PendingEventInvitation → converted to EventInvitation
- Redirected to dashboard showing pending invitations

### 2.4 Guest-to-User Upgrade
- A guest account (created via guest checkout) exists with the email
- User registers with same email → activation link sent
- On verification, guest account upgraded to full user
- Previous guest tickets/RSVPs preserved
- If the email holds an approved referral invite, the upgrade also enrolls them (see [21.10](#2110-enrollment))

### 2.5 Registration via Referral Invite Link
- Invitee opens `/register?referral_invite=<application id>` from the invite email
- Frontend calls `GET /referral/invitations/{id}` → `{email, code}` for an approved, not-yet-enrolled invite (404 otherwise); prefills and locks the email, shows an "invited to the referral program" banner
- Registration itself is unchanged; the id is not sent back — enrollment is by email match at account creation (any path: email, SSO), see [21.10](#2110-enrollment)

### 2.6 Registration Blocked by Global Ban
- Email or domain is globally banned
- Registration fails with appropriate error message

---

## Journey 3: Authenticated User (No Organization)

### 3.1 Dashboard
- Navigate to `/dashboard`
- See: personalized greeting, quick actions (create event, create org)
- See: empty state for events/invitations (if no activity yet)
- Filter events by: owner, staff, member, RSVP, ticketed, invited, subscribed, **bookmarked**
- Bookmarked **unlisted** events surface in the `bookmarked` facet even though they stay hidden from discovery
- Dashboard RSVP list (`GET /api/dashboard/rsvps`) accepts **multiple statuses** at once (`?status=yes&status=maybe` → union) — lets the UI count Going + Maybe while excluding declined; no `status` param returns all (upcoming only by default)

### 3.2 Profile Management
- Navigate to `/account/profile`
- Edit: first name, last name, preferred name, pronouns
- Edit: language preference (en/de/it/fr)
- Edit: bio (Markdown)
- Upload/change profile picture
- View email and verification status
- Resend verification email (with cooldown)

### 3.3 Dietary Preferences
- On profile page or dedicated section
- Add dietary preferences (vegetarian, vegan, etc.)
- Add dietary restrictions (allergies, intolerances, dislikes) linked to specific food items
- Mark as public or private
- Add notes to restrictions

### 3.4 Notification Preferences
- Navigate to `/account/notifications`
- Toggle notification types on/off
- Configure channels (in-app, email, Telegram)
- Set digest frequency (immediate, hourly, daily, weekly)
- Set digest send time
- Mandatory mail (see [15.1](#151-notification-channels)) keeps arriving whatever is toggled here
- **Turning email back on restores delivery**: `POST /notification-preferences/enable-channel/email` re-adds email globally *and* to per-type overrides whose default includes it; saving the settings page sends only changed fields, so stale per-type pins are never re-sent. Pins left by the old unsubscribe page were migrated away
- See also [15.3](#153-notification-preferences) (organization mutes) and [15.9](#159-suppressed-email-address) (suppressed-address banner)

### 3.5 Security Settings
- Navigate to `/account/security`
- Set up 2FA (TOTP): scan QR code, verify with code
- Disable 2FA (requires TOTP verification)
- Change password

### 3.6 Connect Telegram
- On profile page
- Connect Telegram account via OTP
- Receive notifications via Telegram bot
- Disconnect Telegram

### 3.7 Billing Profile (for Referral Payouts)
- Navigate to `/account/settings` (Billing section)
- Set: billing name, billing address, billing email
- Set VAT ID (VIES-validated for EU) — required for self-billing invoices
- Agree to self-billing terms (required before payouts are processed)
- Connect Stripe account for receiving referral payouts

### 3.8 Create Organization
- Navigate to `/create-org`
- Fill: name, contact email, city, address, description
- Submit → organization created, user is owner
- Redirected to org admin dashboard

### 3.9 Follow Organization
- Visit org public page
- Click "Follow" button
- Configure: notify on new events, notify on announcements
  - "Notify on announcements" is the **per-organization announcement mute** ([15.3](#153-notification-preferences)): turning it off mutes the org's announcements on every channel; following again with the default (on) **never un-mutes** an existing mute
- View followed orgs in `/dashboard/following`

### 3.10 Request Organization Membership
- Visit org public page (org must accept_membership_requests)
- Click "Request Membership"
- Submit optional message
- Wait for approval → notification when approved/rejected
- The structured, tier-aware application flow (eligibility preview, questionnaire gating, polling) lives in [Journey 27](#journey-27-membership-applications-join-eligibility--apply)

### 3.11 Bookmark Events
- Click the bookmark icon on an event (list or detail)
- `POST /api/events/{event_id}/bookmark` → `201` for a new bookmark, `200` if it already existed
- `is_bookmarked` reflected on event list/detail responses
- Unbookmark (`DELETE`) is idempotent and works even for events you can no longer see
- Bookmarks are private — they do not sign you up or affect eligibility
- Find bookmarked events via the `bookmarked` facet on `/dashboard/events`

### 3.12 View Memberships & Subscriptions
- `GET /me/memberships` — unified, paginated list of every org membership for the user, inlining the most recent non-terminal subscription per org when one exists
- See [Journey 23: Membership Subscriptions](#journey-23-membership-subscriptions) for the subscriber flow

---

## Journey 4: Organization Member

### 4.1 Become a Member
Multiple paths:
- **Membership request approved** by staff/owner
- **Claim organization token** (invitation link) that grants_membership
- **Direct addition** by owner/staff

### 4.2 Member-Specific Access
- See member-only events (EventType.MEMBERS_ONLY)
- See member-only ticket tiers (visibility: MEMBERS_ONLY)
- See member-only resources (visibility: MEMBERS_ONLY)
- Bypass fuzzy blacklist matching (trusted as active member)
- May be exempt from questionnaires (if members_exempt=True on questionnaire)
- Access events in series if series-level questionnaire already passed

### 4.3 Membership Tier Benefits
- Member may have an assigned MembershipTier
- Certain ticket tiers restricted to specific membership tiers
- Announcements can target specific tiers
- Tier assignment set by staff on approval or later
- A tier can be backed by a recurring **membership subscription** (ONLINE/Stripe or OFFLINE/staff-managed) — see [Journey 23](#journey-23-membership-subscriptions)

### 4.4 Membership Status Changes
- ACTIVE → PAUSED (by staff): limited access
- ACTIVE → BANNED (via blacklist): full block
- ACTIVE → CANCELLED: removed from org
- PAUSED → ACTIVE: restored by staff

---

## Journey 5: Event Attendee (RSVP Flow)

**Precondition**: Event has `requires_ticket=False`.

### 5.1 Discover & View Event
- Find event via browse, search, invitation, or direct link
- View event details page

### 5.2 Check Eligibility (Implicit)
The backend eligibility pipeline runs automatically to decide whether and how the user can respond to the event.

For the authoritative list of gates and their evaluation order, see:
`docs/architecture/eligibility-pipeline.md`
User sees one of:
- "RSVP" buttons (YES / MAYBE / NO)
- "Complete questionnaire first" prompt
- "Request invitation" button (for invitation-required events)
- "Join waitlist" button (if at capacity and waitlist_open)
- Error explaining why they can't attend

`EventUserEligibility` carries a stable, machine-readable `reason_code` (`ReasonCode` enum) alongside the human-readable `reason` string — clients should branch on `reason_code`, not on localized prose.

### 5.3 RSVP
- Click YES → RSVP confirmed, attendee_count incremented
- Click MAYBE → recorded but doesn't count toward capacity
- Click NO → recorded, frees spot if was YES
- Already RSVP'd YES? Can always change to MAYBE/NO (even if eligibility changed — prevents trapping)
- When the event has `accept_rsvp_notes` enabled, the RSVP dialog offers a clearly-marked optional note (max 500 chars); each new RSVP submission overrides the stored note (submitting without a note clears it); sending a note when the event doesn't accept notes → 400. The current note is returned by `GET /events/{id}/my-status` (`rsvp.note`) so the form can prefill.

### 5.4 View Attendee Experience
After RSVP YES:
- See full event address (if address_visibility allows)
- See attendee list (based on AttendeeVisibilityFlag settings)
- See attendee-only resources
- See dietary summary and pronoun distribution (if `visibility_settings.show_pronoun_distribution` enabled)
- Access potluck coordination (if enabled)
- Receive event announcements

### 5.5 Join Waitlist
If event at capacity and waitlist_open:
- Click "Join Waitlist"
- Receive notification when spot opens
- Then complete RSVP flow

### 5.6 Leave Waitlist
- Click "Leave Waitlist"
- Removed from waitlist

### 5.7 Receive a Waitlist Offer (Advanced Waitlist)
When the event opts in via `waitlist_time_window`:
- Capacity opening triggers a **batch** of offers (FIFO or lottery, per `waitlist_lottery_mode`), sized by `waitlist_batch_size`
- The offered spot is **reserved** for the duration of the window — non-waitlist users can't take it
- User receives an offer notification with an expiry deadline (`WaitlistOffer`)
- Accept before expiry → proceed with RSVP/ticket flow
- Let it expire → spot released to the next batch; the user stays eligible for future batches
- `waitlist_cutoff_date` / `waitlist_time_window` stop new offers close to the event

---

## Journey 6: Event Attendee (Ticket Flow)

**Precondition**: Event has `requires_ticket=True`.

### 6.1 View Ticket Tiers
- See available tiers (filtered by visibility and user role)
- Each tier shows: name, price, description, availability, sales window
- Tiers sorted by display_order
- Member-restricted tiers only visible to matching members
- Staff-only tiers visible only to staff
- Invitation-linked tiers: when `restrict_visibility_to_linked_invitations=True`, only users whose invitation links to that tier can see it
- Invitation-linked purchase: when `restrict_purchase_to_linked_invitations=True`, only users whose invitation links to that tier can buy

### 6.2 Purchase — Free Tier
- Select tier → ticket created immediately with status ACTIVE
- Receive ticket confirmation notification
- Ticket appears in `/dashboard/tickets`

### 6.3 Purchase — Fixed Price (Online/Stripe)
- Select tier → Stripe checkout session created
- Redirected to Stripe payment page
- Complete payment → webhook fires → ticket PENDING → ACTIVE
- Receive confirmation notification
- Can apply discount code at checkout
- EU country rules: may be refused with 422 where the event is held (online payment in Italy) — see [Journey 29](#journey-29-eu-country-compliance)

### 6.4 Purchase — Fixed Price (Offline)
- Select tier → ticket created with status PENDING
- See manual payment instructions from tier
- Staff confirms payment → ticket PENDING → ACTIVE
- Receive confirmation notification

### 6.5 Purchase — At-The-Door
- Select tier → ticket created with status ACTIVE immediately
- Represents commitment to attend and pay at door
- Counts toward attendee_count

### 6.6 Purchase — Pay What You Can (PWYC)
- Select tier → choose amount (between pwyc_min and pwyc_max)
- Payment method determines flow (same as fixed price variants)
- Admin can override PWYC bounds

### 6.7 Seat Selection
Depends on the tier's `seat_assignment_mode`:
- **NONE**: No seat assigned — general admission (optionally capped by a standing sector's hard capacity)
- **BEST_AVAILABLE**: Server assigns the best adjacent block from the tier's sector, narrowed to the zone (`price_category_id`) the request names, on purchase
- **USER_CHOICE**: Buyer picks seats from the interactive seat map, backed by 10-minute TTL holds

See [Journey 19: Venue & Seating](#journey-19-venue--seating) for the full chart / availability / hold / best-available flow. (The old `RANDOM` mode has been removed.)

### 6.8 Batch Purchase
- Can purchase multiple tickets at once (up to max_tickets_per_user)
- Per-user limits checked at both tier and event level
- Capacity checked atomically with row locking

### 6.9 Ticket Management
- View tickets in `/dashboard/tickets`
- Filter by status (active, pending, checked_in, cancelled)
- Download ticket as PDF
- Add ticket to Apple Wallet (.pkpass)
- View ticket QR code for check-in
- PDF and wallet passes carry the EU fiscal lines (organizer, VAT ID, ticket number, issue time, price or "Free", "not a tax invoice" notice) — see [29.6](#296-ticket-content-event-attendee)

### 6.10 Check-In
- Arrive at event
- Staff scans QR code or searches by name
- The check-in code is a string: a plain ticket UUID **or** a `series:<uuid>` series-pass QR, resolved to that event's pass ticket (see [Journey 26](#journey-26-series-passes-season-tickets))
- Ticket status: ACTIVE → CHECKED_IN
- For PWYC offline tickets: price_paid recorded at check-in
- The scan / search response (`CheckInResponseSchema`) carries the resolved `seat` (label, row, number, accessibility flags) and `sector_name`, so door staff can direct the attendee (e.g. "Stalls, Row C seat 12")
- Check-in window enforced (check_in_starts_at to check_in_ends_at)

### 6.11 Apply Discount Code
- Enter discount code during checkout
- Code validated: active, within dates, not exceeded max_uses, applicable to tier/event
- Discount applied: percentage or fixed amount off

### 6.12 Cancel Ticket & Refund (Self-Service)
Opt-in per tier via `allow_user_cancellation`, `cancellation_deadline_minutes`, and `refund_policy` (the hour fields `cancellation_deadline_hours` and `hours_before_event` are deprecated, kept in sync, and lose to the minute fields when both are sent):
- Buyers see the cancellation terms **before purchase** — `TicketTierSchema` exposes `allow_user_cancellation`, `cancellation_deadline_minutes`, and `refund_policy` (tiered % by `minutes_before_event` + flat fee)
- The active policy is snapshotted onto the ticket at purchase time (`refund_policy_snapshot`), so later policy changes never retroactively affect issued tickets
- **Preview**: `GET /events/tickets/{id}/cancellation-preview` returns the policy windows + a live refund quote for this ticket
- **Cancel**: `POST /events/tickets/{id}/cancel` works for free, offline, at-the-door, and online (Stripe) tickets
  - Online tickets trigger a Stripe refund (per-`Payment`, partial-amount aware)
  - Blocked cases return `409 CancellationBlockedErrorSchema` with a stable `code` (already cancelled, checked-in, event started, past deadline, part of a series pass, etc.)
- Cancelling an already-cancelled ticket returns **409**
- Receive a `TICKET_CANCELLED` / `TICKET_REFUNDED` notification (immediate transactional email); copy branches on `cancellation_source` (user-initiated / organizer / stripe_dashboard)
- Refund notifications report the actual `refund_amount` (partial-refund accurate), not the full ticket price

---

## Journey 7: Guest Attendee (No Account)

**Precondition**: Event has `can_attend_without_login=True`.

### 7.1 Guest RSVP
- View public event
- Click "RSVP as Guest"
- Provide: name, email
- Email with a confirmation link; the RSVP is recorded when the guest opens it
- Guest RevelUser created (guest=True); a refused request creates nothing
- An event that needs a ticket refuses the request at once
- Already said yes? Can always change to maybe/no, as in [5.3](#53-rsvp)
  - The answer to a no/maybe request does not depend on what the address answered before; when the rules refuse it, only a guest who said yes gets the email
- Accepts the same optional note as a registered RSVP; it is applied when the RSVP is confirmed via the email link (dropped silently if the organizer disabled notes in the meantime)

### 7.2 Guest Ticket Checkout
- View public event with ticket tiers
- Click "Buy as Guest"
- Provide: name, email
- Follow payment flow for tier type
- Guest RevelUser created with ticket; a refused checkout creates nothing
- Free, offline and at-the-door tickets: email with a confirmation link
  - A sold-out tier, a cart over the per-person limit or a taken seat is refused before the email
  - The confirmation checks again and also counts the tickets the guest already holds and the earlier uses of a discount code
- EU country rules: may be refused with 422 where the event is held (online payment in Italy) — see [Journey 29](#journey-29-eu-country-compliance)

### 7.3 Guest-to-User Conversion
- Guest later registers with same email
- Account upgraded, all guest activity preserved
- Full dashboard access to previous tickets/RSVPs

### 7.4 Guest Seated Checkout
- A guest can hold seats **before** identifying themselves: the first anonymous hold mints a server-signed `revel_guest_hold` cookie (httpOnly, `SameSite=Lax`, 24h) — guest hold identities are never client-minted
- The guest picks seats (USER_CHOICE) or requests a best-available block, exactly as a logged-in user does (see [Journey 19](#journey-19-venue--seating))
- On "Buy as Guest", the held seats are **carried into checkout**: the guest-session cookie is the hold identity, so the buyer's own live holds are consumed rather than treated as foreign conflicts
- A best-available guest checkout may pass `accessible_required`; that flag and the guest-hold session are bound into the signed email-confirm token, so accessible-pool assignment happens at confirm time even on another device (see [Journey 19.6](#196-guest-best-available--holds))
- Everything else follows the guest ticket checkout flow (see [Journey 7.2](#72-guest-ticket-checkout))

---

## Journey 8: Organization Owner

### 8.1 Create Organization
- Navigate to `/create-org`
- Fill required fields (name, contact email, city)
- Auto-become owner with all permissions
- Contact email auto-verified if matches user's verified email
- Name is rejected if it slugifies to a **reserved slug token** — a hardcoded platform set (`admin`, `api`, `www`, `revel`, …) plus a DB-managed `ReservedSlugToken` soft list (`demo`, `test`, …); message localized in en/de/it
- On single-org / self-hosted instances, `FEATURE_ORGANIZATION_CREATION=off` returns `403` for non-staff (staff/superusers bypass)

### 8.2 Organization Settings
- Navigate to `/org/[slug]/admin/settings`
- Edit: name, description, contact email, address, social links
- Upload: logo, cover art
- Set visibility: PUBLIC, UNLISTED, PRIVATE, MEMBERS_ONLY
- Toggle: accept_membership_requests
- Set `contact_method`: `none` / `email` / `form` (both `email` and `form` require a verified `contact_email`)
  - Changing `contact_email` to a new (unverified) address auto-forces `contact_method=none`
- Set `revenue_report_cadence`: `NONE` / `QUARTERLY` / `MONTHLY` (**owner-only** — non-owners get a `403`; see [Journey 25](#journey-25-revenue--vat-reporting))
- Set membership-subscription policy: `membership_grace_period_days` (default 7), `membership_subscription_revival_window_days` (default 30; 0 disables revival), `membership_refund_policy`

### 8.3 Stripe Connect Setup
- Navigate to billing settings
- Click "Connect Stripe"
- Complete Stripe Connect onboarding
- Verify account connection
- Required for online payment ticket tiers

### 8.4 VAT & Billing Configuration
- Set VAT ID (VIES-validated for EU)
- Set billing name (legal entity name for invoices; auto-populated from VIES if available, falls back to org name)
- Configure billing address and email
- Set VAT rate
- View platform fee invoices
- Access live financials and downloadable revenue & VAT reports (see [Journey 25](#journey-25-revenue--vat-reporting))
- See the country card (`compliance` object) — see [29.1](#291-organization-country-card-organization-owner)

### 8.5 Staff Management
- Navigate to `/org/[slug]/admin/members` → Staff tab
- Promote member to staff
- Assign granular permissions per staff member:
  - view_organization_details, create/edit/delete_event
  - create/edit/delete_event_series
  - open_event, close_event
  - manage_tickets, check_in_attendees
  - manage_event, invite_to_event
  - edit_organization, manage_members
  - manage_potluck
  - create/edit/delete/evaluate_questionnaire
  - manage_polls
  - manage_subscriptions
  - send_announcements
- Set per-event permission overrides
- Remove staff
- Sales-specific permissions are also configurable from the admin panel

### 8.6 Member Management
- View members list with search/pagination
- Change member status (ACTIVE/PAUSED/CANCELLED/BANNED)
- Assign/change membership tier
- Remove member
- Approve/reject membership requests with tier assignment

### 8.7 Membership Tiers
- Create/edit/delete tiers
- Reorder tiers (display_order)
- Tiers used for: ticket tier restrictions, announcement targeting, token assignments

### 8.8 Organization Tokens (Invitation Links)
- Create shareable token links
- Configure: grants_membership, grants_staff_status, membership_tier
- Set: max_uses, expiration
- Share link → anyone with link can claim
- View token usage
- First-party only: a connected app cannot create, list or edit these links whatever scopes it holds, because a link can grant staff status ([Journey 28.6](#286-what-an-app-can-never-do))

### 8.9 Blacklist Management
- Navigate to `/org/[slug]/admin/blacklist`
- Add entry by: email, name, phone, telegram username, or link to existing user
- Entries with user FK: hard block (no recourse)
- Entries with name only: fuzzy block (85% match threshold)
- Consequence: removes from staff, bans membership, blocks event access
- Cannot blacklist self (owner safeguard)

### 8.10 Venue Management
- Navigate to `/org/[slug]/admin/venues`
- Create venues with: name, address, city, capacity, description
- Create sectors within venues: name, **kind** (`seated` / `standing`), capacity (hard limit for standing/GA), shape (polygon for visual map)
- Create seats within sectors: label, row/number, position, accessibility flags
- Bulk create / update / delete seats (the seat grid editor)
- Define venue-scoped **price categories** (name + hex color) painted onto seats
- Link venues and sectors to events and ticket tiers, and price the painted categories on each tier
- Full enterprise seating setup + per-mode tier configuration is detailed in [Journey 19: Venue & Seating](#journey-19-venue--seating)

### 8.11 Resource Management
- Create resources: files, links, or text content
- Set visibility: PUBLIC, UNLISTED, PRIVATE, MEMBERS_ONLY, STAFF_ONLY, ATTENDEES_ONLY
- Attach to organization page, events, or event series

---

## Journey 9: Organization Staff

### 9.1 Access Based on Permissions
Staff see admin pages filtered by their permission set:
- With `create_event`: can create new events
- With `manage_tickets`: can manage ticket tiers and tickets
- With `check_in_attendees`: can use check-in interface
- With `manage_members`: can manage members, approve requests
- With `evaluate_questionnaire`: can review questionnaire submissions
- With `send_announcements`: can create and send announcements
- Per-event overrides: permissions can be granted/revoked for specific events

### 9.2 Event Management (with appropriate permissions)
Same as owner event management but filtered by permissions.

---

## Journey 10: Event Administration

### 10.1 Create Event
- Navigate to `/org/[slug]/admin/events/new`
- Fill: name, slug, description, dates (start/end), location
- Configure:
  - Event type: PUBLIC, UNLISTED, PRIVATE, MEMBERS_ONLY
  - Status: starts as DRAFT
  - Requires ticket: yes/no
  - Requires full profile: yes/no
  - Can attend without login: yes/no (enables guest flows)
  - Accept invitation requests: yes/no
  - Apply before deadline
  - RSVP before deadline
  - Max attendees
  - Max tickets per user
  - Waitlist open: yes/no (+ advanced waitlist window/batch/lottery/cutoff config — see [Journey 5.7](#57-receive-a-waitlist-offer-advanced-waitlist))
  - Potluck open: yes/no
  - Open-ended: `is_open_ended` — mark an event with no fixed end. `end` is still set (defaults to start + 24h) and used internally for ICS/Wallet/upcoming gates; the flag is a display signal (render "Ongoing", hide the end time)
  - Address visibility rules
  - Check-in window (starts_at, ends_at)
  - Invitation message (default message for invitations)
- Link to: venue, event series
- Upload: logo, cover art
- Add tags
- Authoring also exposes: resolved IANA `timezone` (UTC fallback) on list/detail; event `schedule` / timeline (see [10.14](#1014-event-schedule--timeline))

### 10.2 Event Lifecycle
```
DRAFT → OPEN → CLOSED
  ↓              ↓
  └→ CANCELLED ←─┘
```
- **DRAFT**: Only visible to staff/owner. Configure everything.
- **OPEN**: Visible per event_type rules. Accepts RSVPs/tickets.
- **CLOSED**: No new RSVPs/tickets. Event still visible.
- **CANCELLED**: Event cancelled. Notifications sent.
- **Cancellation reason** (optional, ≤1000 chars): accepted on `POST /actions/update-status/{status}` only when transitioning to `cancelled`; auto-cleared on un-cancel. Included in the `EVENT_CANCELLED` notification and returned on event list/detail — but readable only by **attendees** (ticket holders, confirmed YES RSVPs, staff/owners); merely-invited or anonymous users receive `null`.

### 10.3 Edit Event
- All fields editable while in DRAFT
- Limited fields editable when OPEN/CLOSED (to be clarified)
- Update slug separately (PATCH)
- Duplicate event (copies settings with new name/dates)

### 10.4 Ticket Tier Management
- Create tiers with: name, price, description, payment method
- Configure:
  - Visibility: PUBLIC, PRIVATE, MEMBERS_ONLY, STAFF_ONLY
  - Purchasable by: PUBLIC, MEMBERS, INVITED, INVITED_AND_MEMBERS
  - Payment method: ONLINE, OFFLINE, AT_THE_DOOR, FREE
  - Price type: FIXED or PWYC (with min/max)
  - Sales window (start/end dates)
  - Total quantity (capacity)
  - Max tickets per user
  - Restricted to specific membership tiers
  - Restrict visibility to invitation-linked tiers (`restrict_visibility_to_linked_invitations`)
  - Restrict purchase to invitation-linked tiers (`restrict_purchase_to_linked_invitations`)
  - Linked venue / sector, plus the `category_prices` zone price map
  - Seat assignment mode: NONE, USER_CHOICE, BEST_AVAILABLE — validated per mode: both seated modes require a seated sector, NONE requires neither; pricing is the `category_prices` zone map in both (see [Journey 19.3](#193-tier-seating-configuration-organizer))
  - VAT rate
- Reorder tiers (display_order)
- Payment methods allowed for the event's country come from `event.compliance` (card payment disabled for events in Italy) — see [29.3](#293-ticket-tier-editor-in-italy-organization-owner)

### 10.5 Manage Tickets
- View all tickets with status, search, filters; list is **sortable**
- Each ticket row shows the **discount code** applied (if any)
- Create tickets manually (on behalf of users)
- Update ticket status
- Bulk update tickets
- Check in tickets (mark CHECKED_IN)
- Cancel / mark-refunded tickets — admin actions record `cancelled_at`, `cancelled_by`, `cancellation_source=ORGANIZER`, optional reason, and (on refund) `refund_amount` / `refund_status` / `refunded_at`
- View payment details
- **Box-office seat control** (with `manage_tickets`): bulk-hold/kill individual seats with a reason or release them; **door-sell / comp** a ticket straight onto a seat; and **reseat** a ticket within its price category — all for this event, see [Journey 19.7](#197-box-office-seat-control-event-admin)

### 10.6 Manage RSVPs
- View all RSVPs with status
- Create RSVP on behalf of user
- Update RSVP status
- Search and filter (status filter accepts multiple values — `?status=yes&status=maybe`)
- Staff see attendee notes in the RSVP list/detail (`note` on `RSVPDetailSchema`) and receive them in RSVP confirmation/update notifications; note changes alone trigger an update notification
- Admins can record a note on behalf of a user regardless of the event's `accept_rsvp_notes` setting

### 10.7 Manage Invitations
- Create direct invitations (to registered users)
- Create pending invitations (to unregistered emails)
- Configure waivers per invitation:
  - waives_questionnaire
  - waives_purchase
  - overrides_max_attendees
  - waives_membership_required
  - waives_rsvp_deadline
  - waives_apply_deadline
- Link specific ticket tiers to invitation (for tier-restricted visibility/purchase)
- Set custom message (defaults to event's invitation_message)
- View sent invitations and pending invitations
- Delete invitations
- **Daily cap on invitations to people without an account**: see [12.2](#122-pending-event-invitation-unregistered-email)

### 10.8 Manage Invitation Requests
- View pending requests from users
- Approve (optionally assign tier) → creates EventInvitation
- Reject → sends notification

### 10.9 Event Tokens (Shareable Links)
- Create tokens that grant invitation to event
- Configure: ticket_tier, invitation_payload (waivers), max_uses, expiration
- Share link → claimable by anyone

### 10.10 Manage Waitlist
- View waitlist entries
- Remove users from waitlist
- Waitlist auto-processed when capacity increases or cancellations occur
- **Advanced waitlist offers** (when `waitlist_time_window` configured): batched, time-limited offers (FIFO or lottery), reserved spots during the window
  - Admin offer-management endpoints: manually create / reactivate / revoke offers; `WaitlistOfferSchema.user` is a nested `MinimalRevelUserSchema` (no follow-up lookup)
  - Manual create / reactivate accept a payload `expires_at` even when no global window is set; they only 400 when neither event nor payload defines an expiry
  - Revoked offers are excluded from auto-reoffering (soft-skip until reactivated); expired users stay eligible for future batches

### 10.11 Announcements
- Create draft announcement
- Target: event attendees, all members, specific tiers, staff only
- Preview recipient count before sending
- Send → notification dispatched to all targets
- Past visibility flag: controls if announcement visible after event
- **Schedule** a send for a future absolute time, or relative to event start/end (auto-shifts when the event moves) — adds a `SCHEDULED` status with `/schedule` and `/unschedule` endpoints; delivered by a background sweep
- **Resend to new sign-ups**: re-deliver an event announcement to attendees who join after the first send, until the event ends, without double-notifying
- Public announcement schema carries an `audience` descriptor

### 10.12 Event Resources
- Attach files, links, or text to event
- Set per-resource visibility

### 10.13 View Event Statistics
- Attendee count
- Dietary summary (aggregated restrictions/preferences)
- Pronoun distribution (gated by `visibility_settings.show_pronoun_distribution` AND `show_attendee_count`; non-privileged viewers get a `200` with an empty distribution and null totals when either is off, rather than a `403`)
- Ticket sales by tier

### 10.14 Event Schedule / Timeline
- Author an ordered list of display-only sessions via `PUT /event-admin/{event_id}/schedule`
- Each session: title, markdown description, relative start offset, optional duration/location, `is_required` badge
- Exposed on the public event detail; copied verbatim on event duplication and recurring-series materialization

### 10.15 Event Revenue (per event)
- `GET /event-admin/{event_id}/revenue` returns `EventFinancialsSchema`: `sold_count` (incl. later refunded/cancelled), `refunds`, `refunded_count`, and VAT detail (`net_taxable`, `vat`, `rate_buckets`)
- Tracks both online (Stripe) and offline/at-the-door ticket refunds
- Org-wide financials live in [Journey 25](#journey-25-revenue--vat-reporting)

---

## Journey 11: Questionnaire Flows

### 11.1 Create Questionnaire (Organizer)
- Navigate to `/org/[slug]/admin/questionnaires/new`
- Configure:
  - Name, description
  - Type: ADMISSION, MEMBERSHIP, FEEDBACK, GENERIC
  - Evaluation mode: AUTOMATIC, MANUAL, HYBRID
  - LLM backend: MOCK, SANITIZING, SENTINEL
  - LLM guidelines (instructions for AI evaluator)
  - Min passing score (0-100)
  - Shuffle questions/sections
  - Can retake after (duration)
  - Max attempts (0 = unlimited)
  - Members exempt: yes/no
  - Per event: yes/no (separate submission per event vs. reusable across events)
  - Requires evaluation: yes/no
  - Max submission age (duration — how long a passing submission remains valid)
- Add questions:
  - **Multiple Choice**: options, correct answers, scoring weight, shuffleable, allow multiple selection. Note: single-answer questions (`allow_multiple_answers=False`) can still have multiple options marked as correct — the guest selects one, and any correct option earns full points.
  - **Free Text**: max 1000 chars, evaluated by LLM
  - **File Upload**: mime type restrictions, max files, max size
- Questions support conditional branching (depends_on_option_id)
- Organize into sections (ordered)

### 11.2 Attach Questionnaire to Event
- From questionnaire admin: attach to specific events or event series
- Questionnaire appears in event eligibility pipeline

### 11.3 Fill Questionnaire (Attendee)
- Navigate to event page
- Eligibility check shows "Complete questionnaire" prompt
- Navigate to `/events/[org_slug]/[event_slug]/questionnaire/[id]`
- Answer all required questions
- Conditional questions appear/disappear based on selections
- Upload files if required (ClamAV scanned, unless `FEATURE_MALWARE_SCAN` is off)
- Question/section shuffling is **stable per viewer** across reloads (varies between users), not re-randomized on every load
- Submit
- Single-answer questions (`allow_multiple_answers=False`) reject submissions with more than one selected option — enforced at the service layer, closing an admission-gate bypass that `bulk_create` previously skipped

### 11.4 Automatic Evaluation
- Celery task picks up submission
- Multiple choice scored per-option: selecting a correct option awards `positive_weight`, selecting an incorrect option deducts `negative_weight`
- Free text evaluated by LLM (if configured)
- Score calculated, compared to min_score
- Result: APPROVED (score >= min_score) or REJECTED
- Notification sent to user
- If APPROVED: user can now proceed with RSVP/ticket

### 11.5 Manual/Hybrid Evaluation
- Submission goes to PENDING_REVIEW
- Organizer reviews in `/org/[slug]/admin/questionnaires/[id]/submissions/[submission_id]`
- See: all answers, AI evaluation (if hybrid), score
- Approve or reject with notes
- Notification sent to user

### 11.6 Retake Questionnaire
- `max_attempts` controls **whether** retakes are allowed (0 = unlimited)
- `can_retake_after` controls the **cooldown** between attempts (None or zero = immediate retake)
- User resubmits after cooldown elapses (if any)
- Previous submission replaced

### 11.7 Export Submissions
- Organizer exports all submissions (for offline review, record-keeping)
- Submissions expose `requires_evaluation` so the UI can distinguish auto-scored from review-pending

### 11.8 Duplicate Questionnaire
- `POST /api/questionnaires/{org_questionnaire_id}/duplicate` deep-copies sections, questions, options, and intra-questionnaire dependencies into a new **DRAFT** in the same org (requires `create_questionnaire`)
- Pass `copy_associations: true` to also link the copy to the template's events/series (unattached by default)
- Votes, submissions, answers, evaluations, and uploaded files are never copied

### 11.9 Access Control (Answer Key)
- `GET /api/questionnaires/{id}` and the list endpoint require **org admin** permission — the full answer key (`is_correct`, weights, `min_score`, `reviewer_notes`, `llm_guidelines`) is no longer readable by arbitrary authenticated users

---

## Journey 12: Invitation & Token Flows

### 12.1 Direct Event Invitation (Registered User)
- Organizer creates invitation for existing user (by email/user)
- User receives notification (in-app + email)
- Invitation carries waivers (skip questionnaire, override capacity, etc.)
- User views invitation in `/dashboard/invitations`
- User proceeds to RSVP/ticket (with waivers applied)

### 12.2 Pending Event Invitation (Unregistered Email)
- Organizer invites email that's not registered
- PendingEventInvitation created
- Email sent to invitee, from the organization's sender (`"<Org> via Revel"`), carrying a visible "stop these emails" link and one-click `List-Unsubscribe` ([15.8](#158-invitation-opt-out-no-account))
- When user registers with that email → PendingEventInvitation converted to EventInvitation
- Waivers preserved
- **Daily cap (#1035)**: an organization can create at most `PENDING_INVITATION_DAILY_CAP` new pending invitations (default **200**, `0` = unlimited) per **UTC calendar day**, summed across all its events. Member-register invitations (single, resend, bulk) to addresses without an account draw on the same counter; a resend counts. A single invite or resend is refused when the budget is used up; a bulk invite sends to every account holder plus addresses without an account up to the remaining budget, in register order, and the rest wait for a later run (a **400** only when nothing can be sent)
  - Only addresses that would create a **new** pending invitation count: registered users and addresses already pending for that event don't; duplicates in one request count once; opted-out/suppressed addresses **still count**
  - Deleting and re-creating a pending invitation still counts (the budget is never refunded)
  - Over the cap → **400** with a translated `detail` (how many more are allowed today, the limit, the reset at midnight UTC); **all-or-nothing**: nothing is created, neither pending nor direct invitations
  - More than **500** emails in one request → **422**
  - UI: the invite dialog keeps the entered addresses and shows the `detail` verbatim

### 12.3 Event Token (Shareable Link)
- Organizer creates event token
- Shares link: `/join/event/[token_id]`
- Anyone with link can:
  - Preview what the token grants
  - Claim (if authenticated) → EventInvitation created
  - If not authenticated → redirect to login/register → claim after auth
- Token can be limited by max_uses, expiration
- Expired or fully-used tokens return **410 Gone** with a specific message ("expired" vs "used up") instead of 404, allowing the frontend to show contextual guidance

### 12.4 Organization Token (Shareable Link)
- Owner creates org token
- Shares link: `/join/org/[token_id]`
- Token can grant: membership, staff status, specific tier
- Anyone with link can claim
- Limited by max_uses, expiration
- Expired or fully-used tokens return **410 Gone** (same behavior as event tokens)

### 12.5 Invitation Request Flow
- User views event with accept_invitation_requests=True
- Clicks "Request Invitation"
- Submits optional message
- Organizer reviews in event admin
- Approve → EventInvitation created with optional tier
- Reject → shown on the event page and in the user's request list; final for the user, who cannot delete the request or ask again
- The user can withdraw a request while it is pending, or after staff removed the invitation it led to

---

## Journey 13: Blacklist, Whitelist & Moderation

### 13.1 Hard Blacklist
- Organizer adds entry with: user FK, email, phone, or telegram
- Immediate consequences:
  - Removed from staff
  - Membership set to BANNED
  - Blocked from all org events (eligibility gate fails)
- No recourse for user

### 13.2 Fuzzy Blacklist (Name-Based)
- Organizer adds entry with: first_name, last_name, preferred_name
- When user tries to access event:
  - RapidFuzz compares all name variants (85% threshold)
  - If match: user sees "You may be on a restricted list"
  - User prompted to submit whitelist request

### 13.3 Whitelist Request Flow
- User blocked by fuzzy match
- Submits whitelist request with message explaining who they are
- Organizer reviews in admin
- Approve → user whitelisted (future access unblocked)
- Reject → user remains blocked, notification sent

### 13.4 Auto-Linking
- When user registers or connects Telegram:
  - System checks for matching blacklist entries
  - Auto-links fuzzy matches to user FK (upgrading to hard block)
  - Applies consequences (ban, staff removal)

### 13.5 Member Bypass
- Active organization members bypass fuzzy blacklist matching
- Only hard blacklist (with FK) blocks members

### 13.6 Unban Behavior
- Removing a blacklist entry clears the stale `BANNED` `OrganizationMember` row the ban created
- Membership transitions to `CANCELLED` (not `ACTIVE` — avoids implicitly re-granting prior privileges); the org and its events become visible again
- If another blacklist entry still covers the user in the org, `BANNED` is preserved
- Hard-blacklisted users can no longer reclaim a staff-granting org invitation token to regain access

### 13.7 Content Moderation (Platform / Staff)
- Offensive **food-item names** are blocked at creation across all languages (new `moderation` app)
- Staff can delete offensive food items via the admin
- Quarantined (malware-flagged) uploads are stored behind the protected, signed-URL media path — never publicly downloadable; staff retrieve them via a signed admin link

---

## Journey 14: Potluck Coordination

### 14.1 View Potluck List
- Event has potluck_open=True
- Navigate to event page → potluck section
- See all items: name, type, quantity, who's bringing it

### 14.2 Add Potluck Item
- Click "Add Item"
- Fill: name, item_type (FOOD, DRINK, SUPPLIES, etc.), quantity, notes
- Item can be "suggested" (by organizer) or user-created

### 14.3 Claim Item
- See unclaimed item
- Click "I'll bring this"
- Item assigned to user

### 14.4 Unclaim Item
- Click "I can't bring this anymore"
- Item released back to pool

### 14.5 Auto-Release on Attendance Change
- User RSVPs NO/MAYBE or cancels ticket
- Claimed potluck items automatically released

### 14.6 Item Types
FOOD, MAIN_COURSE, SIDE_DISH, DESSERT, DRINK, ALCOHOL, NON_ALCOHOLIC, SUPPLIES, LABOR, ENTERTAINMENT, SEXUAL_HEALTH, TOYS, CARE, TRANSPORT, MISC

---

## Journey 15: Notifications & Communication

### 15.1 Notification Channels
- **In-app**: Bell icon with unread count, notification list
- **Email**: Immediate or digest (hourly, daily, weekly)
  - **Mandatory mail can't be opted out of**: it always arrives by **email and in-app**, immediately (never in the digest), whatever "silence all", the channel switches or per-type settings say:
    - `TICKET_CREATED`, `TICKET_CANCELLED`, `TICKET_REFUNDED`, `PAYMENT_CONFIRMATION`
    - `SUBSCRIPTION_RENEWAL_SUCCEEDED`, `SUBSCRIPTION_PAYMENT_FAILED`, `SUBSCRIPTION_EXPIRED`, `SUBSCRIPTION_CANCELLATION_CONFIRMED`, `SUBSCRIPTION_REVIVAL_CHECKOUT`
    - `ACCOUNT_BANNED`, `SYSTEM_ANNOUNCEMENT` (ToS/privacy/platform notices only, never promotional)
    - The only exception is a suppressed address ([15.9](#159-suppressed-email-address)): the email is not sent, in-app still arrives
    - Their footer says "Manage notification preferences" instead of "Unsubscribe"
  - **Digests** respect "silence all", the email switch and per-type opt-outs
  - **Organization mail** (announcements, invitations, event opened/updated/cancelled/reminder, new events from followed orgs/series) is sent as `"<Org> via Revel" <org-slug@ORG_EMAIL_DOMAIN>`, Reply-To the org's **verified** contact email, and carries one-click `List-Unsubscribe` ([15.6](#156-unsubscribe))
  - **Digest** is grouped by human-readable type label; each item carries a body, timestamp, and a "View details" link, styled to match the transactional emails
- **Telegram**: Via connected Telegram account (unavailable when `FEATURE_TELEGRAM` is off — linking endpoints 404)
  - Globally-banned users are blocked from interacting with the bot; the bot's `/unsubscribe` command actually stops notifications (was a no-op on per-type settings)
- All event times in notifications/emails render in the **event's own timezone**
- **Let's Revel branding**: every outbound email (including previously plain-text ones: guest RSVP/ticket confirmations, invoice/credit-note/payout/revenue-report delivery) and generated PDF carries the Let's Revel brand; sender display name is `Let's Revel <revel@letsrevel.io>`. Tickets keep the organizer's own colors, adding only a "Powered by let's revel." footer

### 15.2 Notification Types (non-exhaustive)
- Account: registration welcome, email verified, email change in-flight/completed, password reset
- Events: created, opened, closed, cancelled (with reason for attendees), reminder, series events generated
- Tickets: created, purchased, cancelled, refunded (note: on-check-in `TICKET_CHECKED_IN` is **no longer sent** — the holder is already there)
- Invitations: sent, accepted, pending conversion
- Memberships: granted, request created/approved/rejected
- Subscriptions: renewal reminder/succeeded, payment failed (with grace deadline + payment-fix link), cancellation confirmed, expired (with revival CTA), price migration
- Questionnaires: submitted, evaluation complete
- Polls: (organization-managed; see [Journey 24](#journey-24-polls))
- RSVPs: confirmed
- Potluck: item claimed/unclaimed
- Whitelist: request created/approved/rejected
- Announcements: new announcement (immediate, scheduled, or resent to new sign-ups)
- Organization: contact message received (`ORG_CONTACT_MESSAGE_RECEIVED` — Telegram body omits subject/preview since chats aren't E2E-encrypted)

### 15.3 Notification Preferences
- Silence all notifications (global toggle): stops everything except mandatory mail ([15.1](#151-notification-channels))
- Per-channel enable/disable; re-enabling email restores delivery ([3.4](#34-notification-preferences))
- Per-notification-type settings
- Digest frequency and send time
- Event reminder toggle
- **Mute an organization's announcements (#1031)**
  - Any signed-in user can mute an organization: members, event attendees and followers alike (`PUT /notification-preferences/muted-organizations/{organization_id}`; `DELETE` unmutes; idempotent; 404 for an unknown org)
  - Stops that org's **announcements** on every channel. Tickets, receipts, event updates and cancellations are unaffected
  - The announcement stays **readable on the org/event page** (the muted user gets it pre-read in the inbox; nothing is emailed or pushed)
  - Org page: a mute/unmute announcements action for non-followers; for followers the follow menu's "notify on announcements" toggle is the same mute ([3.9](#39-follow-organization))
  - Settings: a "Muted organizations" list (`muted_organization_ids` on the preferences) with unmute
- **Suppressed-address status**: `email_suppression` on the preferences ([15.9](#159-suppressed-email-address))

### 15.4 Announcements
- Organizer creates and sends announcement
- Recipients determined by targeting (event attendees, members, tiers, staff)
- Delivered via configured channels
- Visible on event/org page (with past_visibility flag)

### 15.5 System Announcements (Platform Admin)
- Platform administrators can broadcast announcements to all active users
- Configure: title, rich-text body, optional URL
- Option to include guest accounts
- Delivered via all configured notification channels in async batches

### 15.6 Unsubscribe
- Every email has an unsubscribe / preferences link → `/unsubscribe?token=` page (no login needed)
- **Default submit stops email and keeps in-app**: `enabled_channels` without email, `silence_all_notifications: false`, per-type settings untouched. The page explains which mail still arrives (tickets, receipts, payment/refund notices, legal/platform notices)
- **Scoped tokens get a one-click shortcut** above the form:
  - "Stop these emails": turns email off for that notification type only (other channels kept)
  - "Stop these announcements" (`org_announcement` token with an organization): mutes that one organization ([15.3](#153-notification-preferences))
- **Invalid-link state** ("Log in to manage preferences") for: missing, malformed or expired token; revoked token (**401**); account email changed since the link was issued (**400**); deleted account (**404** from `/unsubscribe`)
- Links issued after #1033 stay valid ~10 years (`UNSUBSCRIBE_TOKEN_LIFETIME_DAYS`); older links keep their 30-day expiry
- **RFC 8058 one-click** (what mail apps' native "Unsubscribe" button hits): `POST /api/notification-preferences/one-click?token=…`, no auth, form body ignored, idempotent 200. Effect by token: announcement → mute that org; other org mail → email off for that type; digest → email off; invitation opt-out → [15.8](#158-invitation-opt-out-no-account). A deleted account gets 200 (nothing left to email)
- `GET` on the same URL never changes anything: it redirects (302) to `/unsubscribe?token=…`

### 15.7 Notification Inbox
- Navigate to notification bell / inbox
- See all notifications (paginated, filterable)
- Mark as read/unread
- Mark all as read

### 15.8 Invitation Opt-out (No Account)
- Invitation emails to addresses without a Revel account ([12.2](#122-pending-event-invitation-unregistered-email)) carry an `email_opt_out` token, in the visible "stop these emails" link and in `List-Unsubscribe`
- `/unsubscribe?token=` with that token shows a one-button confirmation ("Stop invitation emails from Revel organizers to <email>?") → `POST /api/notification-preferences/one-click?token=` → confirmation
- Effect: the address is **suppressed for cold invitations from every organization on the instance**; it does **not** affect mail to registered users (if the person later registers, tickets and receipts still arrive)
- **Later invitations to that address**: the organizer's request still succeeds and a `PendingEventInvitation` **is still created** (and still counts toward the daily cap); only the email is skipped. On registration it converts to an `EventInvitation` as usual
- `POST /unsubscribe` rejects an `email_opt_out` token (400); only the one-click endpoint accepts it

### 15.9 Suppressed Email Address
- When the email provider reports a **hard bounce, invalid address, blocked address or spam complaint** (Brevo webhook `POST /api/email-events/brevo`, enabled by `EMAIL_WEBHOOK_SECRET`), Revel stops emailing that address (normalized: `+tags` and Gmail dots are stripped, so aliases stay suppressed)
- The user's preferences expose `email_suppression: { reason: "hard_bounce" | "invalid" | "blocked" | "complaint", since }` (`null` otherwise; invitation opt-outs are never reported)
- **Banner** (global layout and account settings): "Emails to this address can't be delivered" (or "…marked one of our emails as spam" for `complaint`), with the since-date; tickets and receipts are still in the app; actions "Change email address" and "Contact support"
- **Changing the email address clears it** (suppression is keyed by address); support can lift it (admin **Email Suppressions** + unblocking in the provider). There is **no self-service unblock**
- Mail to a suppressed address (mandatory included) is marked failed and never retried; in-app delivery is unaffected
- **E2E**: the E2E backend (`make run-e2e-daemon`) sets `EMAIL_WEBHOOK_SECRET=e2e-webhook-secret`, so a spec can suppress a throwaway user with `POST /api/email-events/brevo`, header `Authorization: Bearer e2e-webhook-secret`, body `{"event": "hard_bounce", "email": "<user email>"}` (200; unset secret → 404, wrong secret → 401)

---

## Journey 16: Billing, Payments & VAT

### 16.1 Stripe Connect Onboarding (Organizer)
- Organization owner initiates Stripe Connect
- Redirected to Stripe onboarding
- Completes account setup (banking, identity)
- Verify connection in Revel

### 16.2 Ticket Purchase (Buyer)
- Select tier → see price (VAT-inclusive)
- Apply discount code (if available)
- Redirected to Stripe Checkout
- Complete payment
- Receive ticket + receipt

### 16.3 VAT Handling
- **Ticket sales**: VAT-inclusive pricing for consumers (extracted from gross using org's vat_rate)
- **Platform fees (B2B)**:
  - Same country as platform: domestic VAT extracted
  - Different EU country + valid VAT ID: reverse charge (no VAT)
  - Different EU country without VAT ID: platform's domestic VAT
  - Outside EU: no VAT (export of services)

### 16.4 Platform Fee Invoices
- Generated per transaction or periodically
- Viewable in `/org/[slug]/admin/billing/invoices`
- Download as PDF
- Credit notes for refunds

### 16.5 Discount Codes
- Organizer creates codes in `/org/[slug]/admin/discount-codes`
- Configure: code, type (percentage/fixed), value, valid dates, max uses, per-user limit
- Scope to: events, event series, specific tiers
- Min purchase amount
- Usage tracking

### 16.6 Attendee Invoicing
See [Journey 22: Attendee Invoicing](#journey-22-attendee-invoicing) for the full flow.

### 16.7 Revenue & VAT Reporting
See [Journey 25: Revenue & VAT Reporting](#journey-25-revenue--vat-reporting) for live financials, downloadable reports, and scheduled delivery.

### 16.8 Stripe Webhook Reliability (Behind the Scenes)
- Multiple rotating signing secrets (`STRIPE_WEBHOOK_SECRETS`); invalid signatures fail closed with `403`
- DB-level idempotency (`StripeWebhookEvent` log) so redeliveries replay task dispatches instead of being dropped or double-processed
- Stripe API version pinned for predictable behaviour; `provision_stripe_webhooks` management command for setup

---

## Journey 17: Account Lifecycle (Security, GDPR, Deletion)

### 17.1 Two-Factor Authentication
- Navigate to `/account/security`
- Enable 2FA: scan QR code with authenticator app → verify with code
- Future logins require TOTP code after password
- Disable 2FA: verify with current TOTP code

### 17.2 Password Reset
- Navigate to `/password-reset`
- Enter email → receive reset link
- Click link → set new password
- Endpoint returns generic response (prevents user enumeration)

### 17.3 GDPR Data Export
- Navigate to `/account/privacy`
- Click "Export my data"
- Celery task gathers all personal data
- Download link provided when ready

### 17.4 Account Deletion
- Navigate to `/account/privacy`
- Click "Delete my account"
- Confirmation email sent
- Click confirmation link → account deleted
- Payment records cascade-deleted (Stripe retains financial records)

### 17.5 Email Verification Reminders
- System tracks: last_reminder_sent_at, final_warning_sent_at, deactivation_email_sent_at
- Unverified users receive escalating reminders

### 17.6 Self-Served Email Change
- `POST /account/email-change-request` — requires the current password; sends a single-use confirmation link to the **new** address (proof of control)
- `POST /account/email-change-confirm` — swaps `email` + `username`, **blacklists every outstanding JWT** for the user, and returns a fresh token pair so the confirming device stays signed in
- Both addresses receive completion emails; the old address also gets an in-flight notice with a masked rendering of the new address
- Rejected with clear `400`s for Google-SSO accounts and same-email / already-taken targets; globally-banned targets silently no-op
- **Disconnects every connected app**: an app token is a live session, so it is revoked with the rest ([Journey 28.4](#284-connections-ending-without-the-user-acting))

---

## Journey 18: Event Series, Recurring Events & Following

### 18.1 View Event Series
- Browse series at `/events/[org_slug]/series/[series_slug]`
- See: series info, list of events, shared branding
- `is_recurring` exposed on series list/retrieve schemas

### 18.2 Follow Event Series
- Click "Follow" on series page
- Configure: notify on new events
- See followed series in `/dashboard/following`
- Unfollow anytime

### 18.3 Series-Level Questionnaires
- Questionnaire attached to event series
- User completes once → valid for all events in series
- Unless per_event=True (then must complete per event)
- max_submission_age can expire old submissions

### 18.4 Recurring Events (Organizer)
First-class recurring series with rolling-window materialization:
- Define a `RecurrenceRule` (frequency, interval, weekdays, monthly params, boundaries, IANA `timezone`) → emits an RFC 5545 `RRULE`; occurrences preserve their wall-clock time in the rule's `timezone` across DST transitions
- Series config: `template_event`, `recurrence_rule`, `exdates`, `auto_publish`, `generation_window_weeks`
- Each occurrence is a **real materialized `Event`** (independent tickets, payments, capacity) duplicated from the template; safe template edits propagate via a `PROPAGATABLE_FIELDS` whitelist
- A daily Celery beat task drives rolling-window generation
- 7 admin endpoints: create recurring series, edit template with propagation, update recurrence, cancel occurrence, manual generate, pause/resume
- `GET /organization-admin/{slug}/event-series/{series_id}` returns the full `EventSeriesRecurrenceDetailSchema`
- `GET .../template-event` returns the template's `EventDetailSchema` (the public detail route filters templates out by design)

### 18.5 Cadence-Drift Detection
- `GET /organization-admin/{slug}/event-series/{series_id}/drift` returns the IDs of future occurrences that no longer match the current `RRULE` after a cadence change (excludes manually-modified and cancelled occurrences)

### 18.6 Series Notifications
- A single digest `SERIES_EVENTS_GENERATED` notification per generated batch (not one per occurrence)
- Series-followed (staff) and series-events-generated (follower) notifications link to the public `/events/[org_slug]/series/[series_slug]` route

---

## Journey 19: Venue & Seating

> **Enterprise seating.** Reusable venue layouts (sectors of kind seated/standing, seats, painted price categories) drive three per-tier assignment modes (GA, user-choice, best-available), TTL cart holds, guest (incl. accessible) seating, and per-event box-office control (overrides, door sales/comps, reseat). Seat row/adjacency order is derived server-side; the seating chart is served render-ready straight from live tables (no versioning in v1).

### 19.1 Venue & Layout Setup (Organizer)
- Navigate to `/org/[slug]/admin/venues`; requires `edit_organization` (list/read also allowed for org staff)
- **Venue**: name, address, city, capacity, description (GA-only venues are valid — no seats required)
- **Sectors** — a sector has a `kind`:
  - `seated`: holds individual seats; capacity is implied by its seat count
  - `standing`: no seats; a hard `capacity` acts as the ceiling for GA (`NONE`-mode) tiers linked to it
  - Optional `shape` polygon + `display_order` for the visual map
  - A sector's `kind` can only be changed while it has **zero seats** (delete its seats first); otherwise **400**
- **Seats** (in a seated sector) via the grid editor — bulk create / bulk-update / bulk-delete (by label) plus single seat update/delete:
  - Attributes: `label`, `row_label` / `row_order`, `number`, `adjacency_index` (left→right order within a row), `position`, `is_accessible`, `is_obstructed_view`, `is_active`, `price_category_id` (paint)
  - **Row/adjacency order is derived server-side**: leave `row_order` / `adjacency_index` unset and the server re-ranks the whole sector — rows front-to-back from `row_label` in *natural* order (numeric `2` before `10`; theatre `Z` before `AA`), seats left-to-right within a row by `number` then `label`. Passing an explicit `row_order`/`adjacency_index` on **any** seat in the request wins wholesale (no derivation for that call). Ranks are re-derived on create / bulk-create / bulk-update whenever a `row`/`number` changes
  - When the sector has a shape, every seat `position` must fall inside the polygon
  - Seat labels are immutable (rename = delete + recreate); a seat with active/pending tickets for a **future** event cannot be deleted (past/checked-in/cancelled don't block)

### 19.2 Price Categories (Organizer)
- Venue-scoped categories: `name` + `color` (hex, for map rendering) + `display_order`
- CRUD under `/organization-admin/{slug}/venues/{venue_id}/price-categories`; a duplicate `(venue, name)` is rejected with **400**
- A category is **painted** onto seats as each seat's `default_price_category` — the key a tier prices seats by in **either** seated mode, and (for best-available) the zone a buyer's request narrows the pool to (§19.3)
- **Paint endpoint**: `PUT /organization-admin/{slug}/venues/{venue_id}/seats/paint` bulk-paints the given `seat_ids` in a single UPDATE and returns `{"painted": n}`; `price_category_id: null` **unpaints**. Every seat id must belong to the venue (else **404**) and the category, when given, must belong to the venue (else **400**)
- **Paint round-trip**: seat reads (`VenueSeatSchema` — e.g. the sector / seat-list endpoints) carry `price_category_id` plus a nested `price_category` (name + color), so the grid editor re-hydrates existing paint on reload
- **Delete guard**: deleting a category priced by any ticket tier is refused with **400** naming the blocking `event — tier` pairs. "Priced by" means membership of a tier's `category_prices` map, in either seated mode — invisible to the DB, so this guard is the only line of defence: a silent delete would collapse a premium zone back to the tier's flat price, or strip a best-available tier of a zone it sells. (There is no longer a `price_category` FK to guard.) Seats painted with the category are unaffected — on delete their `default_price_category` simply becomes NULL and can be repainted
- **Repaint blast radius**: paint is venue-scoped and takes effect immediately for **every** event at that venue. Since §19.3 lets paint decide price, a repaint can move live prices across many events at once. Paint **always succeeds** — it never hard-fails on a tier it leaves under-covered, because one event's pricing config must not block venue-wide map work; the gap surfaces at checkout instead (§19.4) and on the tier's `pricing_gaps` (§19.3)
- **Seat-paint advisory** (`events/service/seating/paint_report.py`): before/with a paint, the affected live zone-priced tiers are reported. `price_changes` (what this paint does to the money) covers **both** seated modes — since `category_prices` became the sole mechanism a best-available tier reads the paint identically, so a repaint reprices its sales just as silently. `missing_categories` (the tier's current gap) stays **user-choice only**, matching `pricing_gaps` and write-time validation. A dry run returns the same answer as the real paint

### 19.3 Tier Seating Configuration (Organizer)
Set on the ticket tier (see [Journey 10.4](#104-ticket-tier-management)); the model validates each mode:
- **`NONE`** (general admission): no seat/sector/category required. Optionally link a **standing sector** — its `capacity` is then a hard limit enforced atomically at sale time (429 "This sector is full")
- **`USER_CHOICE`**: **requires a seated sector**; buyers pick specific seats from it. Pointing a user-choice tier at a **standing** sector is rejected (model validation — a standing sector has no seats to choose from)
- **`BEST_AVAILABLE`**: **requires a seated sector** too; the server assigns an adjacent block from that sector, narrowed to the **zone the request names** (below). Pointing it at a **standing** sector is likewise rejected
- Cross-checks: a tier's sector, priced categories, and venue must all belong to the same venue/organization, and must match the event's venue when one is set

**Per-seat-category pricing — the single pricing mechanism for both seated modes.** `TicketTier.category_prices`, a `{price_category_id: decimal-string}` map. Empty = flat pricing at `tier.price` across the whole sector (legal and normal in either mode); non-empty = the tier is *zone-priced*, no separate flag. There is no `TicketTier.price_category` FK — it was dropped when the map became the sole mechanism:
- **Write API**: nested on tier create/update. Omitted/`null` leaves the map untouched, `{}` clears it, a non-empty object replaces it wholesale. JSON floats are rejected (binary floats cannot represent money) — decimal strings or integers only
- **Validation** at `clean()` time, all **400** (`events/utils/tier_pricing.py`): a non-empty map requires a **seated** mode (the mode cannot be flipped to `NONE` while the map is non-empty); mutually exclusive with `PWYC`; every category must belong to the tier's venue; on an `ONLINE` tier every category price must be ≥ 1. **Coverage differs by mode**:
  - `USER_CHOICE` → **full coverage**: every category painted on ≥1 **active** seat of the tier's sector must be priced, error naming the missing ones. The buyer can click any seat, so an unpriced one is a hole
  - `BEST_AVAILABLE` → **partial coverage is legal and is the feature**: the keys *define the tier's sellable zones*. A painted category absent from the map is structurally unsellable through this tier — not a gap, and deliberately **not** reported by `pricing_gaps` or the seat-paint advisory's `missing_categories` (it would be a permanent false alarm)
- **Reads**: `TicketTierDetailSchema` (admin) carries the raw `category_prices` plus computed `pricing_gaps` (**user-choice only**, per above); `TicketTierSchema` (buyer) carries `seat_pricing` — **server-resolved** effective prices per category (`available: false`, no price, for a gap) plus the `unpainted` fallback, so the client never re-derives the fallback chain
- **Per-zone capacity**: a tier's `total_quantity` spans all of its zones; there is no per-category counter inside a tier (explicitly out of scope). The supported pattern is **one tier per capped zone** — a single-entry map plus its own `total_quantity` (and, if wanted, its own sales window / membership restriction). Before v3 a `BEST_AVAILABLE` tier got a per-zone cap for free, because one tier could only ever sell one category
- **Resolution** (`events/service/seating/pricing.py`): painted + priced → the mapped price; painted + unpriced → **400 naming the category** (checkout and box office alike — the fallback would be exactly the silent mispricing the feature prevents); **unpainted → `tier.price`**, the one legitimate fallback; no seat or empty map → `tier.price`
- **Lifecycle**: `category_prices` is a concrete field, so `duplicate_event` (and therefore every generated recurring occurrence) carries it automatically. Duplicating a reserved-seating event previously failed outright — tier duplication cleared `venue`/`sector`, which seated-mode validation requires — and now works

### 19.4 Buy Seated Tickets — User Choice (Attendee)
- **Chart**: `GET /events/{event_id}/seating/chart` returns the render-ready layout (sectors, seats, price categories) for the event's venue. The chart is venue-scoped and price-free by design (cacheable, event-agnostic); **prices live on the tier** (`seat_pricing`, §19.3) because two tiers may sell the same sector at different prices
- **Availability**: `GET /events/{event_id}/seating/availability` returns a **sparse** map — only non-available seats appear (anything absent is available), plus standing sector counts (`capacity` / `taken`), the caller's own holds + earliest expiry, and `chart_updated_at` echoing the chart's version (a stale chart used to mean wrong colours; with per-seat pricing it means wrong prices). Per-seat state precedence is `sold` > `blocked` > `held`:
  - `sold`: any non-cancelled ticket (incl. checked-in) occupies the seat
  - `blocked`: a box-office override (held/killed) **or** a decommissioned (`is_active=False`) seat
  - `held`: a live TTL hold owned by someone else
- **Holds**: `POST /events/{event_id}/seating/holds` acquires **10-minute** TTL holds on the requested seats:
  - **All-or-nothing** — if any seat is unavailable, no holds are created; the response is **409** with the conflicting `seat_ids` and a `conflict_reason` of `"unavailable"` (bad/blocked/sold/foreign-held) or `"capacity"` (the caller already holds too many — cap is the event's `max_tickets_per_user`, default 10)
  - **Auto-refresh**: re-requesting seats you already hold live refreshes their TTL, bounded by an absolute **30-minute** lifetime from first acquisition
  - `DELETE /events/{event_id}/seating/holds` releases the caller's holds (a subset when `seat_ids` given, else all)
- **Purchase** consumes the buyer's own holds: at checkout, a seat live-held by **another** identity is a 409 conflict, while the buyer's own holds on the requested seats are deleted as they convert to tickets
- **Pricing a mixed cart** (category-priced tier, §19.3): each seat is priced independently under the tier lock, so one cart can span price zones in a single checkout. Per ticket, `price_paid` and `discount_amount` record that ticket's own numbers; one Stripe line item per ticket carries its own amount and the session total is reconciled against `sum(Payment.amount)`; VAT and the platform fee are computed on the true total. A discount code's `min_purchase_amount` is checked post-resolution against the cart's real (pre-discount) total. A seat painted into a category the tier does not price is a **400 naming the category** — only that seat is refused
- **Price shown vs price charged**: holds reserve a seat, not a price — the price is resolved at checkout under the tier lock. Card buyers see per-seat amounts on Stripe before paying; instant-issue paths (free/offline/door) return the per-ticket `price_paid` on the ticket
- **VAT preview**: `VATPreviewItemSchema` accepts `seat_ids` (exactly `count` entries, in cart order) — **required** to preview a category-priced tier, else the preview would quote the flat price and disagree with checkout. The response emits **one line per distinct unit price** (with `price_category_name`), not one per tier. The preview deliberately does **not** check seat availability: it is a quote, not a reservation

### 19.5 Buy Seated Tickets — Best Available (Attendee)
- `POST /events/{event_id}/seating/holds/best-available` with `tier_id`, `quantity`, optional `accessible_required`, and `price_category_id` (the **zone**) optimistically holds the best adjacent block
- **Zone selection is a request parameter, not a tier attribute** — `resolve_requested_zone` (`events/service/seating/pick.py`) is the single authority, called identically by the hold route, authenticated checkout and guest checkout. All **400** (`InvalidZoneSelectionError`):
  - tier has a non-empty map and `price_category_id` is **missing**, unknown, or not one of the map's keys → 400 naming the tier's zones. **This holds for a single-zone map too**: the client must send the zone explicitly, never rely on a "there's only one" inference
  - tier has an **empty** map, or is not `BEST_AVAILABLE`, and a `price_category_id` is supplied → 400. A supplied-but-unusable zone is never a silent no-op — a parameter the buyer believes selected a zone, ignored, is a money bug
- **Pool** = `tier.sector_id` **∩** the resolved zone (`load_candidates` filters `default_price_category_id`). Pre-v3 the pool was venue-wide by category, so a category painted in two sectors produced a cross-sector block — that is fixed by the sector confinement
- **Zone mismatch at checkout**: seats held under one zone and bought naming another is a **409**, never a silent substitution
- **Scoring** (lower is better): front rows first (`row_order`) → centrality (closer to the row midpoint) → fragmentation penalty (avoid stranding a single leftover seat) → sector order. Only genuinely-equivalent placements are tie-broken by a seeded shuffle
- **Accessible seats are protected**: they are excluded from the general assignment pool, so an ordinary best-available request never consumes them — and this protection is **unconditional** (there is no exhaustion fallback: when only accessible seats remain, a general request returns "not enough adjacent seats" rather than being handed one). Accessible seats are reachable only via `accessible_required=true`
- **`accessible_required=true`** flips to the accessible-only pool and relaxes contiguity, taking the nearest-row accessible seats
- When no block of `quantity` fits, the hold route returns **409** in the same `HoldResponseSchema` shape with `conflict_reason` `"no_block"` (empty `held_seat_ids`/`conflicts`, not an `HttpError` detail body); it retries internally when a picked seat is taken between the unlocked pick and the lock
- The same adjacency-aware assignment runs server-side at purchase for a `BEST_AVAILABLE` tier even without a prior hold; a shortfall at purchase is a **409** detail — "Not enough adjacent seats available for this tier." (general pool) or, when `accessible_required`, the distinct "Not enough accessible seats available — please contact the organizer."

### 19.6 Guest Best-Available & Holds
- Anonymous users get the same chart / availability / hold / best-available flow; the first hold mints the signed `revel_guest_hold` cookie (see [Journey 7.4](#74-guest-seated-checkout)), and those holds carry into guest checkout
- **Guest zone selection**: guest hold and guest checkout carry `price_category_id` and run it through the same `resolve_requested_zone` authority as the authenticated paths (§19.5) — no guest-only leniency. The zone claim is bound into the signed email-confirm token alongside `accessible_required`, so the same zone is used at confirm time on another device; it is optional-with-default so pre-v3 tokens keep validating
- **Guest accessible seating**: guest checkout accepts `accessible_required`; the flag **and** the guest-hold session id are bound into the signed email-confirm token, so best-available assignment at confirm time draws from the accessible pool and still consumes the buyer's own holds even when the link is opened on a different device. Too few accessible seats at confirm is the same distinct **409** ("Not enough accessible seats available — please contact the organizer.")

### 19.7 Box Office Seat Control (Event Admin)
- `PUT /event-admin/{event_id}/seating/overrides` — requires the `manage_tickets` permission
- **Set** items upsert a per-event override on a seat with a `status` of `held` (house/tech/promoter) or `killed` (not sellable this event) plus a free-text `reason`; **release** clears overrides by seat id
- **Per-seat rejection**, never whole-batch: a seat holding a non-cancelled ticket on this event is rejected as `"ticketed"`, and an id not on the venue as `"unknown_seat"`; the rest still apply. If a seat is in both set and release, the release wins
- **Effect**: an overridden seat reads as `blocked` in availability and is unpurchasable — user-choice rejects it and best-available skips it. Releasing the override restores it to the pool
- Response reports `applied` / `released` counts and the per-seat `rejected` map

**Door sales & comps** — `POST /event-admin/{event_id}/seating/sell` (also `manage_tickets`):
- Issues an **ACTIVE** ticket directly on a seat. `payment_method` is `at_the_door` or `free` only — `free` always records `price_paid = 0.00` (a comp: no tier-price revenue, whatever the seat is worth). `at_the_door` **on a category-priced tier stamps the seat's resolved price** (purchase-time truth: a null used to mean "report at the tier's *current* price", so a later reprice rewrote history); on a flat tier it still leaves `price_paid` null, since `tier.price` reconstructs it exactly. Door staff UI must display the amount to collect, or the cash drawer diverges from the record. A seat in a category the tier does not price is a **400** — no staff override, since a forced sale at the flat price is indistinguishable in the books from the bug (comp it, or price the category)
- **Refunds must be issued through Revel to be reflected on the ticket.** A Stripe-Dashboard refund carries no `ticket_id` metadata; on a **non-uniform** batch (mixed prices in one payment intent) a partial refund on the expensive ticket is indistinguishable from a full refund of the cheap one, so the matcher **refuses to guess**: no Payment is marked refunded, no ticket cancelled, no seat freed. Instead a `REFUND_UNMATCHED` notification goes to staff with `manage_tickets`, naming the intent, the amount and the candidate tickets. Refunds carrying `metadata.ticket_id` (i.e. organizer-initiated through Revel) are matched exactly and unaffected
- **Recipient** is exactly one of `email` or `user_id`: `user_id` wins; an `email` matching **any** existing account (guest or not) reuses it — unlike self-service guest checkout, a staff door-sale onto a registered account is intended; an unknown email mints a guest user
- A box-office **HELD** override on the seat is **released** as part of the sale; a **KILLED** seat is rejected (**400**)
- Enforces tier capacity (**429** sold out / **400** "N remaining") and event capacity, but **bypasses the buyer-side gates** — `purchasable_by`, per-user caps, and sales windows — as a staff exemption. Seat conflicts are **400** (unknown / inactive / wrong-venue) or **409** (already ticketed / held by another buyer)

**Reseat** — `POST /event-admin/{event_id}/seating/reseat` (also `manage_tickets`):
- Moves a **PENDING/ACTIVE** ticket to another free seat in the **same price category**. Once a tier can price seats per category this is a **money-correctness rule, not a scope cut**: a cross-category move changes what the ticket should have cost, so it owes a refund or an upcharge and goes through refund + rebook. Both seat rows are locked PK-ordered before re-checking
- The target must be active, in the same venue, share the current seat's `default_price_category`, and be free of tickets / overrides / foreign holds. **400** for an invalid ticket state or target; **409** for an occupied or foreign-held target

### 19.8 Seat Attributes (Reference)
- `is_accessible` — accessible seat (protected from general best-available assignment)
- `is_obstructed_view` — obstructed-view flag (display only)
- `is_active` — decommissioned seats read as `blocked` and are never holdable/assignable
- `row_label` / `row_order` / `number` / `adjacency_index` — labeling and adjacency ordering
- `default_price_category` — the painted price category: the key a tier's `category_prices` map prices the seat by in **either** seated mode, and the zone a best-available request narrows its sector pool to (§19.3). Unpainted (`NULL`) seats fall back to the tier's flat `price`

---

## Journey 20: Discount Codes

### 20.1 Create Discount Code (Organizer)
- Navigate to `/org/[slug]/admin/discount-codes/new`
- Configure: code string, discount type (percentage/fixed), value
- Scope: events, series, specific tiers (see 20.1a); no scope = valid for every tier of the organization
- Limits: max uses total, max uses per user, min purchase amount
- Validity: start date, end date
- Activate/deactivate
- Creating a code with a **duplicate code** returns a clear `409` (was an opaque 500)
- `currency` is validated against the supported `Currencies` whitelist on both create and update

### 20.1a Create a Tier-Scoped Code (Organizer)
- The tier picker appears only once at least one event is selected, and lists that event's tiers
- Deselecting an event also drops any of its tiers from the selection
- Scopes combine as a **union**: a tier qualifies if it is selected directly, belongs to a selected event, or belongs to an event in a selected series. So a code scoped to an event or series applies to **all** of its tiers
- **Fixed-amount codes with tiers selected**: the currency picker is hidden and the code takes its currency from the tiers
  - Tiers priced in different currencies → rejected (`400`): one fixed amount can't be in two currencies
  - An explicit currency that doesn't match the tiers → rejected (`400`)
  - Changing a code's tiers on edit re-derives its currency
- Percentage codes have no currency

### 20.2 Apply Discount Code (Attendee)
- During ticket checkout
- Enter code → validated and applied
- See discounted price before confirming

#### Scoped codes in a multi-tier cart (#846)
- **Mixed cart:** the code is checked against each tier in the cart separately. A code scoped to tier A, applied to a cart with tiers A + B, discounts only A's tickets; B stays at full price
- **No qualifying tier:** if the code applies to no tier in the cart, the whole code is rejected (`400`):
  - when every tier fails for the **same** reason (e.g. expired, not yet active, usage limit reached, wrong currency), that specific reason is shown
  - otherwise the generic "This discount code does not apply to any tier in your cart." message
- **Excluded tiers:** free and pay-what-you-can tiers are never discounted, whatever the scope. In a mixed cart they just stay at full price; a cart containing only such tiers rejects the code
- **Per-user cap across the whole cart:** `max_uses_per_user` counts the buyer's previous uses **plus** the tickets across every tier the code applies to. A cart that goes over the cap rejects the code as a whole: no silent partial discount (e.g. a 3 + 1 cart under a cap of 2 is rejected, it doesn't discount 1 of 4)
- Tiers that don't qualify never count toward `max_uses_per_user`, `max_uses` or `min_purchase_amount`

### 20.3 Track Usage (Organizer)
- View usage count per code
- See which users used which codes

### 20.4 Delete vs Deactivate
- Deleting a code that has **never been used** hard-deletes it
- Deleting a code that **has been used** deactivates it instead, preserving usage history

---

## Journey 21: Referral Program

### 21.1 Referral Code
- Referrers are enrolled through the program (application approved or admin invite, see 21.8–21.10); a referrer has exactly one code
- Codes are 3–20 letters, digits, dashes or underscores; stored as typed (`biagio` stays `biagio`), matched case-insensitively, immutable after creation
- Optional per-referrer revenue-share override on the code (default: platform setting)
- View referral code on `/account/referral` (included in `/me` API response); share `?ref=<code>` links

### 21.2 Refer a New User
- New user enters referral code during registration (or arrives via `?ref=`)
- Code validated case-insensitively (must be active, cannot self-refer)
- `Referral` record created linking referrer → referred user
- Revenue share percentage snapshotted at creation: the referrer's override if set, else the platform setting

### 21.3 Earn Referral Payouts
- When the referred user purchases tickets, the referrer earns a share of the net platform fees
- Monthly payout calculation task (1st of month) aggregates net platform fees per referral for the previous month
- `ReferralPayout` created with status CALCULATED
- If payout amount is below the minimum threshold, it rolls over to the next month

### 21.4 Set Up Billing Profile
- Navigate to billing profile settings
- Fill: billing name, billing address, billing email
- Optionally set VAT ID (VIES-validated for EU)
- Agree to self-billing terms (required for payout processing)
- Connect Stripe account (required for receiving transfers)

### 21.5 Receive Payout
- Monthly payout processing task (1st of month, 06:30 UTC) runs after calculation
- Pre-flight checks: Stripe enabled, billing profile complete, self-billing agreed
- For B2B referrers (validated VAT ID): self-billing invoice (Gutschrift) generated with full VAT math
- For B2C referrers (no VAT ID): payout statement generated (no VAT)
- Stripe transfer executed → payout status: PAID
- Statement PDF emailed to referrer
- If Stripe transfer fails: status set to FAILED
- A failure generating or emailing one referrer's statement never aborts the rest of the payout batch
- Statement email delivery is tracked (see [Journey 22.7](#227-delivery-reliability-behind-the-scenes) — same sweep covers payout statements)

### 21.6 View Payout History
- Navigate to `/account/referral/payouts`
- See all payouts: period, amount, status (CALCULATED, PAID, FAILED, ROLLED_OVER)
- Download statement PDFs for issued payouts

### 21.7 Manual Referral Recording (Platform Admin)
- Referral admin supports full create / edit / delete, so staff can manually record a referral win when the referred user never used the referrer's link
- `referrer` stays auto-derived from the referral code; double-referrals and referrals that already have payouts remain protected

### 21.8 Apply to the Referral Program (Public)
- Gated by `SiteSettings.referral_applications_enabled` (`features.referral_applications` in `/version`); when off, `POST /referral/apply` is 404 and the frontend hides the apply page and its links
- Anonymous `POST /referral/apply` with `email`, desired `code`, mandatory `note` (plain text, tags stripped, max 2000 chars); 10 requests/day per IP
- 409 when the email already has a pending application or the code is taken (by a referrer or a live application); 422 on validation errors
- 202 otherwise, including for permanently rejected or already-enrolled emails (silently dropped so the endpoint cannot be used to probe who is enrolled)
- Applicant receives an "application received" email; platform admin gets a Pushover ping
- Rejected applicants may apply again; permanently rejected ones never reach the admin

### 21.9 Review Applications & Invite (Platform Admin)
- Django admin → Referral Applications: pending first; the code, share percent and admin note stay editable until decided
- **Approve**: enrolls immediately when a full account with that email exists (an inactive existing code is reactivated and kept — the admin is told the typed code was ignored), otherwise emails an invite with a `/register?referral_invite=<id>` link
- **Reject**: optional note, sent in the rejection email
- **Reject permanently**: same email as reject, but future applications from that email are silently dropped
- **Invite by email** page: email, code (typed by hand), share percent (default from settings), optional personal note — creates a pre-approved invite; refuses blocked emails, emails with a pending application or an invite still awaiting signup, and taken codes

### 21.10 Enrollment
- Existing full account → `ReferralCode` created on approval, "you're enrolled" email links to `/account/referral`
- No account → enrolled at account creation by email match (email registration or SSO), atomically with the account
- Guest account (guest checkout) is not a signup: the invite email goes out and enrollment happens when the guest becomes a full user (password set via activation/reset, or OIDC login)
- Enrollment never blocks signup: if the desired code was taken in the meantime, the failure is logged and the invite stays approved for admin follow-up

---

## Journey 22: Attendee Invoicing

### 22.1 Enable Invoicing (Organizer)
- Navigate to org billing settings
- Set invoicing mode:
  - **NONE** (default): No attendee invoices generated
  - **HYBRID**: Invoices created as DRAFT, org admin reviews and issues manually
  - **AUTO**: Invoices created as ISSUED and emailed immediately
- Prerequisites: EU-based org with VIES-validated VAT ID, billing name, and billing address
- Country gates: refused (422) in HR, PT, RO, SI, GR, HU and the Basque Country (rest of ES from 2027-01-01); BE/PL skip business-buyer invoices — see [29.2](#292-attendee-invoicing-modes-organization-owner)

### 22.2 VAT Preview (Buyer)
- During ticket checkout, buyer can enter billing info (name, address, country, VAT ID)
- `POST /events/{event_id}/tickets/vat-preview` returns price breakdown
- VAT treatment depends on buyer info:
  - Domestic (same country): org's VAT rate applied
  - EU cross-border B2B (valid VAT ID): reverse charge (0% VAT, net price only)
  - EU cross-border B2C (no VAT ID): org's VAT rate applied
  - Non-EU: no VAT (export of services)
- VIES validation results cached in Redis (30-minute TTL)

### 22.3 Invoice Generation
- Triggered by `checkout.session.completed` Stripe webhook
- Invoice created with seller snapshot (org details) and buyer snapshot (from billing info)
- Per-org sequential numbering: `{ORG_SLUG}-{YEAR}-{SEQ:06d}`
- Line items derived from Payment records (ticket details, quantities, VAT breakdown)
- PDF rendered via WeasyPrint
- For AUTO mode: email sent immediately with PDF attachment

### 22.4 Manage Draft Invoices (Organizer — HYBRID Mode)
- Navigate to `/org/[slug]/admin/attendee-invoices`
- View draft invoices awaiting review
- Edit buyer-facing fields (buyer name, address, VAT ID) — seller info is immutable
- Issue draft: sets status to ISSUED, regenerates PDF, sends email to buyer
- Delete draft: removes invoice and PDF entirely
- A draft that a country gate now forbids can't be issued (422) — see [29.8](#298-invoices-that-can-no-longer-be-issued-organization-owner)

### 22.5 View Invoices (Buyer)
- Navigate to `/account/invoices`
- See all issued invoices (paginated)
- Download invoice PDFs via signed URLs

### 22.6 Credit Notes (Refund)
- Generated automatically on `charge.refunded` Stripe webhook
- If invoice is DRAFT: draft is deleted
- If invoice is ISSUED: credit note created with refunded amounts
- If total credits >= invoice total: invoice marked as CANCELLED
- Credit note PDF generated and emailed
- Skipped where a country gate forbids Revel-issued documents; the organizer corrects the invoice itself — see [29.8](#298-invoices-that-can-no-longer-be-issued-organization-owner)

### 22.7 Delivery Reliability (Behind the Scenes)
- Financial documents (attendee invoices, credit notes, payout statements) record when their email was sent; delivery errors surface in the admin
- A periodic sweep retries undelivered documents
- Documents with no possible recipient are marked **terminally undeliverable** instead of being re-swept forever

---

## Journey 23: Membership Subscriptions

> **Hybrid billing.** Plans are either **ONLINE** (Stripe-backed, member self-service: subscribe, cancel, change plan, revive) or **OFFLINE** (staff-managed: staff create the subscription and record the payments they actually received). One partial-unique constraint enforces at most one non-terminal subscription per `(user, org)` in both modes.

### 23.1 Configure Subscription Plans (Organizer)
- Requires the `manage_subscriptions` permission (owner ✓, staff ✓ by default, member ✗)
- Create plans per membership tier: `POST /organization-admin/{slug}/tiers/{tier_id}/plans` — name, description, price, currency, `period_unit` (month/year) + `period_count`, `payment_method` (ONLINE/OFFLINE)
- `payment_method` is immutable after creation (archive and recreate to switch); ONLINE plans lazily provision a Stripe Product + Price
- **Sale controls** (new):
  - `max_subscriptions` — cap on concurrent non-terminal subscriptions (the venue's "card stock"). Cancelled/expired subscriptions free their slot automatically. NULL = unlimited. **Hard limit: blocks everyone, including staff**
  - `sales_status` — `OPEN` / `PAUSED`. PAUSED stops **member self-service only** (subscribe, revive, plan switches into the plan); staff can still create/revive manually. Orthogonal to archiving
- Patch via `PATCH /organization-admin/{slug}/plans/{plan_id}`; archive (`POST .../plans/{plan_id}/archive` → `is_active=False`); hard-delete only when no subscriptions reference the plan (`DELETE .../plans/{plan_id}`)
- `GET /organization-admin/{slug}/plans` lists every plan across the org (optional `is_active` filter); `tier_name` + `active_subscription_count` resolved on `PlanSchema`; per-tier list at `GET .../tiers/{tier_id}/plans`
- Org-level policy: `membership_grace_period_days` (default 7), `membership_subscription_revival_window_days` (default 30, 0 = revival disabled), `membership_refund_policy`

### 23.2 Discover Plans (Member / Guest)
- `GET /organizations/{slug}/membership-plans` — public list of active plans (`PublicPlanSchema`; archived plans filtered out, no Stripe internals)
- Each plan exposes `sales_status` and a resolved `sold_out` flag (cap fully occupied)
- **The FE must render three distinct states**: normal subscribe CTA (`sales_status=open`, `sold_out=false`), "Sold out" (`sold_out=true` — cap reached), and "Sales paused" (`sales_status=paused`) — sold-out and paused are different messages with different recovery stories (a slot may free up vs. the org reopens sales)

### 23.3 Subscribe to an ONLINE Plan (Member)
- `POST /me/organizations/{org_id}/subscribe` with `{plan_id}` → `201 {subscription, client_secret}`
- Local subscription row created as `PENDING`; `client_secret` handed to Stripe.js to confirm the first invoice's PaymentIntent (payment sheet, SCA-capable)
- Webhook (`invoice.paid`) flips `PENDING → ACTIVE` and grants the membership: `OrganizationMember` is created/updated at the plan's tier **on the first paid invoice**, not at subscribe time
- Refusals: plan not ONLINE / archived → 400; sales paused → 400; cap reached ("This plan is sold out.") → 400; user BANNED in org → 403; duplicate non-terminal subscription → 400; org not Stripe-connected → error

### 23.4 Abandoned Checkout Recovery (Member)
- Member closes the payment sheet without paying → local row stays `PENDING`, Stripe sub stays `incomplete`
- Re-`POST /subscribe` for the **same plan** resumes the same checkout: the API returns the same subscription with a fresh `client_secret` for the same Stripe subscription — no duplicate row, **no ~23h lockout** waiting for Stripe's `incomplete_expired`
- Re-subscribing to a **different plan** (or a dead Stripe sub) clears the stale `PENDING` row (best-effort Stripe cancel) and starts a fresh checkout
- If Stripe reports the pending sub already live (paid, webhook in flight) → 400 duplicate-active, never a double charge

### 23.5 View My Subscriptions (Member)
- `GET /me/membership-subscriptions` — the caller's subscriptions across orgs (paginated)
- `GET /me/organizations/{org_id}/subscription` — the caller's most recent non-terminal subscription in one org (404 if none)
- `GET /me/memberships` — unified memberships list (legacy + subscription-backed, incl. BANNED for explicit rendering), inlining the most recent non-terminal subscription per org
- `MySubscriptionSchema` resolves `organization_name`, `organization_slug`, `organization_logo_url` so dashboards render a card without N+1 org lookups; `pending_plan_id` surfaces a scheduled downgrade

### 23.6 Cancel, Change Plan & Billing Portal (Member)
- **Cancel**: `POST /me/organizations/{org_id}/subscription/cancel` with `{immediate: bool}` (default `false`)
  - `immediate=false` → `cancel_at_period_end=True`; access continues until the period boundary, then the daily sweep expires it
  - `immediate=true` → `CANCELLED` now; ONLINE cancels are mirrored to Stripe
  - `SUBSCRIPTION_CANCELLATION_CONFIRMED` notification with `access_ends_at`
- **Change plan**: `POST /me/organizations/{org_id}/subscription/change-plan` with `{plan_id}` — server decides by price delta:
  - **Upgrade** (higher price): prorated **immediately** on Stripe
  - **Downgrade** (lower price): **scheduled** via a Stripe Subscription Schedule — `pending_plan_id` visible on the subscription until the period rolls over
  - Refused: cross-org plans, archived plans, ONLINE↔OFFLINE switches, currency changes; target plan's PAUSED sales and cap are enforced
- **Billing portal**: `POST /me/organizations/{org_id}/billing-portal` with optional `{return_url}` → `201 {url}` — Stripe Customer Portal session for managing saved payment methods / downloading invoices

### 23.7 Dunning, Grace Period & Expiry
- Renewal payment fails or SCA is required → Stripe `invoice.payment_failed` webhook mirrors the row to `PAST_DUE`; the member gets a `SUBSCRIPTION_PAYMENT_FAILED` notification with `grace_period_end` — the template renders an "Update Payment Method" portal link when a `manage_subscription_url` is supplied, otherwise a contact-the-org link; the member can always open the portal via [23.6](#236-cancel-change-plan--billing-portal-member) to fix the payment method (OFFLINE lapses get the same notification from the daily sweep)
- Membership access continues during the grace window (org's `membership_grace_period_days`, default 7); a successful retry within it flips `PAST_DUE → ACTIVE`
- Daily beat task `events.expire_subscriptions_past_grace`: lapsed `ACTIVE` → `PAST_DUE` (or straight to `EXPIRED` when `cancel_at_period_end`); `PAST_DUE` past the grace window → `EXPIRED` (Stripe sub cancelled best-effort so dunning stops)
- On expiry: `SUBSCRIPTION_EXPIRED` notification with a **revival CTA** (`revival_url`, `revival_window_end`) when the org's revival window is open
- `SUBSCRIPTION_RENEWAL_REMINDER` fires ahead of upcoming renewals; `SUBSCRIPTION_RENEWAL_SUCCEEDED` on each paid renewal

### 23.8 Revival (Member — ONLINE only)
- `POST /me/organizations/{org_id}/subscription/revive` revives the caller's most recent `EXPIRED` subscription → `{subscription, client_secret}`; member confirms the new Stripe subscription's first invoice via Stripe.js
- Only within the org's revival window (`expired_at + membership_subscription_revival_window_days`); 0 disables revival
- **OFFLINE revival is staff-only**: the member endpoint returns **400** ("This subscription is managed by the organization. Contact them to renew your membership.") — members must never self-record money
- Member revival respects `sales_status` (PAUSED → 400) and always respects the cap (the revived sub re-occupies a slot); 404 when no expired subscription exists

### 23.9 Staff Subscription Lifecycle (Organizer)
- All under `/organization-admin/{slug}/...` with `manage_subscriptions`
- **Create OFFLINE subscription**: `POST .../subscriptions` with `{plan_id, user_id, initial_payment_amount?, initial_payment_currency?, initial_payment_notes?}` — ONLINE plans are refused (the member must subscribe themselves so they can confirm payment); membership at the plan's tier is granted immediately for OFFLINE
- **Record payment**: `POST .../subscriptions/{sub_id}/payments` — advances the billing period, resets `PENDING`/`PAST_DUE` to `ACTIVE`; `occurred_at` anchors backfilled periods; ONLINE payments are refused (they arrive via Stripe webhooks — hand-recording would duplicate)
- **Lifecycle**: `POST .../subscriptions/{sub_id}/cancel` (`{immediate}`), `/pause`, `/resume` — ONLINE variants mirror to Stripe (`pause_collection`)
- **Staff revive**: `POST .../subscriptions/{sub_id}/revive` — OFFLINE requires `{amount, currency}` for the recorded payment; ONLINE returns `client_secret` for the member's confirmation step. **Staff bypass the PAUSED-sales gate (they are the org) but never the cap**
- **Refund**: `POST .../payments/{payment_id}/refund` (record-only) — a refund fully covering the **current period auto-cancels the subscription immediately**; idempotent
- **Migrate subscribers after a price change**: `POST .../plans/{plan_id}/migrate-subscribers` — force-migrates all non-terminal subscribers to the plan's current price (no proration, effective next renewal; already-current ONLINE subs counted as `skipped`; per-sub errors reported without rollback). Until run, existing subscribers are **grandfathered** on their old Stripe price
- **Metrics**: `GET .../subscriptions/metrics` — MRR, churn, status breakdown per org
- **Browse**: `GET .../subscriptions` (paginated, searchable by user/status), `GET .../subscriptions/{sub_id}`, `GET .../subscriptions/{sub_id}/payments`

### 23.10 Membership Sync (Behind the Scenes)
- A `post_save` signal syncs `OrganizationMember.status + tier` from the subscription; ONLINE flows also ensure the member row on `invoice.paid` / subscription-sync
- It never **creates** members from nothing on sync and never touches a `BANNED` member
- Stripe webhooks are idempotent (DB-level `StripeWebhookEvent` log); a nightly `events.reconcile_stripe_subscriptions` sweep heals rows that missed a webhook
- Subscription statuses: `PENDING → ACTIVE ⇄ PAST_DUE → EXPIRED`, plus `PAUSED` and `CANCELLED`; `CANCELLED`/`EXPIRED` are terminal (slots freed, revival = new Stripe sub on the same row)

---

## Journey 24: Polls

> Organization-managed polls, built on the questionnaire pipeline. A `Poll` is 1:1 with a `Questionnaire`; votes are stored as `QuestionnaireSubmission` rows.

### 24.1 Create & Manage a Poll (Organizer)
- Requires the `manage_polls` permission (JSONField-backed, no migration)
- `/api/polls/` endpoint group: list, detail, results, create, patch, open, close, reopen, delete
- Configure: audience/visibility (PUBLIC / UNLISTED / …), lifecycle (open/close timestamps), anonymity (`staff_anonymous`, `public_anonymous`), result visibility/timing, vote-change policy, membership-tier restrictions
- Lifecycle is row-locked to serialize close-vs-vote races; a `polls.close_polls_due` beat task auto-closes due polls

### 24.2 Duplicate a Poll
- `POST /api/polls/{poll_id}/duplicate` clones a poll and its wrapped questionnaire into a new **DRAFT** poll
- Copies visibility, result timing, anonymity, vote-change policy, and tier restrictions while resetting the lifecycle (status + open/close timestamps)
- `staff_anonymous` / `public_anonymous` — normally immutable after creation — may be overridden on the copy
- Votes, submissions, answers, evaluations, and uploaded files are never copied

### 24.3 Vote (Member / Eligible User)
- `POST` vote and `POST` withdraw on `/api/polls/...`
- Vote-change policy controls whether a cast vote can be changed
- A DRAFT poll's detail endpoint never leaks unpublished questions/options to non-staff (even with the UUID) — hidden until published

### 24.4 View Results
- `GET /api/polls/{id}/results` — visibility and timing governed by the poll's result settings and anonymity flags

---

## Journey 25: Revenue & VAT Reporting

> A VAT-precise financial-reporting suite for organizers, all driven by one tax engine so every view reconciles. Aggregates online (Stripe) and offline/at-the-door payments per currency and per VAT rate; refunds attributed to the period they occurred.

### 25.1 Live Org Financials
- `GET /organization-admin/{slug}/revenue` — per-event revenue
  - Sortable (`sort=revenue|event_start`)
  - Period-filtered (`year` + optional `month` / `quarter`)
  - Currency switching (`available_currencies`, `?currency=`)

### 25.2 Downloadable Revenue & VAT Report
- `POST /organization-admin/{slug}/revenue-report` kicks off generation; poll via `GET /organization-admin/{slug}/revenue-reports/{id}`
- Output is a **ZIP** bundling:
  - an **XLSX** (Summary + Transactions sheets); each Transactions row ends with the ticket's fiscal `ticket_number` (`SERIES-000123`, empty while the ticket is not yet issued)
  - a **PDF** (per-VAT-rate table, refunds, net taxable turnover)
- Cached and reused unless `?refresh=true`

### 25.3 Scheduled Delivery
- Org-level `revenue_report_cadence`: `NONE` / `QUARTERLY` / `MONTHLY` (**owner-only** to change — see [Journey 8.2](#82-organization-settings))
- Emails the just-closed period's report ZIP to the org `billing_email` and owner
- Computed in the org's timezone; empty periods are skipped

### 25.4 Per-Event Revenue
- `GET /event-admin/{event_id}/revenue` → `EventFinancialsSchema` (see [Journey 10.15](#1015-event-revenue-per-event)) — VAT detail, online + offline refunds tracked

---

## Journey 26: Series Passes (Season Tickets)

> Buy once, attend the whole series. A pass on an `EventSeries` materializes a real ticket for every covered event, priced pro-rata (`price − passed_events × pro_rata_discount`, floored at 0) and purchasable while ≥2 covered events remain. Non-recurring series only; no assigned-seating/PWYC tiers; no series/event ADMISSION questionnaires.

### 26.1 Configure a Pass (Organizer)
- `POST /event-series-admin/{series_id}/passes` — name, price, pro-rata discount, payment method (online/offline/free — no at-the-door), visibility, sales window, optional holder cap
- Each covered event maps to **one existing ticket tier** (tier link); pass holders consume that tier's capacity — one shared pool with direct sales
- Update/delete via `PATCH`/`DELETE /{pass_id}`; deleting a pass (or removing a tier link) with non-cancelled holders → 409
- Requires `edit_event_series`

### 26.2 Browse & Quote (Buyer)
- `GET /series-passes/event-series/{series_id}` — visible passes (visibility-filtered)
- `GET /series-passes/{pass_id}/quote` — current pro-rata price, passed/remaining event counts, purchasability + reason, and `compliance.online_payment` (`allowed` / `blocked`, the checkout gate's decision — see [29.4](#294-checkout-refusals-event-attendee--guest-attendee))

### 26.3 Purchase
- `POST /series-passes/{pass_id}/checkout` (authenticated)
- An online paid pass covering events in Italy → 422 — see [29.4](#294-checkout-refusals-event-attendee--guest-attendee)
- Blacklist + members-only checks, then all-or-nothing capacity check across every covered future event (one sold-out tier → 429)
- Free → pass ACTIVE immediately; offline → PENDING until staff confirms (`POST .../held/{held_pass_id}/confirm-payment`); online → one Stripe session, price split penny-exact into per-event `Payment` rows honoring each tier's VAT rate
- One non-cancelled pass per user per product; duplicate purchase races → 409
- Single `SERIES_PASS_PURCHASED` notification (per-ticket emails suppressed)

### 26.4 Holder Experience
- `GET /series-passes/me` — my passes; per-pass PDF and Apple Wallet downloads (`/me/{held_pass_id}/pdf` · `/pkpass`), QR payload `series:<uuid>`
- Check-in scans the pass QR at any covered event — resolved to that event's materialized ticket (see [6.10](#610-check-in))
- Pass tickets appear in `/dashboard/tickets` but **cannot be self-cancelled** (`PART_OF_SERIES_PASS`)

### 26.5 Extend Coverage (Organizer)
- Events added to the series later are not auto-covered: extend via `POST .../passes/{pass_id}/tier-links` or inline `series_pass_links` on event create/update
- Celery task materializes tickets for active holders **free of charge**, idempotently; full tiers are skipped and reported
- Holders get `SERIES_PASS_EXTENDED`

### 26.6 Cancellation & Refunds
- Organizer cancels a covered event → each holder refunded their per-event payment share
- Organizer cancels a whole pass (`POST .../held/{held_pass_id}/cancel`) → refunds all remaining events, expires a live Stripe session, releases tier + pass capacity; holder + staff get `SERIES_PASS_CANCELLED` with the refunded amount
- Abandoned online checkouts expire the stranded PENDING pass and restore capacity (payment-cleanup sweeps + webhooks)

### 26.7 Organizer Visibility
- `GET .../passes/{pass_id}/holders` — holder list (searchable)
- Attendee/ticket lists filter by origin: `?source=pass|direct`; ticket rows expose their originating `series_pass`

---

## Journey 27: Membership Applications (Join Eligibility & Apply)

> The structured join flow: a 10-gate eligibility pipeline (see `docs/architecture/membership-eligibility.md`) drives both a side-effect-free **preview** and an application **state machine that advances on every read**. Statuses: `PENDING → APPROVED/COMPLETED/REJECTED/CANCELLED`.

### 27.1 Join-Eligibility Preview (Member)
- `GET /me/organizations/{slug}/join-eligibility?tier_id=&plan_id=` — pure check, no side effects
- Response (`MembershipEligibilitySchema`): `allowed`, stable `reason_code`, translated `reason`, and a structured `next_step` that drives the CTA
- `next_step` values (`MembershipNextStep`): `submit_questionnaire`, `wait_for_questionnaire_evaluation`, `wait_to_retake_questionnaire`, `wait_for_approval`, `wait_for_whitelist_approval`, `requires_invitation`, `proceed_to_payment` (reserved, unused until online paid applications land), `already_member`, `reapply`
- `already_member` arrives with `allowed=true` — render "You're already a member", not a join button
- Extra context fields when relevant: `questionnaire_id`, `application_id`, `retry_on` (questionnaire retake cooldown)

### 27.2 Apply — Free Path (Member)
- `POST /me/organizations/{slug}/apply` with `{tier_id?, plan_id?, notes?, questionnaire_submission_id?}` → `201 {application, eligibility}`
- **Instant membership**: with a tier, no questionnaire/approval blocking → application goes straight to `COMPLETED` and the `OrganizationMember` is created at that tier
- **Pending**: questionnaire required / manual approval / whitelist verification → application stays `PENDING`; the response's `eligibility.next_step` says what to do and `eligibility.application_id` is the row to poll
- Idempotent: re-`POST` while a `PENDING` application exists re-runs the gates on the same row (and can attach a `questionnaire_submission_id` that was missing)
- Tier-less applications (legacy) stay `PENDING` until staff approve and assign a tier
- **Phase boundary**: `plan_id` is rejected with **400** ("Paid applications are not supported in this release.") — paid memberships go through the direct subscribe flow ([Journey 23.3](#233-subscribe-to-an-online-plan-member)) until the application-based paid path ships
- Hard-blocked users (hard blacklist, org not accepting requests, tier unavailable, terminal questionnaire failure) get a **403 before any row is created** — no dead-end `PENDING` rows, no noisy staff notifications

### 27.3 Track & Poll an Application (Member)
- `GET /me/applications` — paginated list of the caller's applications across orgs
- `GET /me/applications/{id}` → `{application, eligibility}` — **state advances on read**: each poll re-runs the gate pipeline under a row lock and may transition `PENDING → COMPLETED` (free path — member materialized) the moment upstream conditions clear (questionnaire approved, staff approved, whitelist granted)
- Poll after submitting a questionnaire or receiving an approval notification; `application.status` + `eligibility.next_step` together drive the UI

### 27.4 Rejection, Reapply & Cancel (Member)
- Staff rejection (or a terminal questionnaire failure observed on read) → application `REJECTED` + `MEMBERSHIP_REQUEST_REJECTED` notification
- `REJECTED` is terminal **for that row only**: eligibility then returns `reason_code=application_rejected` with `next_step=reapply` — a fresh `POST /apply` creates a new `PENDING` row that supersedes the rejected one and runs the gates from scratch (orgs that want a permanent block must blacklist)
- `POST /me/applications/{id}/cancel` — cancels own `PENDING`/`APPROVED` application → `CANCELLED`; idempotent on already-terminal rows

### 27.5 Approve / Reject Applications (Organizer)
- Requires `manage_members`; endpoints under `/organization-admin/{slug}/membership-requests`
- `GET .../membership-requests?status=` — list/filter applications
- `POST .../membership-requests/{id}/approve` with `{tier_id?}` (`tier_id` optional when the application already carries a tier):
  - Free (plan-less) application → `COMPLETED`, member created/updated ACTIVE at the tier, approval notification
  - Plan-bearing application → `APPROVED`, awaiting the member's payment step (future online paid-application flow)
- `POST .../membership-requests/{id}/reject` → `REJECTED` + notification

### 27.6 Private Orgs: No Enumeration
- For an org the caller cannot see (`Organization.objects.for_user()`), **both** `GET /join-eligibility` and `POST /apply` return **404** — never a 200/403 that would confirm the org exists (or leak its UUID) to slug-guessing callers

---

## Journey 28: Third-Party Apps (OAuth 2.1 / OpenID Connect)

> Revel is an OAuth 2.1 authorization server and OpenID Provider (ADR-0018). A third-party app, a script or an MCP host acts **on a user's behalf** with a token limited to the scopes that user approved. An app token's power is always *granted scopes ∩ what the user may do right now*: it never gains authority the user lacks, and loses it the moment the user does. Developer-facing detail: `docs/developer-guide/oauth.md`. Everything here is hidden when `GET /version` reports `features.oauth_provider: false`.

### 28.1 Register an App (App Developer)
- Settings → **Developer apps** (`/api/oauth/apps/`), verified email required (403 otherwise)
- Create with name, description, `client_type` (`public` = PKCE-only for SPAs/CLIs/native apps; `confidential` = has a secret), 1–10 redirect URIs, `allowed_scopes` (the app's ceiling), homepage and privacy-policy URLs; optional logo upload
- The scope checkboxes come from `GET /api/oauth/scopes/`: every scope with its translated consent label and group (identity → me → org), the same labels the consent screen shows
- A confidential app's **`client_secret` is shown once** in the create response and never again (stored hashed); **Rotate secret** issues a new one, again shown once
- Redirect URIs: `https`, or `http` on loopback for public clients; fragments rejected
- Per-user cap (`OAUTH_MAX_APPS_PER_USER`, default 10): the next create is a **409**
- The list shows `connections_count` (how many users hold a live token) — a count, **never who**
- Edit: shrinking `allowed_scopes` **immediately revokes** live tokens holding a removed scope
- **Deactivate** revokes every token for every user; **Activate** re-enables (users must re-consent); **Delete** removes the app
- Apps start **unverified**; only Revel staff can mark one verified (removes the consent-screen warning)
- Editing the name, description, redirect URIs, scopes, homepage or privacy-policy link, or uploading a logo, **clears `verified`** again (this includes a client update through dynamic registration)

### 28.2 Connect an App — the Consent Screen (Authenticated User)
- The app sends the browser to `{FRONTEND}/oauth/authorize?client_id=…&response_type=code&redirect_uri=…&scope=…&state=…&code_challenge=…&code_challenge_method=S256&resource=…`
- Not logged in → login (or register), then **back to the same URL with the query string untouched**
- The page calls `GET /api/oauth/authorize` with the **verbatim** query string and gets one of:
  - **Consent description**: app name, description, logo, homepage and privacy links, **verified** flag, the requested scopes as `{name, label, group}` rows (groups: identity / you / your organizations) and a `consent_ticket`
  - **`redirect_to`** (no screen): the user already granted this app these scopes, or the client sent `prompt=none` for a reviewed app (or one an operator marked to skip consent) — follow it immediately
  - **400 `{detail, error}`**: bad client, redirect URI, scope or PKCE — show the error on Revel's page; never redirect to an unvalidated URI
- **Unverified app** → prominent "this app has not been reviewed by Revel" warning
- **Allow** → `POST /api/oauth/authorize` (same query string) with `{allow: true, consent_ticket}` → `{redirect_to}` → browser goes back to the app with `?code=…&state=…`
- **Deny** → `{allow: false}` → `redirect_to` carries `error=access_denied` back to the app
- Ticket lives **5 minutes**: an expired one answers 400 `error=consent_required` → re-fetch and show the screen again; `invalid_request` means the decision did not match what was shown (do not retry unchanged)
- `prompt=consent` always shows the screen even with a prior grant; `prompt=none` with no prior grant redirects with `error=interaction_required` only for a reviewed app (or one marked to skip consent). For an **unverified** app it answers **400 with no `redirect_to`**: the frontend must show the error on Revel's page, and the app must start a new interactive request
- "Sign in with Revel" is this same flow with the `openid` scope: the app gets an ID token and `/o/userinfo` claims gated by `profile` / `email`

### 28.3 Manage Connected Apps (Authenticated User)
- Settings → **Connected apps** (`GET /api/oauth/connections/`): each app with its `client_id`, name/logo/verified, the scopes it holds, first authorized and last used; most recently used first
- **Remove** → `DELETE /api/oauth/connections/{client_id}` → every token, ID token and pending code for that app dies; the next authorization request shows the consent screen again (no silent re-approval)
- Empty state when no app is connected

### 28.4 Connections Ending Without the User Acting
- Changing the account email ([17.6](#176-self-served-email-change)) disconnects **every** app
- A global ban revokes the user's tokens and deactivates every app the banned user **owns** (its other users lose access too)
- The developer deactivating the app, or shrinking its `allowed_scopes`, revokes the affected tokens
- Losing an organization permission (staff demoted, removed) makes the app's calls in that org fail with a plain **403** at once — the scope is a ceiling, not a grant
- Tokens: access 1 hour; refresh tokens only with `offline_access`, rotating on **every** use (a scope-narrowing refresh included); replaying an old refresh token kills the whole family

### 28.5 What the App Can Do (Connected App)
- Scopes: `openid`, `profile`, `email`, `offline_access`, `me:read`, `org:read` (mandatory baseline on every organizer route), `org:events`, `org:tickets`, `org:checkin`, `org:members`, `org:announcements`, `org:questionnaires`, `org:polls`, `org:potluck`
- Money is explicit: `org:tickets` covers refunds and revenue (and is needed **alongside** `org:events` for cancel-with-refunds, the refund preview and all series-pass admin); `org:members` covers membership payments and refunds; `me:read` reads the user's own invoices and payments
- Refusals the app sees: **403 `insufficient_scope`** with the missing scope in `WWW-Authenticate` → ask the user to re-consent; **403 without it** → the *user* lacks the org permission; **401** → token invalid, or a first-party-only route (28.6)

### 28.6 What an App Can Never Do
- First-party only (the user's own login JWT), whatever scopes are granted: buying, RSVPing, joining and every other attendee write; account, security and personal settings; billing, referrals, wallet passes; organization finances (revenue, VAT, invoices); Stripe onboarding; granting or changing staff; **organization invitation links**; platform integrations; poll lifecycle; managing OAuth apps or approving consent
- Public routes answer an app token with **401** — an app browses public pages with no `Authorization` header
- The exhaustive route list is in `docs/developer-guide/oauth.md` ("What app tokens cannot reach"); CI checks its single-route table against the code

### 28.7 MCP Hosts & Dynamic Registration (Connected App)
- A host pointed at the API origin gets a 401 with `resource_metadata`, discovers the authorization server (`/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`), self-registers at `/o/register`, then runs 28.2
- Dynamically registered apps have no owner, are unverified (the consent screen warns) unless every redirect URI belongs to one vendor in `OAUTH_DCR_TRUSTED_CLIENTS` (Claude and ChatGPT by default; override with `OAUTH_DCR_TRUSTED_CLIENTS_JSON`): then the client is verified and gets the vendor's name, re-checked on each registration update. They are pruned after `OAUTH_DCR_UNUSED_TTL_HOURS` (default 24) if never used; registration is IP-throttled with a daily instance-wide cap (429)

## Journey 29: EU Country Compliance

> Revel blocks **only** the feature a country's law makes non-compliant, only for the sales that law reaches, and only from the date it applies. Policies are per country (`src/events/compliance/policies/<cc>.py`, docs in `docs/compliance/`). Everything a frontend needs is in two read-only `compliance` objects: one **org-level** object on `GET /organization-admin/{slug}` and on the billing info, and one **event-level** object on the event detail (`GET /events/{event_id}`, the event admin detail). A refused write answers **422 `{"detail": "…"}`**, with the country named in the user's language. Shipped in #1069; the frontend work is letsrevel/revel-frontend#1001.
>
> **How the country is set.** The org's country comes from its declared VAT country (`PATCH /organization-admin/{slug}/billing-info` with `vat_country_code`), else the VAT ID prefix, else the org's city. An event held elsewhere carries its own `vat_country_code` (`PUT /event-admin/{event_id}`, along with `is_virtual`); otherwise its venue city or event city applies, falling back to the org's country. Non-EU countries are out of scope: they get the default policy (nothing restricted).
>
> **E2E fixtures** (`bootstrap_test_events` → `create_compliance_fixtures`, part of `make e2e-seed`):
> - Owner: `test.compliance@example.com` / `password123`.
> - One public, Stripe-flagged, invoicing-ready org per country: `compliance-it`, `-at`, `-hr`, `-es`, `-be`, `-pl`, `-dk`, `-us` (non-EU) and `-unknown` (no country).
> - `compliance-es-pv` (#1086): ES VAT ID, city **Bilbao** (`admin_name` "Basque Country"), so its jurisdiction is the Basque Country (`ES-PV`, TicketBAI).
> - `compliance-es-nc` (#1086): ES VAT ID, city **Pamplona** (`admin_name` "Navarre"), so its jurisdiction is Navarre (`ES-NC`, NaTicket; Spain's 2027 date).
> - `compliance-it` / event `it-club-night` has these tiers:
>   - *Door* (at the door, €10)
>   - *Bank transfer* (offline, €15)
>   - *Pay what you can (offline)*
>   - *Free entry*
>   - *Card (legacy)*: ONLINE €20, predates the gate
>   - *Card (paused)*: ONLINE, `sales_paused`
> - `compliance-it` also has a virtual event `it-online-talk` (ONLINE *Stream*), and series `it-season` with the ONLINE pass *IT Season Pass* covering `it-season-0` and `it-season-1`.
> - `compliance-at` has `at-gig-in-italy` (event `vat_country_code: "IT"`) and `at-gig-vienna`. `compliance-dk` has `dk-disco-night`. `compliance-pl` has `pl-dance-night` (ONLINE *Card*, €15).
> - `compliance-hr` has a pre-gate HYBRID **draft** invoice `COMPLIANCEHR-2026-000001`.
> - Two paid online B2B sales whose invoice was skipped (#1091), both bought by the compliance owner:
>   - `compliance-be` / event `be-business-summit`, *Card* €120: buyer "E2E Business BE", VAT ID
>     `BE0123456789` (domestic, Peppol), session `cs_e2e_compliance_be_skipped`;
>   - `compliance-pl` / `pl-dance-night`, *Card* €15: buyer "E2E Business NL", VAT ID `NL123456789B01`
>     (foreign, KSeF), session `cs_e2e_compliance_pl_skipped`.
>   - A reseed reopens them (resolution cleared), so the resolve spec can run again.
> - Pre-gate tiers and drafts can only be made through the ORM, which is why they are seeded. Everything else can also be arranged through the API above.
> - Mutating specs must restore what they change (e.g. un-pause, switch a method back).

### 29.1 Organization Country Card (Organization Owner)
- **Preconditions:** log in as `test.compliance@example.com` and open org settings → Billing.
- **Where:** `GET /organization-admin/{slug}` → `compliance` (the same object is on `GET /organization-admin/{slug}/billing-info`).
- **Expected `compliance` per org** (every object also has `region`: `""` except where noted):

  | Org | `country` | `attendee_invoicing` | `online_payment` | `offline_payment` | `notices` |
  |---|---|---|---|---|---|
  | `compliance-it` | `IT` | `allowed` | `blocked` | `allowed` | `[]` |
  | `compliance-hr` | `HR` | `blocked` | `allowed` | `allowed` | one: `hr_fiscalization` |
  | `compliance-be` | `BE` | `blocked_for_business_buyers` | `allowed` | `allowed` | `[]` |
  | `compliance-pl` | `PL` | `blocked_for_business_buyers` | `allowed` | `allowed` | one: `pl_kasa_fiskalna` |
  | `compliance-es` (before 2027-01-01) | `ES` | `allowed` | `allowed` | `allowed` | one: `es_verifactu` |
  | `compliance-es-pv` (`region: "ES-PV"`) | `ES` | `blocked` | `allowed` | `allowed` | `[]` (no `es_verifactu`: already blocked) |
  | `compliance-es-nc` (`region: "ES-NC"`, before 2027-01-01) | `ES` | `allowed` | `allowed` | `allowed` | one: `es_nc_naticket` (never `es_verifactu`) |
  | `compliance-at` | `AT` | `allowed` | `allowed` | `allowed` | one: `at_registrierkasse` |
  | `compliance-dk` | `DK` | `allowed` | `allowed` | `allowed` | one: `dk_sales_registration` |
  | `compliance-us` | `US` | `allowed` | `allowed` | `allowed` | `[]` (non-EU: show the out-of-scope copy) |
  | `compliance-unknown` | `""` | `allowed` | `allowed` | `allowed` | `[]` (show the "add your VAT ID or city" copy) |

- **UI:** the "Country rules" card with the localized country name (never the ISO code), a bullet per restriction, and the "Learn more" link to `https://docs.letsrevel.io/compliance/eu/<cc>/`.
  - `region: "ES-PV"` names the Basque Country and TicketBAI instead of Spain and Verifactu; `region: "ES-NC"` (Navarre, `compliance-es-nc`) names Navarre and NaTicket (#1086); no Verifactu text anywhere.
- **Values are effective today.** A restriction with a future start date reads `allowed` until it starts.

### 29.2 Attendee Invoicing Modes (Organization Owner)
- **Blocked (HR, PT, RO, SI, GR, HU):**
  - On `compliance-hr`, `Hybrid` and `Automatic` are disabled and `None` stays selected.
  - Forcing it with `PATCH /organization-admin/compliance-hr/invoicing` `{"mode": "auto"}` returns **422** with `detail`: "Revel can't issue invoices to your attendees in Croatia. The law there requires invoices to go through the Tax Administration's fiscalization system, and Revel isn't connected to it yet. Please issue invoices from your own invoicing software."
  - `{"mode": "none"}` always succeeds.
- **Blocked for business buyers:**
  - **BE**, domestic only: on `compliance-be` the modes stay enabled and the info notice shows. No invoice is generated for a buyer whose VAT ID is Belgian and either VIES-valid or could not be checked. Consumers, VIES-rejected IDs and foreign business buyers still get Revel's invoice.
  - **PL**, any business buyer: on `compliance-pl` the same applies to buyers with a VAT ID from **any** country that is VIES-valid or could not be checked. Consumers and VIES-rejected IDs still get Revel's invoice.
  - There is no 422 at checkout. Each skipped invoice is recorded for the owner (see [29.9](#299-invoices-to-issue-yourself-organization-owner)).
  - The VIES outcome is in the checkout billing snapshot (`vat_id_status`: `valid` / `invalid` / `unavailable` / `""`). E2E can't control VIES, so the valid / invalid / unavailable cases are backend-only. This is covered in `test_buyer_vies_status.py`.
- **ES date gate:**
  - Before 2027-01-01, `compliance-es` shows `attendee_invoicing: allowed` and the modes work. The org card carries the `es_verifactu` notice (29.7), next to the invoicing-mode selector (#1087).
  - From that date the capability reads `blocked`, the modes are refused like HR's (system name "Verifactu"), generation is skipped, and the `es_verifactu` notice is gone.
  - E2E can't move the server clock, so the flip is **backend-only** (freezegun tests in `test_policies.py` and `test_invoicing_gates.py`). E2E asserts the pre-2027 state and the notice.
- **Basque Country, blocked now (#1086):**
  - On `compliance-es-pv`, `Hybrid` and `Automatic` are disabled and `None` stays selected, as on `compliance-hr`. There is no `es_verifactu` notice.
  - Forcing it with `PATCH /organization-admin/compliance-es-pv/invoicing` `{"mode": "auto"}` returns **422** with `detail`: "Revel can't issue invoices to your attendees in the Basque Country. The law there requires invoices to go through TicketBAI (Batuz in Bizkaia), and Revel isn't connected to it. Please issue invoices from your own TicketBAI-compliant invoicing software."
  - Skipped invoices and credit notes are recorded with `policy_country: "ES"` (29.9).
- **Navarre (#1086), Spain's 2027 date, NaTicket wording:**
  - Before 2027-01-01, `compliance-es-nc` shows `attendee_invoicing: allowed`, the modes work, and the org card carries the `es_nc_naticket` notice (29.7) instead of `es_verifactu`. No Verifactu text appears anywhere.
  - From 2027-01-01 the capability reads `blocked`, and `PATCH /organization-admin/compliance-es-nc/invoicing` `{"mode": "auto"}` returns **422** with `detail`: "Revel doesn't issue invoices to attendees for organizers in Spain, Navarre included. Navarre is bringing in its own invoicing-software rules (NaTicket), and Revel isn't connected to them. Please issue invoices from your own invoicing software."
  - E2E can't move the server clock: read `attendee_invoicing` from the API and assert the branch it reports, as for `compliance-es`. The flip itself is backend-tested (`test_subdivisions.py`).

### 29.3 Ticket Tier Editor in Italy (Organization Owner)
- **Preconditions:** `compliance-it` → `it-club-night` → Tickets.
- **Up front:** the event detail has `compliance.online_payment: "blocked"` and `venue_country: "IT"`. The card / online option is disabled, with the notice linked through `aria-describedby`. Offline, bank transfer, at the door, PWYC with an offline method, and free all stay enabled.
- **Create an online tier anyway:** `POST /event-admin/{event_id}/ticket-tier` `{"name": "Card", "price": "10.00", "payment_method": "online"}` returns **422** with `detail`: "Online card payments aren't available for events in Italy. The law there requires paid tickets sold online to be issued by a ticketing system approved by the Agenzia delle Entrate, and Revel isn't approved yet. You can still sell paid tickets with payment at the door or by bank transfer, and confirm payments from your dashboard."
- **Create an offline, at-the-door or PWYC-offline tier:** 200.
- **Existing online tier (*Card (legacy)*):**
  - The banner "This tier uses online card payment…" shows, with **Change payment method**.
  - Renaming or pausing it → 200.
  - Switching it to `at_the_door` → 200.
- **Resume a paused blocked tier (*Card (paused)*):** `PUT …/ticket-tier/{tier_id}` `{"sales_paused": false}` returns **422** with the same `detail`.
  - Switching to at-the-door and then resuming → 200, in two calls or one payload `{"payment_method": "at_the_door", "sales_paused": false}`.
- **Austrian org's event held in Italy (`compliance-at` / `at-gig-in-italy`):** the event shows `compliance.online_payment: "blocked"` and `venue_country: "IT"`, while the org card says `allowed`. The tier editor reads the **event** field.
- **Italian org's virtual event (`it-online-talk`):** `compliance.online_payment: "allowed"` and `venue_country: ""`. Its online tier works.

### 29.4 Checkout Refusals (Event Attendee / Guest Attendee)
- **Authenticated:** `POST /events/{event_id}/checkout` on *Card (legacy)* returns **422** with the online-payment `detail` from 29.3. No ticket is created and `quantity_sold` stays the same.
- **Guest:** `POST /events/{event_id}/checkout/public` → the same **422**.
  - A guest whose emailed confirmation token was minted for an offline tier that the organizer later switched to ONLINE gets **422** on `POST /events/guest-actions/confirm`.
- **Series pass:** `GET /series-passes/{pass_id}/quote` for *IT Season Pass* returns `compliance.online_payment: "blocked"`, so the pass card shows "Not available online" up front and offers no card checkout. If checkout is attempted anyway, `POST /series-passes/{pass_id}/checkout` still returns **422** with the same `detail` (the inline fallback).
  - The same pass switched to `offline` (or priced at 0) reads `allowed` and checks out.
- **FE:** render `detail` (`role="alert"`) and never a generic error. The fallback copy is used only if `detail` is missing.

### 29.5 Offline Reservation in Italy (Event Attendee)
- Buy *Bank transfer* on `it-club-night` → the ticket is **PENDING** and the manual payment instructions show (see [6.4](#64-purchase--fixed-price-offline)).
- The event page shows "You'll pay the organizer directly. Your Revel ticket is a reservation; the organizer gives you the fiscal ticket."
- The owner confirms the payment in the dashboard → the ticket is **ACTIVE** and **numbered** (29.6).
- *Door* (at the door) → ACTIVE immediately (see [6.5](#65-purchase--at-the-door)).

### 29.6 Ticket Content (Event Attendee)
Every ticket PDF, Apple pass (back fields `compliance_<key>`) and Google pass (`textModulesData` ids) carries, in this order:
- `organizer`: billing name ("Compliance IT Legal Entity").
- `tax_id`: the org VAT ID ("IT12345678901"), present only when the org has a VAT ID.
- `ticket_number`: `SERIES-000123`, e.g. `COMPLIANCEIT-000001`. It is assigned when the ticket becomes ACTIVE or CHECKED_IN, so a PENDING ticket has none. It is never reused, and a cancelled ticket keeps its number.
- `issued_at`: the issue time, in the event's time zone.
- `price`: e.g. `EUR 10.00`, or **"Free"** for zero-price tickets.
- `notice`: "This ticket is not a tax invoice or receipt."
- On priced tickets for **events held in Italy**, `it_reservation`: "Reservation only: this isn't a fiscal access ticket (titolo d'accesso). The organizer issues it." It is absent on free tiers, on an Italian org's events abroad and on virtual events.

The labels and the "Free" / notice text are translated. A cached PDF or pass regenerates once the ticket is numbered.

- **Ticket emails (#1085):** the holder's `TICKET_CREATED` (active and pending), `TICKET_UPDATED` and `PAYMENT_CONFIRMATION` emails, HTML and plain text, end the ticket section with the same translated `notice` line. Staff copies of those emails do not carry it.

- **Web ticket page (FE #1001):** every `UserTicketSchema` (`GET /dashboard/tickets`, the event `my-status` tickets, checkout responses) carries `compliance_lines: [{key, label, value}]` (#1077): the same lines, in the same order, already translated. Render them generically (e.g. a `<dl>`), keyed on `key`; unknown keys must still render.
  - Buy *Door* on `it-club-night` → the ticket view lists `organizer`, `tax_id`, `ticket_number` (`COMPLIANCEIT-…`), `issued_at`, `price` (`EUR 10.00`), `notice` and `it_reservation`.
  - Get *Free entry* → `price` reads "Free" and there is no `it_reservation` row.
  - Buy *Bank transfer* → while PENDING there is no `ticket_number` / `issued_at` row; after the owner confirms the payment, both appear.
  - Wallet passes installed before #1069 don't refresh (#1074).

### 29.7 Organizer Notices (Organization Owner)
- **Notices are non-blocking:** nothing is disabled. They render as `role="status"` info next to the setting named in `applies_to`: `offline_payment` is the offline / at-the-door / bank-transfer selector; `ticket_sales` (#1067) is the ticket-tier sales settings, for rules that cover online sales too; `attendee_invoicing` (#1092) is the attendee-invoicing mode selector (Journey 29.2).
- **AT** (`compliance-at` org card; `at-gig-vienna` and also `at-gig-in-italy` event objects): key `at_registrierkasse`, message "Payments you take at the door go through your own registered cash register (Registrierkasse) once you pass the legal thresholds. Revel's online sales are exempt."
  - A non-Austrian org's event held in Austria also gets it.
- **DK** (`compliance-dk`, organizer established in Denmark only): key `dk_sales_registration`, message "If your business must record sales digitally (for example cafés, bars and discos), record your Revel ticket and door sales there too."
- **PL** (`compliance-pl` org card and `pl-dance-night` → Tickets, next to the tier sales settings; also any event held in Poland, whoever organizes it): key `pl_kasa_fiskalna`, `applies_to: ticket_sales`, message "Admission sold to consumers for discos, dance halls, amusement and theme parks, and circus performances must be recorded on your own fiscal cash register (kasa fiskalna), even when paid online. For other events, the online-payment exemption applies only if your records link each payment to its sale."
- **Where Revel can't issue attendee invoices** (`applies_to: attendee_invoicing`, #1092), shown next to the invoicing-mode selector, which stays on `None` as in 29.2. Each reaches the same sales as that country's invoicing block:
  - **HR** (`compliance-hr` org card and `hr-concert`; organizers established in Croatia only, so a foreign org's event in Croatia gets none): key `hr_fiscalization`, message "Revel can't issue your attendee invoices. In Croatia, invoices to consumers must be fiscalized in real time with the Tax Administration (Porezna uprava). If this applies to you, issue and fiscalize them from your own software."
  - **SI** (organizers established in Slovenia and any physical event held there): key `si_furs`, message "Revel can't issue attendee invoices where Slovenian rules apply: invoices paid by card or online must be verified with FURS in real time. FURS treats card payments, and online payments paid out to you in batches (as Stripe usually does), as cash payments. If you must issue invoices, issue a FURS-verified invoice for every paid sale from your own software, even with attendee invoicing turned off."
  - **GR** (organizers established in Greece, VAT prefix `EL` included, and any physical event held there): key `gr_mydata`, message "Revel can't issue attendee invoices where Greek rules apply: receipts and invoices must be transmitted to AADE's myDATA. If you must issue Greek documents, issue them from your own software, a certified e-invoicing provider or AADE's free tools (timologio, myDATAapp). Invoices to Greek businesses must be e-invoices issued through a provider or AADE's tools: since 2 March 2026 if your 2023 gross revenue was over €1 million, otherwise from 2 November 2026 (with a phase-in until 31 January 2027 if you file the declaration in time)."
  - **HU** (organizers established in Hungary and any physical event held there): key `hu_nav`, message "Revel can't issue attendee invoices where Hungarian rules apply: invoices from invoicing software must be reported to NAV Online Számla in real time. If this applies to you, issue a receipt (nyugta) or invoice for every paid sale from your own system. Since 1 September 2026, data on receipts not issued by an online or e-cash register must also be reported to NAV."
  - **ES, until 2026-12-31** (`compliance-es` org card; organizers established in Spain only, gone from 2027-01-01 when the block starts; **not** shown to Basque organizers like `compliance-es-pv`, who are blocked already, and replaced by `es_nc_naticket` in Navarre): key `es_verifactu`, message "From 1 January 2027, Revel stops issuing attendee invoices for organizers in Spain, because it can't meet Spain's invoicing-software rules (Verifactu), which start applying in 2027. If you use attendee invoicing, set up your own invoicing software before then."
  - **Navarre, until 2026-12-31** (`compliance-es-nc` org card; replaces `es_verifactu` for Navarre organizers): key `es_nc_naticket`, `applies_to: attendee_invoicing`, message "From 1 January 2027, Revel stops issuing attendee invoices for organizers in Spain, Navarre included. Navarre is bringing in its own invoicing-software rules (NaTicket), and Revel won't be connected to them. If you use attendee invoicing, set up your own invoicing software before then."
  - SI, GR and HU have no seeded org; E2E covers the placement with `compliance-hr`, the rest is backend-tested (`test_organizer_notices.py`).
- **Other countries:** `notices: []`.

### 29.8 Invoices That Can No Longer Be Issued (Organization Owner)
- **Preconditions:** `compliance-hr` → Attendee invoices → draft `COMPLIANCEHR-2026-000001`.
- **Issue:** `POST /organization-admin/compliance-hr/attendee-invoices/{invoice_id}/issue` returns **422** with the HR invoicing `detail` from 29.2. The draft stays DRAFT.
  - Static helper text: "This invoice can't be issued from Revel anymore. Issue it from your own invoicing software."
- **Up front (#1091):** the draft in `GET /organization-admin/compliance-hr/attendee-invoices` (and the detail) carries `issue_blocked_reason` with the same HR `detail` text; it is `""` for drafts that can be issued and for non-drafts. Show it next to the disabled **Issue** button instead of letting the owner hit the 422.
- **Credit notes** (docs only, not testable without Stripe refunds): when an issued invoice's refund falls under a gate (e.g. Spanish invoices refunded from 2027), Revel skips the credit note and records it under *Documents to issue yourself* (29.9), linked to the invoice (`invoice_number`). A refund on a sale whose invoice was skipped is recorded as a skipped credit note too (`parent_id`). The organizer also learns of the refund via `TICKET_REFUNDED`, and of the skip through the daily `FISCAL_DOCUMENT_SKIPPED` digest (29.9).
- **Idempotency:** an invoice that already exists for a checkout is returned as-is even if the gate would now refuse it.

### 29.9 Invoices to Issue Yourself (Organization Owner)
- **Preconditions:** log in as `test.compliance@example.com`; open `compliance-be` → Attendee invoices → *Documents to issue yourself* (then the same on `compliance-pl`).
- **List:** `GET /organization-admin/compliance-be/skipped-fiscal-documents` returns one row:
  - `kind: "invoice"`, `reason_code: "b2b_e_invoicing"`, `policy_country: "BE"`, and `reason` with the Peppol text from `DOMESTIC_B2B_INVOICING_BLOCKED_MESSAGE` (translated as of when the skip was decided);
  - `event_name: "BE Business Summit"`, `buyer_name: "E2E Business BE"`, `buyer_vat_id: "BE0123456789"`, `buyer_vat_id_status: "valid"`;
  - `total_gross: "120.00"`, `total_net: "100.00"`, `total_vat: "20.00"`, `currency: "EUR"`, plus `line_items` and `vat_breakdown`;
  - `ticket_ids` (one), `stripe_session_id`, `resolved_at: null`, `external_reference: ""`.
  - On `compliance-pl` the row has `policy_country: "PL"`, the KSeF text and `buyer_vat_id: "NL123456789B01"` (any business buyer).
- **Filters:** `kind` (`invoice` / `credit_note`), `reason_code`, `event_id`, `resolved` (`true` / `false`) and `search` (buyer name, email, VAT ID, event name). Paginated like the other admin lists.
- **Resolve:** `POST …/skipped-fiscal-documents/{id}/resolve` `{"external_reference": "PEPPOL-2026-0042"}` → 200 with `resolved_at` set and the trimmed reference. A blank reference → **422**. Resolving again updates the reference. With `resolved=false` the row is gone; with `resolved=true` it is back.
- **Owner only:** staff, even with `manage_tickets`, get **403** on both endpoints. The FE hides the section for non-owners.
- **Ticket list:** `compliance-be` → `be-business-summit` → Tickets: the seeded sale has `invoice_skipped: true` (every other ticket `false`); `?invoice_skipped=true` lists only those. Staff with `manage_tickets` see the flag, which is how they find these sales without the owner-only list. Show a badge such as "Invoice to issue yourself".
- **Revenue report:** the XLSX has a sheet *Documents to issue yourself* with one row per document decided in the period (date, document, reason, country, event, buyer, VAT ID and status, VAT rates, net / VAT / gross, currency, corrected invoice, session, resolved date and reference), and a note under the rows. The Transactions sheet now ends with `stripe_payment_intent_id`, and `buyer_country` is the buyer's VAT country.
- **Daily digest `FISCAL_DOCUMENT_SKIPPED` (#1073):** every day at 07:00 UTC (beat task `events.notify_skipped_fiscal_documents`) each organization with new rows gets one notification, then the rows are stamped (`notified_at`) so they are never sent twice.
  - Recipients: the owner and staff with `manage_tickets`. Not transactional: it follows the digest cadence and can be muted per type.
  - Context: `document_count`, `invoice_count`, `credit_note_count`, `invoice_totals` and `credit_note_totals` (gross per currency, e.g. `["EUR 120.00"]`), `items` (the 10 most recent: `kind`, `event_name`, `buyer_name`, `buyer_vat_id`, `amount`, `policy_country`, `tickets_url`), `more_count`, `is_owner` and `action_url`.
  - `action_url`: the owner gets `/org/{slug}/admin/billing/skipped-documents`; staff get the first item's ticket list, `/org/{slug}/admin/events/{event_id}/tickets?invoice_skipped=true` for invoices.
  - E2E: the seeded rows are reset to un-notified on reseed; the digest itself is backend-only (`test_skipped_fiscal_documents_digest.py`). The in-app item renders its title and markdown body like any other notification.
- **What creates rows (backend-only, no Stripe in E2E):** the skip at invoice generation (BE domestic B2B, PL any B2B, the fiscalized countries, ES from 2027), a credit note refused on an issued invoice, and a refund on a sale whose invoice was skipped. Covered by `test_skipped_fiscal_documents.py`.

---

## Cross-Cutting Concerns

### Internationalization
- UI available in: English, German, Italian, French
- User sets language preference (`en`/`de`/`it`/`fr`)
- Emails sent in user's preferred language
- Legal content localized

### Accessibility
- WCAG 2.1 AA compliance required
- Keyboard navigation
- Screen reader support
- Color contrast ratios enforced

### Mobile-First Design
- Responsive layouts
- Touch-friendly interactive elements
- Mobile-optimized ticket display and check-in

### Error States & Edge Cases
- Network errors → appropriate retry/error messages
- Sold-out tiers → clear messaging, waitlist option
- Expired/used-up tokens → **410 Gone** with distinct messages ("expired" vs "used up"), enabling contextual re-request UI
- Failed payments → ticket remains PENDING, retry option
- Concurrent purchases → atomic locking prevents overselling
- Rate limiting → appropriate error messages for throttled requests

### Global Banning (Platform Admin)
- Platform administrators can ban by email, domain, or Telegram username
- Email ban: blocks registration and deactivates existing account
- Domain ban: blocks all emails from that domain, deactivates matching accounts async via Celery
- Telegram ban: blocks Telegram-linked accounts
- Auto-linking: new registrations and Telegram connections checked against global ban list
- Banned users receive `ACCOUNT_BANNED` notification before deactivation
- A ban also revokes the banned user's app tokens **and deactivates the OAuth apps they own**, so every other user of those apps loses access too ([Journey 28.4](#284-connections-ending-without-the-user-acting))

### Feature Flags
Configured via environment variables. The anonymous `GET /version` returns a `features` object so clients can hide gated UI instead of letting users hit a 403/404.
- `FEATURE_LLM_EVALUATION`: Gates LLM-based questionnaire evaluation (when disabled, LLM evaluation is skipped)
- `OIDC_PROVIDERS` (not a `FEATURE_*` flag, but the same opt-in idea): lists the OpenID Connect providers users can sign in with; exposed on `GET /version` as `sso_providers`. Replaced `FEATURE_GOOGLE_SSO`.
- `FEATURE_MALWARE_SCAN` (default on): when off, uploads skip the ClamAV scan and are marked clean
- `FEATURE_TELEGRAM` (default on): when off, Telegram delivery is dropped and the linking endpoints 404
- `FEATURE_ORGANIZATION_CREATION` (default on): when off, `POST /organizations/` returns 403 for non-staff (single-org instances); staff/superusers bypass
- `FEATURE_OBSERVABILITY` (renamed from `ENABLE_OBSERVABILITY`, which still works as a deprecated alias for one release)
- `OIDC_SIGNING_KEY_PATH` + `OAUTH_ISSUER` (credential presence, not a `FEATURE_*` flag): switch the OAuth/OIDC provider on. With no key every provider route is a 404; a key without an issuer fails the `oauth.E001` system check
- `/version` exposes a subset to clients: `organization_creation`, `telegram`, `llm_evaluation`, `oauth_provider`, plus `referral_applications` (from `SiteSettings.referral_applications_enabled`, not an env flag)

### Self-Hosting
- The backend boots and runs on a self-hosted box **without** ClamAV, Telegram, or the full geo dataset, tailored via the feature flags above
- Cities-CSV fallback to a bundled `worldcities.mini.csv` so a fresh container doesn't crash-loop on the city-load migration
- `provision_stripe_webhooks --format json` for machine-readable webhook setup; dedicated self-hosting docs section
- `bootstrap_admin` interactive first-run command: creates the initial superuser (username pinned to the email, matching public-API accounts) and the first organization, then prints admin-panel and frontend URLs
- The platform host's own Stripe account can be bound to a single organization (superuser admin action), letting the host sell tickets directly

### UNLISTED Visibility
- Organizations and events can be set to UNLISTED
- Accessible via direct link (treated as publicly accessible)
- Hidden from browse/search/discovery listings for non-owners
- Useful for soft launches, invite-link-only events, or events not ready for public discovery

### Demo Mode
- Login page has demo account selector
- Pre-seeded data: 13 users, 2 orgs, 13+ events
- Allows exploring platform without real account

---

## Gap-Fill Interview Questions

The following questions represent gaps in my understanding that I could not resolve from code alone. Answering these will complete the user journey map and produce better test cases.

### Product Vision & Positioning

1. **Elevator pitch**: How would you describe Revel in one sentence to someone who's never heard of it? What problem does it solve that Eventbrite/Luma/Meetup don't?

2. **Target communities**: The marketing pages mention queer events, kink events, and community-first organizing. Are these the primary audiences? Are there others?

3. **Revenue model**: Is Revel monetized via platform fees on ticket sales? Are there plans for subscription tiers for organizations?

### Event Type Matrix

4. **What are the canonical event configurations you want tested?** For example:
   - Public free RSVP event (simplest case)
   - Public ticketed event with Stripe payments
   - Members-only RSVP event
   - Private event with invitation-only access
   - Event with mandatory questionnaire (automatic evaluation)
   - Event with questionnaire (manual review)
   - PWYC ticketed event
   - Event with potluck coordination
   - Event with assigned seating
   - Recurring event in a series
   - Event with waitlist
   - Event with guest checkout enabled
   - Any other combos I should be testing?

5. **What combinations are impossible/invalid?** For example, can a PRIVATE event also have can_attend_without_login=True? Can a free tier have ONLINE payment?

### User Experience Details

6. **What happens on the event page when a user is NOT eligible?** Does the UI show a specific wizard/flow guiding them through remaining steps (e.g., "Step 1: Complete questionnaire → Step 2: RSVP"), or just a single blocking message?

7. **Invitation flow from the attendee's perspective**: When a user receives a direct invitation email, what does the link point to? The event page directly? A special claim page? What do they see?

8. **RSVP change behavior**: After RSVP YES, when the user changes to NO, is there a confirmation dialog? Does it mention potluck items being released?

9. ~~**Ticket cancellation**: Can users cancel their own tickets? Under what conditions? Is there a refund flow for Stripe payments?~~ **Resolved (v1.50.0)** — opt-in per tier (`allow_user_cancellation`, `cancellation_deadline_hours`, snapshotted `refund_policy`); self-service `cancel` + `cancellation-preview` endpoints; Stripe refunds for online tickets. See [Journey 6.12](#612-cancel-ticket--refund-self-service). Remaining UX question: is there a confirmation dialog, and does it surface the live refund quote inline?

10. **Guest checkout UX**: For `can_attend_without_login=True` events, what does the guest see? A simplified form? Are they encouraged to create an account afterward?

### Organization Admin UX

11. **Dashboard overview**: What metrics/stats does the org admin dashboard show? Revenue? Attendee counts? Recent activity?

12. **Check-in interface**: Is there a dedicated check-in page/mode? QR scanner? Search by name? What does the staff member see after scanning?

13. **Questionnaire builder UX**: Is it a drag-and-drop interface? Can you preview the questionnaire as an attendee would see it?

14. **Announcement drafting**: Can announcements include rich text/Markdown? Are there templates? Can you schedule sends?

### Moderation & Safety

15. **Blacklist notification**: When someone is blacklisted, do they receive a notification? Or do they only discover it when trying to access an event?

16. **Whitelist request visibility**: Can the user see the specific blacklist entry that triggered their block? Or just "you may be on a restricted list"?

17. **Moderation audit trail**: Is there a log of who blacklisted whom and when? Who approved/rejected whitelist requests?

### Notifications & Communication

18. **Which notification types are most critical to test E2E?** i.e., which ones drive user action (invitation emails, ticket confirmations, questionnaire results)?

19. **Telegram bot**: What commands/conversations does the bot support? Is it just notification delivery, or can users interact (RSVP via Telegram, etc.)?

20. **Digest email**: What does a digest email look like? Is it just a list of notification titles, or full content?

### Technical / Testing

21. ~~**Demo mode**: Should E2E tests use the seeded demo data, or create their own test data via API calls? Is there a test seed script?~~ **Resolved (2026-07-07)** — hybrid: tests run against a local backend in `DEMO_MODE` loaded with the deterministic `bootstrap_events` dataset (13 users / 12 events; see `src/events/management/commands/README.md`), logging in via the demo-account dropdown. Read-only journeys assert against seeded fixtures; mutating journeys either revert their own state or create their own data through the UI (as the recurring-series spec already does). `manage.py reset_events` (demo-mode-only) is the recovery hatch. Note: `make seed` is the *randomized* faker seeder — not for E2E.

22. ~~**Stripe testing**: For payment E2E tests, should we use Stripe test mode? Are there test card numbers configured?~~ **Resolved (2026-07-07)** — Stripe checkout E2E is deferred (needs test mode + webhook forwarding in the loop). Paid flows are covered via **offline / at-the-door tiers** (PENDING → staff confirms → ACTIVE) and free tiers first; online Stripe checkout becomes its own later effort.

23. **Email testing**: Is there a Mailhog/Mailpit instance in dev for intercepting emails? How should E2E tests verify email content?

24. **File uploads**: For questionnaire file uploads, should E2E tests actually upload files? What about ClamAV scanning in test environments?

25. **Rate limiting**: Should E2E tests account for rate limiting, or is it disabled in test environments?

26. ~~**Feature flags**: Which features are behind flags that might affect test scenarios? (Google SSO is one — any others?)~~ **Resolved (v1.64.0)** — `FEATURE_GOOGLE_SSO`, `FEATURE_LLM_EVALUATION`, `FEATURE_MALWARE_SCAN`, `FEATURE_TELEGRAM`, `FEATURE_ORGANIZATION_CREATION`, `FEATURE_OBSERVABILITY`. The client-visible subset is on `GET /version`. See [Cross-Cutting → Feature Flags](#feature-flags). Open question: which flag combinations should the E2E matrix actually exercise?

### New Capabilities (added since v1.47.0)

31. ~~**Membership subscriptions**: Phase 1 is OFFLINE/staff-managed. What's the intended member-facing UX today — read-only "your subscription" cards, or any self-service actions? When does online/auto-renew billing land?~~ **Resolved (v1.72.x)** — ONLINE (Stripe) self-service shipped: subscribe with in-page payment sheet, cancel (immediate/at-period-end), change plan (prorated upgrade / scheduled downgrade), billing portal, and self-service revival for ONLINE plans; OFFLINE stays staff-managed. See [Journey 23](#journey-23-membership-subscriptions). Remaining UX question: where do "sold out" / "sales paused" states surface besides the org page (dashboards? email CTAs)?

32. **Polls**: What's the primary use case — event feedback, community decisions, both? Are polls surfaced on the public org/event page, or member-dashboard only? Which anonymity defaults should E2E assert?

33. **Recurring events**: For E2E, should we test the full generation lifecycle (create rule → materialize → drift after cadence change), or treat occurrences as ordinary events once generated?

34. **Advanced waitlist offers**: What does the offer notification + accept flow look like to the user? Is there a countdown UI for the offer expiry window?

35. **Revenue & VAT reporting**: Is the downloadable ZIP report something to verify E2E (download + open), or is asserting the live `/revenue` endpoint sufficient? Any locale/currency combos that must be covered?

36. **Open-ended events**: How should the frontend render `is_open_ended` (e.g. "Ongoing" badge, hidden end time)? Anything special for ICS/Wallet expectations in tests?

### Prioritization

27. ~~**If you could only write 10 E2E test suites, which user journeys would they cover?** Rank by business criticality.~~ **Resolved (2026-07-07)** — agreed priority (happy paths first, unhappy where cheap):
    - **P0**: auth (login/logout, registration → check-email; unhappy: bad creds, weak password) · guest discovery (browse/filter, event detail, org page) · RSVP flow (YES → attendee view → change to NO, potluck auto-release) · free-tier ticket (purchase → dashboard) · organizer create-event (draft → open → publicly visible, with free tier)
    - **P1**: invitation-token claim · questionnaire fill → auto-eval → RSVP unlocked · guest RSVP · member management · announcements · dashboard facets
    - **P2**: offline payment confirm · discount codes · waitlist · self-service cancellation · unhappy paths (sold out, deadlines, ineligible)

28. **Are there any known broken flows or flaky areas that should be tested first?**

29. ~~**What existing Playwright tests exist on the frontend?** Are there page objects already defined?~~ **Resolved (2026-07-07)** — 8 specs in `revel-frontend/tests/e2e/` (~1030 lines): 2 CSP/FOUC regression tests (brand, dark-mode), and 6 journey smokes (login-navbar, polls admin + voter, recurring-series dashboard, duration-input, subscriptions) that run against a **demo-seeded local backend** via the demo-account dropdown (`alice.owner@example.com`, `charlie.member@example.com`, org `revel-events-collective`). **No shared infrastructure exists**: no page objects, no fixtures, no `storageState` auth setup — login helpers are copy-pasted per spec, and the `E2E_ADMIN_AUTH`/`E2E_MEMBER_AUTH` gates reference a fixture that was never built (those specs always skip). E2E is not wired into CI.

30. **Do you want tests for all three languages, or just English?**

---

## E2E Test Strategy (agreed 2026-07-07 — implemented)

> **Status (2026-09):** implemented in `revel-frontend/tests/e2e/` — one `journeys/jNN-*/` directory per journey here (Journey 19 seating specs live in j06/j07/j08/j10), ~650 tests on Chromium + Mobile Chrome, driven by `make e2e` in `revel-frontend` against this backend (`make e2e-seed` + `run-e2e-daemon`). Stripe checkout is no longer deferred: paid flows run through hosted Checkout with `stripe listen` forwarding webhooks. The bullets below are the original agreement, kept for history; `revel-frontend/tests/e2e/README.md` is the current environment contract.

- **Where tests run**: locally first, against a dev backend (`make run`) in `DEMO_MODE` with the `bootstrap_events` dataset; frontend via Playwright's build+preview `webServer` (`PUBLIC_API_URL=http://localhost:8000`). Specs keep the existing self-skip guard when no demo backend is reachable. CI wiring is a deliberate follow-up (compose up Postgres/Redis + backend, run `bootstrap_events`, then Playwright) — nothing in the contract blocks it.
- **Browsers**: journey specs run on **Chromium + Mobile Chrome** only; the FOUC/CSP regression specs keep the full 5-project matrix.
- **Payments**: Stripe checkout deferred; paid flows via offline/at-the-door tiers (see Q22).
- **Data discipline**: read-only journeys use seeded fixtures; mutating journeys revert their own state or create their own data through the UI (see Q21).
- **Infra**: kept minimal for now — extract the copy-pasted demo-login helper into one shared module when the next spec lands; page objects / `storageState` personas come after the journey suites prove the shape.

## Next Steps

1. Answer the remaining gap-fill questions above
2. Update this document with answers
3. Derive concrete Playwright test suites from each journey (per the agreed P0/P1/P2 ranking in Q27)
4. Implement per the E2E Test Strategy section — run contract first, then P0 suites in order
