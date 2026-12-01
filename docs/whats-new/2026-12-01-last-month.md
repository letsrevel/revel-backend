# What's New — November 1 to December 1, 2026

A month for clubs, associations and anyone who runs a community on Revel. The new **Members area**
brings a legal **member register**, **day memberships** sold as tickets, **calendar-aligned plans**
and **private organizer notes**. **Series passes** got safer and clearer, **delayed payments** (such
as SEPA debit) now confirm the ticket when the money arrives, and the **whole interface is
translated into all six languages**. Deploys are also easier and safer for people who self-host.

## 👥 Memberships & Clubs

- **One Members area.** The organization admin now has People, Applications, Tiers, Subscriptions,
  Payments, Staff and Invite links in one place. The old register URL redirects there.
- **A legal member register.** Each organization keeps a register of membership periods. It stays
  when a member deletes their Revel account, so your records stay complete (`MembershipRecord`).
  Merging entries keeps the earliest valid start date.
- **Day memberships.** A ticket tier can grant a membership for the day of the event. A one-click
  event preset sets this up for clubs, and door scanning shows the membership at check-in
  (`grants_membership_tier`, temporary membership tiers).
- **Calendar-aligned plans.** All members can renew on the same date: the 1st of each month, or the
  1st of a chosen month each year. Plan cards show the price of the first period.
- **Invite people into membership.** Staff invite an existing account, which joins after it
  accepts. Staff can resend or withdraw pending invitations on the People page.
- **Offline-paid memberships.** Tiers paid by bank transfer or cash can now be joined or applied
  for in the app, and members see how to pay their renewal on `/account/memberships`.
- **Manage payments by hand.** Staff can edit or void a manual payment, back-date a first payment
  and move an offline or free subscription to another plan.
- **Non-member ticket tiers.** Limit a tier to people who are not members of chosen tiers
  (`purchasable_by=non_members`). Members get a clear refusal and a way to pick another tier.
- **Private organizer notes.** Keep one private note per member or attendee. The door scanner shows
  it as a "Staff note" before check-in.
- **Clearer waiting states.** A members-only event now says "Questionnaire under review" instead of
  offering "Join" again, and you return to the event after joining.
- **A guide for registered associations (Vereine)** on running membership in Revel.

## 🎟️ Events, Series & Tickets

- **Series passes follow the same rules as tickets.** A pass respects each event's purchase rules
  and capacity, and can cover events with admission questionnaires, which buyers answer before they
  pay. A series pass buyer who was on a waitlist leaves it when the pass gives them a ticket.
- **Warnings for settings that are probably unwanted.** The event editor and ticketing tab flag
  things such as an open waitlist with no capacity limit, deadlines after the event end, or a
  public event that accepts no invitation requests.
- **Unlisted organizations.** Anyone with the link opens the profile, but it stays out of search
  and browse. Profiles that are not public are also kept out of search engines.
- **RSVP-only events never sell tickets.** This removes a source of confusing VAT warnings.
- **Better calendars.** Times show in the event's own timezone, weeks and months follow the event's
  local date, and the popup shows the full description and end date of multi-day events.
- **Tags ignore letter case** and a leading `#`, so `Fun` and `fun` are one tag everywhere.
- **Browse and filters.** The most used tags come first, the location filter shows your city,
  "Clear filters" works for every filter, and the organization page lists upcoming events soonest first.
- **Scanner fix.** A ticket that is not found at check-in now restarts the camera and shows an error.
- **Account deletion is clearer.** Tickets and passes for upcoming events stay valid and keep the
  holder's name and email. Staff can still blacklist such a holder.

## 💳 Payments, Refunds & VAT

- **Delayed payment methods work.** When Stripe reports a payment as paid later, the tickets and
  series passes are confirmed if the reservation is still held. A payment that arrives after the
  reservation expired is refunded in full. Stripe webhooks now sync by themselves after a release.
- **Honest refund status.** A refund counts as returned money only when Stripe confirms it. A
  failed refund is flagged to staff, who get "Refund failed" notifications.
- **Series pass price after a cancellation.** A cancelled event no longer stops sales of a pass
  that covers it. The price drops by one pro-rata step, as for an event that has started.
- **VAT ID checks.** A saved VAT ID that is not validated yet has a "Validate again" button, and
  the form says what happened when VIES is down. Tiers that still charge VAT are listed while you
  declare a small-business scheme.
- **A voided membership payment** can no longer be refunded or counted as revenue.

## 🔔 Notifications & Comms

- **Emails arrive in the recipient's language.** Background emails used to go out in English even
  though their templates were translated.
- **A new notification** tells you when an organization links its member register entry to your
  account after you verify your email.
- **Cleaner plain-text emails.** Names such as `Rock & Roll` no longer show HTML codes.
- **Platform admins** get a daily recap with platform revenue on the admin dashboard.

## 🌍 Languages, Accessibility & Interface

- **The whole interface is available in six languages**, including server error messages, page
  titles, shared-page descriptions and notification names.
- **Expired links explain themselves.** Verification, reset, deletion and unsubscribe links say
  whether they expired or are invalid, and offer a way forward.
- **Account pages share one navigation**, one width and one filter bar for tickets, RSVPs and
  invitations. Hover and focus states use a soft neutral tint, not the error red.
- **Accessibility.** "Skip to content" is the first Tab stop, the mobile menu traps focus, and
  screen readers skip warnings that vanish at once.
- **Sign-in links** return you to the page you were on.

## 🌍 Self-hosting & Infrastructure

- **Raspberry Pi and ARM servers.** Both Docker images are now published for `amd64` and `arm64`.
- **Deploy one exact version.** `./deploy.sh <tag>` deploys the version you name.
- **One-time post-deploy tasks.** Releases can now run follow-up steps once per instance
  (`manage.py run_post_deploy`, on by default), so there are fewer manual steps after an upgrade.
- **Maintenance.** We applied a round of security updates, and made the production stack safer to
  deploy and easier to watch, with new alerts for failed refunds.

## 🛠️ Under the Hood

- **Stable API names.** OpenAPI operation IDs no longer carry a random suffix, so generated clients
  keep stable type names. Run `pnpm generate:api` once.
- **Fewer errors under load.** Many races (simultaneous cancels, refunds, deletes and series pass
  purchases) now end in a clear `409` instead of a `500`.
- **Faster pages.** Lighter queries for eligibility checks and city lookups, and higher default
  API rate limits for visitors on shared Wi-Fi.
- **Safer uploads.** New images are stored under random names and unused files are cleaned up.
- **Removed.** The four old single-tier checkout endpoints and the direct "add member" endpoint.
  Use the cart checkout and member invitations.

**📋 Full changelogs:** [Backend](https://github.com/letsrevel/revel-backend/blob/main/CHANGELOG.md) · [Frontend](https://github.com/letsrevel/revel-frontend/blob/main/CHANGELOG.md)
