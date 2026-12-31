# Member Register & Day Memberships

The **member register** is an organization's legal log of membership periods. Each row (`MembershipRecord`) says that one person was a member of one organization, at one tier, from one date to another. It is separate from the access row (`OrganizationMember`), which only says what a person may do *now*. Records outlive their account, their tier and the questionnaire submission that justified them, so an organization can answer "who was a member on date X, and what did they accept?" years later.

This page covers the data model, how records are created and closed, linking account-less entries to accounts, **day memberships** (temporary tiers granted by tickets), private organizer notes, the admin API and the background tasks.

!!! note "Two layers, one direction"
    `OrganizationMember` is the source of truth for access; the register **mirrors** it. Changing a member's status or tier through [membership subscriptions](membership-subscriptions.md), applications, tokens or staff actions updates the access row, and a single `post_save` receiver opens or closes the matching record. Staff never edit the register to change access; edits to a record that backs a live member are refused or routed through the member.

---

## Data model

All in `src/events/models/membership_record.py` (migration `0140_membershiprecord`; `0141_backfill_membership_records` backfills existing members).

### `MembershipRecord`

| Field | Notes |
|---|---|
| `organization` | FK, CASCADE. |
| `user` | FK, **SET_NULL**, nullable. Cleared when the person deletes their account, or for entries that were never linked. A record without a user grants nothing. |
| `full_name`, `email` | **Snapshots**, not live references: the legal name (first + last, else display name, truncated to 255) and the address at the time. `email` is a plain `CharField` so saving never rejects a stored address. They are what remains after the account is gone. |
| `kind` | `standard` (a normal membership) or `temporary` (a [day membership](#day-memberships)). |
| `tier`, `tier_name` | FK (SET_NULL) plus a name snapshot, so deleting or renaming a tier does not rewrite history. |
| `valid_from`, `valid_until` | Half-open period. `valid_until` NULL means open. A check constraint forbids `valid_until < valid_from`. |
| `ended_reason` | `cancelled`, `expelled` (banned), `removed`, `revoked` (a day membership withdrawn) or `tier_changed`. |
| `source` | Why the record exists: `application`, `staff`, `token`, `subscription`, `ticket`, `manual`, `import` or `backfill`. |
| `ticket`, `event`, `subscription` | Provenance FKs (SET_NULL). `ticket` is unique when set (one day record per ticket). |
| `questionnaire_submission`, `accepted_at`, `questionnaire_name` | Acceptance evidence: the submission the person made, when, and the questionnaire's name, kept even if the submission is deleted. When `acceptance_method` is set, `accepted_at` is the check-in time and there is no questionnaire. |
| `acceptance_method` | Nullable. `check_in`: the person showed their own code. `check_in_staff`: staff confirmed the person. Null: all other records. Only [day memberships for other people](#day-memberships-for-other-people) set it. |
| `accepted_checkboxes` | For a day membership: a copy of the [checkbox answers](checkboxes.md) of the purchase, see [Day memberships](#day-memberships). |
| `created_by` | The staff member for manual entries. |
| `invite_token`, `invited_at`, `duplicate_claimant`, `linked_via`, `linked_at` | Linking state, see [Linking](#linking-entries-to-accounts). `invite_token` is never serialized. |
| `merged_into`, `merge_prior_valid_from` | Reconciliation state, see [Merging](#merging-and-unlinking). |

Constraints: `unique_open_standard_record_per_user` (at most one open STANDARD record per `(organization, user)`), `membership_record_valid_range`, `unique_membership_record_ticket`. Query helpers on `MembershipRecordQuerySet`: `open()`, `unlinked()`, `unmerged()`, `active_on(instant)` (non-revoked, unmerged, covering the instant), `active_during(start, end)` (overlaps a window; zero-length periods cover nothing) and `ended()`.

### `MembershipTier.kind`

`MembershipTierKind` is `STANDARD` or `TEMPORARY`. Temporary tiers exist only to be granted by tickets, and the code treats them as a different species:

- No members: `OrganizationMember.clean()` rejects them, and `MembershipTier.objects.standard()` is what member-facing and member-management code queries.
- No applications: the `/join-eligibility` and `/apply` controllers resolve tiers through `standard()`, so a temporary tier id is a 404; `OrganizationMembershipRequest.clean()` rejects them too.
- No plans: `MembershipSubscriptionPlan.clean()` rejects them.
- No organization tokens: `OrganizationToken.clean()` ("A temporary tier cannot be granted by a token").
- No membership questionnaire or approval policy on the tier itself.
- Not usable to gate or exclude buyers: `TicketTier.restricted_to_membership_tiers` and `excluded_membership_tiers` reject them, since nobody holds one on an access row.
- Not targetable by announcements (`announcement_service._resolve_target_tiers`) or by poll tiers (`poll_service` queries `standard()`).

### `TicketTier.grants_membership_tier`

A ticket tier may name a temporary tier of the same organization to grant. `TicketTier.clean()` enforces: the granted tier is `TEMPORARY` and in the event's organization; `purchasable_by` is **not** `MEMBERS` or `INVITED_AND_MEMBERS` (a membership cannot be gated behind membership); and `max_tickets_per_user` is 1 to 10 (`DAY_MEMBER_MAX_PERSONS_PER_TIER`; empty is refused). A limit above 1 lets a buyer get [day memberships for other people](#day-memberships-for-other-people). Tiers that grant a membership are also not synced to external listing platforms, because a sale there creates no Revel ticket (see [ADR-0017](../adr/0017-platform-listings-provider-protocol.md)).

---

## How records are created and closed

| Source | Mechanism |
|---|---|
| **Access-row changes** | `member_register_service.mirror_member`, called from the `OrganizationMember` `post_save` receiver. ACTIVE and PAUSED keep exactly one open STANDARD record (a tier change closes it as `tier_changed` and opens a successor that inherits source, evidence and subscription); CANCELLED closes it as `cancelled`; BANNED closes it as `expelled`. `AWAITING_PAYMENT` opens nothing (the person is not a member until the first payment); if an entry was open, it closes as `cancelled`. |
| **Describing why** | Callers wrap the write in `member_register_service.record_source(source, questionnaire_submission=...)`: `application` (with the applicant's submission as evidence), `token`, `subscription`, `staff`. With no block the source defaults to `staff`. `suppress_mirror()` skips mirroring inside a block. |
| **Tier deletion** | Deleting a tier SET_NULLs members with a bulk update that fires no signal, so `reopen_for_tier_deletion` closes and reopens the affected records without a tier, in the same transaction. |
| **Manual entries** | Staff add account-less STANDARD entries by hand (`source=manual`), e.g. members who predate the platform. |
| **Day memberships** | Created from tickets by `day_membership_service` (`source=ticket`). For [another person](#day-memberships-for-other-people), only the check-in creates the record. |
| **Backfill** | `0141_backfill_membership_records` gave every existing `(organization, user)` pair a record (`source=backfill`, starting at the member's `created_at`). Bans placed on strangers (no tier, no application, no subscription) are skipped. It is idempotent. |

When the register is about to open a *new* STANDARD record for an access row, it first tries `adopt_unlinked_record`: an account-less open entry with the same verified email (`iexact`, never a guest or unverified address, never future-dated) is linked instead, so migrating members do not get duplicates. Staff are notified (`STAFF_MEMBER_RECORD_AUTO_LINKED`). Adoption has no [name check](#name-check): the person is a member already.

Records that back a live member are owned by the mirror. `member_register_admin_service` refuses edits that would fight it: the tier of a linked open membership changes through member management (409), a linked open membership is ended by cancelling the member (`end_record` does that and then stamps the record), a linked ended membership cannot be reopened, and a linked open one cannot start in the future. Account-less records are fully editable, as a hand-corrected legal log.

---

## Linking entries to accounts

An account-less entry grants nothing. Linking sets `MembershipRecord.user` and makes the access row agree (`member_register_linking.link_record`). Lock order is user, then access row, then record (the mirror locks member then record).

Three ways in:

1. **Invitation.** Staff send a single-use claim link by email (`POST .../invite`, one entry; `POST .../invite-all`, every open, unlinked, never-invited STANDARD entry with an email that has already started). The email is a direct templated message (`events.send_member_register_invite`), not a notification, because the notification system needs a recipient account. A resend invalidates the previous link; editing the email of an invited entry kills its token. The public pages are `GET /member-register-invites/{token}` (preview, unauthenticated, throttled) and `POST /member-register-invites/{token}/claim` (any logged-in non-guest account, whatever its email).
2. **Verified-email match.** When a user verifies their email, `events.auto_link_member_records` links every unlinked entry whose email equals it (`iexact`, started, not revoked). `linked_via=auto_email`; staff are notified. The person gets one `member_record_linked` notification per organization where the link leaves them an ACTIVE membership (sent after commit, per their preferences); `membership_granted` is suppressed on this path (`events.suppression.suppress_membership_granted`), so they get one message. Links that touch only closed or TEMPORARY entries send nothing to the person. It links to the organization page, because there is no self-service "leave" action yet; the person contacts the organization. The automatic link is intended: it migrates existing members. It waits for the [name check](#name-check).
3. **Application approval.** `GET /membership-requests/{id}/register-matches` lists unlinked entries that may be the applicant (by email, name or an earlier collision claim); staff verify, then approve with the entry linked.

Collision rules, applied in order by `link_record`: an already linked, merged, revoked or stale-token entry reads as "already linked"; an open STANDARD entry that has not started is `not_started` (409); a banned or hard-blacklisted claimant is refused; on an automatic link only, an account whose name needs the [name check](#name-check) is `name_check`; a claimant who already holds an open STANDARD entry in the organization is `duplicate` (409) and the entry records `duplicate_claimant` for staff to reconcile. Closed and TEMPORARY entries grant nothing, so linking them touches no access row. The claim endpoints return failures as values rather than exceptions, so the request transaction does not roll back the `duplicate_claimant` flag.

An account-less record's private note moves onto the user's note when the entry is linked (see [Private organizer notes](#private-organizer-notes)).

### Name check

The automatic link (way 2) waits when the name of the account is similar to a blacklist entry that has no account. `link_record` returns `NAME_CHECK` and saves nothing. This applies to every entry, also a closed or TEMPORARY one. It follows the fuzzy match of the [BlacklistGate](eligibility-pipeline.md#2-blacklistgate). The owner, staff, an active member and a person with an approved verification request do not wait.

A personal invitation claim and an application approval have no name check: staff chose the person or the entry. [Adoption](#how-records-are-created-and-closed) has none either.

The link starts again (`events.auto_link_member_records`) after one of these:

- Staff approve the verification request of the person.
- The person becomes staff or the owner.
- Staff remove the blacklist entry, or edit its names.
- The blacklist entry is linked to an account. A linked entry matches no other name.
- The account holder changes a name, and the old name made an entry wait.

The register entry shows staff `name_check_pending: true`. It means that the name **typed in the entry** is similar to a blacklist entry. It is `true` only on an unlinked entry that has an email and is not merged or revoked. It reads the entry and the blacklist, not an account. So the mark can differ from the result of the link when the two names differ.

### Merging and unlinking

`POST .../merge` absorbs an account-less entry (`absorbed_record_id`) into a survivor:

- **Open absorbed entry** into an open STANDARD survivor: the absorbed entry keeps its own dates, stays for audit (`merged_into` set) and counts nowhere; the **survivor keeps its own `valid_from`** (a merge never moves it) and its tier.
- **Closed or TEMPORARY absorbed entry** into a survivor with an account: it is attached to that account (`linked_via=merge`).
- Anything else is a 400; an entry that has absorbed others cannot be merged, and a survivor with absorbed entries cannot be deleted until they are unlinked.

`POST .../unlink` reverses a merge, or a link: unlinking an open linked entry cancels the access row it granted (a reversed link takes the membership away); unlinking a closed or temporary one only removes the account. `GET .../possible-duplicates` lists unlinked entries that may be the same person as a linked open one, with the reasons (`email`, `name`, `claim`).

---

## Subscriptions on entries without an account

Staff can open an OFFLINE-plan subscription on a register entry that has no account (#1874), so offline-only
members need no second ledger. The route is behind `FEATURE_ACCOUNTLESS_SUBSCRIPTIONS` (off by default).

- **Model.** `MembershipSubscription.user` is nullable and `MembershipSubscription.record` points at the entry
  (RESTRICT). A check constraint requires `user` or `record`. A partial unique constraint allows one live
  account-less subscription per entry. `record` stays set after a link: it is the origin pointer.
- **Create rules.** The entry is open, STANDARD, unlinked, unmerged and not revoked. The plan is OFFLINE (FREE
  and ONLINE are refused), active, and on the entry's tier. The blacklist check matches the entry's email only. The account checks also match phone and Telegram. They never
  match names, and an entry has only an email and a name. An entry email on the organization's hard blacklist
  is refused. The service locks the entry row, then inserts.
- **Grants nothing, tells nobody.** An account-less subscription never creates or changes an
  `OrganizationMember`. No notification goes out, and the entry's own email is never used. Payments, voids,
  payment edits, cancel and uncancel work as usual. Pause, resume, revive and plan changes need an account (400).
  Lapse and expiry still move the status, so metrics stay true. The unpaid-offline sweep and the renewal
  reminders skip these rows. If queuing a renewal reminder fails after the commit, the next daily run queues it
  again. It picks up reminder notifications that are 15 minutes to 48 hours old and have no delivery record.
  It queues one again only while the recipient still holds an ACTIVE subscription in that organization that is
  not set to end and is still in the reminded period. An owner change, a cancellation or a renewal since then drops
  the reminder.
- **Link.** Every path that links an entry (invite claim, verified-email auto-link at claim time, application
  approval, merge into a linked entry) moves the entry's subscriptions to the account, with their payments
  (same rows, so nothing is counted twice). The link makes the member ACTIVE from the open entry, also when the
  subscription is still unpaid (`held_member=False`): the register entry is staff's decision. The first payment
  then aligns the tier and sends a receipt. If the account already has a live subscription in the organization,
  the link is refused as a duplicate (`duplicate_claimant`) and nothing moves. `adopt_unlinked_record` never
  adopts an entry that owns a subscription. Lock order: user, advisory lock, subscription, member, record (see Concurrency).
- **Unlink.** Subscriptions that came from the entry go back to it (live and terminal) before the account's
  member is cancelled. Unlinking a linked survivor also gives the survivor itself the subscriptions that came
  from entries merged into it (they stay live, now without an account). An un-merge from a survivor that has an
  account hands them back too.
- **Scheduled cancellation.** An owner change (link, unlink, merge hand-back) keeps a scheduled cancellation. The
  scheduled cancellation of an account-less row is always staff's decision. The new owner or staff can uncancel
  it. No notification is sent for it.
- **Merge into an entry on another tier.** A merge is refused (400) when the entry's live subscription is on
  another tier than the surviving entry.
- **Merge into an entry without an account.** The subscriptions follow the survivor (both live is a 400). An
  un-merge does not move them back.
- **End, tier edit, delete.** Ending an entry cancels its live subscription: now, or at period end for a future
  end when the subscription has a billing period; an unpaid one (no period yet) is cancelled at once. A tier edit is refused while a live subscription exists. A delete is refused (409) while an
  account-less subscription of the entry has any payment row, voided ones too; otherwise those subscriptions are
  deleted and moved ones lose their origin pointer.
- **App tokens.** An app-token (OAuth) view of the subscription list, detail and payment ledger keeps rows without
  an account, but the entry's name and email are null for those rows. `record_id` is null on every app-token
  subscription and payment read, linked or not: an app has no use for a register entry id. Money and counts stay correct. The register
  search fields (`record__full_name`, `record__email`) apply only to session auth, so a search cannot probe the
  register. The check is `common.authentication.request_uses_app_token`.
- **Account erasure.** Before the account is deleted, the subscriptions that came from a register entry go back
  to that entry with their payments, instead of cascading away.
- **Authority (#1950).** Staff need `manage_subscriptions` in addition to `manage_members` only when a staff action
  directly cancels or moves a live register subscription. These actions are: ending an account-less entry or
  setting its `valid_until`, unlink hand-backs, merge moves, and link on approval. A subscription that is
  cancelled only because the account lost its membership needs `manage_members` only. That covers remove, ban,
  blacklist, status `cancelled`, GDPR erasure, and ending or unlinking a linked entry whose rows do not move. The
  service makes the check inside the locked transition, against the rows that it cancels or moves. If a
  subscription appears between the first lock and the entry lock, the answer is 409 (retry). The 403 `detail` is the
  standard permission-denied text. The body also carries `code: "subscription_authority_required"` (#1970).
- **Concurrency (#1950).** A transaction-scoped advisory lock on (organization, account)
  (`member_register_subscriptions.lock_register_transfer`) is always taken by: create for an account, ONLINE checkout
  start, `/subscribe`, link and claim, approval link, merge into a linked entry, and revival. A subscription for an
  account-less entry needs no advisory lock, because the entry has no account. A live subscription that still
  collides at the transfer answers 409 (retry), never 500.
- **Known limit.** When the mirror closes an entry and opens a successor (tier change), the subscription keeps
  pointing at the closed predecessor; an unlink of the successor does not move it back (#1952).

## Day memberships

A **day membership** is a TEMPORARY record granted by a ticket whose tier has `grants_membership_tier` set (`src/events/service/day_membership_service.py`). It exists for the organization's register and for the door scan; it never creates an `OrganizationMember`, so it carries **no platform privileges** (no member-only visibility, no member prices).

These rules are for the holder's own ticket. A ticket for another person has [its own rules](#day-memberships-for-other-people).

- **Grant.** When a ticket becomes attending (ACTIVE or CHECKED_IN), `on_ticket_status_change` (from the `Ticket` `post_save` receiver) calls `_grant`: one TEMPORARY record per ticket, `valid_from = event.start`, `valid_until = max(event.end, event.start)`, `source=ticket`, `ticket` and `event` set. Bulk writers skip signals, so they call `on_tickets_issued` explicitly: batch ticket checkout (`batch_ticket_service/tickets.py`), series-pass issuance and offline pass confirmation (`series_pass_holder_service.py`). The call must precede ticket numbering (lock order). Enabling `grants_membership_tier` on a tier with tickets already sold grants nothing retroactively.
- **Acceptance evidence.** The record stores the newest admission questionnaire submission the event's admission gate would accept (`_admission_evidence`: published, ready, not rejected, not pending review when evaluation is required, not older than `max_submission_age`, a `per_event` one made for this event; for pass tickets a series-linked `per_event` one made for any event of the series). `accepted_at` and `questionnaire_name` are snapshotted with it.
- **Checkbox answers.** `accepted_checkboxes` is the record's own copy of the buyer's [checkbox answers](checkboxes.md): the boxes of the event and of the ticket's own tier, nothing from other tiers of the cart. An entry has the text, `required`, `accepted` and `answered_at`. Read `accepted`: an optional box that was refused is in the list too. The copy stays after the ticket, the event or the account is deleted. An entry of another person has the key `accepted_via` (`check_in` or `check_in_staff`), and its `answered_at` is the check-in time. A missing key means "ticked at checkout". The single entry shows the copy. The list and the xlsx export do not.
- **Bans.** A banned person is granted nothing (checked inside the write transaction), and a ban revokes upcoming day records (`revoke_upcoming_for_ban`); ongoing, past and checked-in ones stay.
- **Revoke.** A ticket leaving the attending statuses (cancel, refund) revokes its record (`ended_reason=revoked`) if the event has not started and the person never checked in; a deleted event revokes its records. A revoked record is reopened if the ticket becomes attending again.
- **Date changes.** Editing the event's dates before it ends re-syncs the records (`resync_event_window`); once the event ends the record is frozen.
- **Check-in.** `check_in_ticket` and the member-card scan attach a `membership` block (`CheckInMembershipSchema`: `kind`, `tier_name`, `valid_until`) from `membership_summary`: an open STANDARD record wins, else the ticket's day record. Admin ticket schemas expose the record the ticket produced as `membership_record` (including revoked ones, with `ended_reason`).

---

## Day memberships for other people

A buyer can get tickets for other people on a tier that grants a day membership (#2072). In this section, the **person** is the other person who will use a ticket. The person becomes a day member only at the check-in.

### Which tiers allow it

The buyer can enter a person when all of these are true:

- The tier has `grants_membership_tier`.
- `max_tickets_per_user` is above 1.
- The organizer confirmed the notice for the tier.

The tier list of an event shows this as `day_members_allowed`.

**The organizer notice.** The organizer is the controller of the persons' data.

- `GET /event-admin/{event_id}/day-member-notice` gives the text and its version (`events/service/day_member_copy.py`).
- The tier create or update request sends `day_member_notice_version`.
- A confirmation needs a verified contact email on the organization (400 `day_member_contact_required`).
- A missing or old version answers 400 `day_member_notice_required`. Nothing is saved.
- An app token cannot confirm.
- `DayMemberNoticeConfirmation` rows are evidence. They keep the tier name, the staff email, the version and the time, also after the tier or the account is deleted.
- Any confirmation of the tier counts. A new version does not stop sales.
- A change that keeps a limit above 1 on a confirmed tier needs no new confirmation. A change from 1 to a higher limit does.
- A copy of a tier (event duplicate, recurring occurrence) gets the newest confirmation of its source, in the same organization only.

### Data model

`TicketDayMember` (`events/models/ticket_day_member.py`) is one-to-one with `Ticket` (CASCADE).

| Field | Notes |
|---|---|
| `full_name`, `email` | The person. These are the only stored copy before the check-in. |
| `code` | Random UUID. The person's QR code is `guest:<code>`. A deletion clears it. |
| `state` | `waiting`, `cancelled`, `confirmed` or `erased`. `cancelled` has no code and keeps the name and email only until the cancellation email is sent. |
| `erased_reason` | `person`, `event_over`, `cancelled` or `admitted_without`. |
| `shown_texts` | The ids of the required checkboxes in the email. The texts are in `CheckboxText`. |
| `emailed_at`, `email_failed_at` | The result of the email. |
| `declined_email_hashes` | Keyed hashes of the addresses that deleted their data. |

`Ticket.guest_name` stays empty on these tickets, also when the account of the buyer is erased. Invoices, exports and the buyer's PDF and wallet passes copy `guest_name`. An empty value means that there is nothing to delete in them.

The row stays after a deletion, without name and email. It marks the ticket as "for another person". So the ticket never becomes a second ticket of the buyer. A hash stays until the clean-up. It stops the same buyer from entering the address again for the event.

### Lifecycle

1. **Checkout.** A cart item can have `day_member: {full_name, email}`. The item cannot have `guest_name` too (422). The person's name satisfies `require_ticket_names`.
2. **One own ticket.** The buyer can hold at most one ticket without a person on the tier. Series pass tickets do not count.
3. **Email.** The task `events.send_day_member_email` sends it when the ticket is ACTIVE. That is after the online payment, after staff confirm an offline payment, or after a guest confirms. A PENDING ticket sends nothing.
4. **Frozen texts.** The queueing step stores the required boxes of the event and the tier. A later edit changes nothing for this person. If a lost email is queued again, the step stores the current boxes again. The page shows them at once, and the new email has the same texts. The check-in writes no membership before that email is sent, so the register gets the texts of the last email for that ticket. Optional boxes are not shown and not recorded.
   - The email and the page name the buyer. A guest without a name is named by their email address, but not in the subject. It is read from the account each time and not stored on the row. An account without a name, or an erased account, is "the person who bought the ticket".
   - The PDF, the passes and the cancellation email do not name the buyer.
5. **Page.** The email links to `/day-member-pass?token=`. `GET /day-member-pass` shows the QR code, the data and the texts. It changes nothing, so a mail scanner can open it. The page and the files show an address for attendees only while the ticket is ACTIVE or CHECKED_IN.
6. **Check-in.** The check-in writes the `MembershipRecord` and removes the name and email from the row. The record has no account and nothing of the buyer.
7. **Deletion.** See [the triggers](#deletion).

The record has `acceptance_method`, `accepted_at` (the check-in time) and a copy of the frozen texts. The register shows **no questionnaire answers** for the other people. Only the buyer answers a questionnaire. Use a required checkbox if the persons must accept something.

Two tickets for other people with the same address, event and tier give one register entry. It keeps the texts of the ticket that was checked in first. The entry of a ticket that the person bought does not count, because a cancellation can still revoke it.

**No change of person.** The person of a ticket cannot be changed or corrected. After a deletion the ticket has no person. With a wrong address, the buyer's copy and the name check at the door still work.

**What others see.** The buyer sees what they typed, the state (`waiting`, `deleted`, `checked_in`, `cancelled`) and the email status (`queued`, `sent`, `not_sent`). The buyer sees nothing about an account or a ban. Staff see the name of the person on the ticket list and the ticket detail, not the email. The search of the ticket list finds a waiting person by name, and by the full email address only. OAuth app tokens see no person. The buyer's data export has only the state of each such ticket. A staff or owner rename of these tickets answers 409.

### Files of the person

The person gets their own PDF, Apple Wallet pass and Google Wallet link (`events/service/day_member_files.py`).

- `PassIdentity` (`events/utils/pass_identity.py`) says what a file shows about its holder. The PDF, Apple and Google builders read it.
- A person's file has the code `guest:<code>`, the person's name and ids from the row. It has no ticket id and nothing of the buyer. All other fields are the same as in the buyer's file, the fiscal ticket number and the price included.
- The files are made when they are needed and never stored. The cached files on the ticket are the buyer's.
- The email attaches `ticket.pdf` and, with Apple certificates, `ticket.pkpass`. If a file cannot be made, the email goes out without it.
- `GET /day-member-pass/pdf` and `GET /day-member-pass/wallet/apple` take the token of the link. They answer 404 when the person has no usable ticket, and 410 from one week after the event.
- `GET /day-member-pass` has the three links (`pdf_url`, `apple_wallet_url`, `google_wallet_url`).

**A saved file stays.** We cannot delete a downloaded PDF, or a pass on a device or in a Google account. It keeps the name. Its code stops working. The email and the page say this. The Google link carries the name, and Google gets it when the person adds the pass.

### Cancellation

A cancelled ticket ends the person's code in the same transaction (`day_member_service.cancel`).

- If the ticket email was sent, the row goes to `cancelled`. The task `events.send_day_member_cancelled_email` sends one email and then deletes the data.
- If the ticket email was not sent, the data is deleted at once and there is no email.
- The task claims the send before it starts. A crash can lose the email, but it never sends two. A send that failed is tried again. If the mail server took the message but the connection ended before its answer, the person can get the email twice. After 3 failed retries, and for an address on the suppression list, the data is deleted without an email.
- The hourly clean-up deletes `cancelled` rows older than one hour. It never sends.
- No page, list or search shows the name of a `cancelled` row. The buyer sees the state `cancelled`, also when only the event is cancelled.

**A cancelled event** does the same for all its waiting people, also without `refund_tickets`, when the tickets stay ACTIVE (`events.cancel_day_members_of_event`). If that task is lost or fails, the next hourly run does its work, emails included. If the organizer opens the event again after that, these tickets stay without a person, and staff can only let the people in without a membership.

### Door rules

The check-in of the ticket (`day_member_check_in.admit`) applies these rules. A refusal writes nothing. `confirm_person` and `without_membership` are fields of the check-in request.

| Case | Result |
|---|---|
| The person's own code (`guest:<uuid>`) | Check-in and record (`check_in`) |
| The buyer's copy, or any check-in without the code | 409 `day_member_confirm_person` with the name and texts. With `confirm_person: true`: record (`check_in_staff`) |
| Email not sent yet | 409 `day_member_not_informed` |
| No person (deleted by the person, cancelled or admitted before) | 409 `day_member_missing` |
| `without_membership: true` | The person comes in. No record. The data is deleted |
| Banned or blacklisted person | The person comes in. No record. The data is deleted. The answer has `banned: true` |
| Name similar to a blacklist entry | `name_check: true`. It blocks nothing |
| Data deleted after the event (`expired`) | The person comes in without a membership. The check-in window still applies (`force`) |
| The person's code after a deletion | 404 |

- An app token gets no name and no texts.
- The check-in answer and the ticket detail show nothing about the buyer's membership or private note.
- A member card scan never checks in a ticket for another person.
- `GET /event-admin/{event_id}/tickets/{code}` also takes the person's code. Staff see the person before the check-in.

The door runs its own ban check (`is_person_banned`), because a ban can come after the purchase. Such a ban does not touch the ticket. It looks at the blacklisted email, the global ban, and accounts with this verified email that are banned or blacklisted.

### Deletion

The name and email go away on each of these:

- The person deletes them with the link (`DELETE /day-member-pass`). After the check-in this answers 409 `day_member_confirmed`.
- The ticket or the event is cancelled. See [Cancellation](#cancellation).
- Staff let the person in with `without_membership`, or the person is banned.
- The check-in confirms the person. The register then has the only copy.
- The ticket or the event is deleted. The row cascades.
- The clean-up after the event.

**The 48 h promise.** The email and the notice say: deleted within 48 h after the event ends, or after check-in closes if that is later. The task `events.erase_unconfirmed_day_members` runs each hour. It takes rows 46 h after that time (`DAY_MEMBER_RETENTION_HOURS` minus `DAY_MEMBER_RETENTION_MARGIN_HOURS`, never less than 0). It computes the time from the live event and tier at each run. It also removes the data of cancelled tickets and, after the event, the hashes. It queues lost emails again. For tests and support: `python manage.py erase_day_members --event <id> [--ignore-retention]`.

The deletion does not reach the email provider's log or the database backups. A bounce or a complaint puts the address on the [suppression list](email-sending.md#suppression-list), which stays.

### Limits

All settings are in `src/revel/settings/day_members.py`.

| Limit | Default | Setting |
|---|---|---|
| Tickets per buyer on one tier, own included | 10 at most | `DAY_MEMBER_MAX_PERSONS_PER_TIER` |
| Persons per buyer in 24 h | 20 | `DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY` |
| Emails to one address in 24 h, all organizers | 3 | `DAY_MEMBER_MAX_EMAILS_PER_ADDRESS_DAILY` |
| Checkouts refused with `day_member_refused` in 24 h | 5 | `DAY_MEMBER_MAX_REFUSALS_DAILY` |

- A reached limit answers 429 `day_member_limit`. The message does not say which limit.
- The checkout checks the limits. The count rises when an email is queued. After a payment, nothing is refused.
- Parallel checkouts can pass the limits of persons and emails by one cart.
- Refused checkouts count for the buyer's address. For an unconfirmed guest they count for the client address instead (an IPv6 /64 is one client). The place is taken before the lookup, so parallel tries cannot pass this limit.
- The cancellation email does not count for these limits.
- A name has letters, marks, spaces, periods, apostrophes and hyphens, at most 100 characters. A period before two or more letters is refused.

Other checkout refusals:

| Code | When |
|---|---|
| `day_member_required` | A second ticket without a person |
| `day_member_not_allowed` | The tier takes no persons, or the buyer's account email is not verified |
| `day_member_duplicate` | An address is used twice by this buyer for the event |
| `day_member_is_buyer` | The buyer's own address |
| `day_member_declined` | This address deleted its data for this buyer and event. A deletion after a cancellation counts too: the link carries the hash |
| `day_member_refused` | This person could not buy their own ticket |

**Bans** (`events/service/day_member_bans.py`). The checkout refuses a person whom `BlacklistGate` would stop. A guest cart is checked again at the confirmation.

- An address on the organization's blacklist, a banned member or a platform ban always stops the person.
- A name similar to a blacklist entry stops the person too, unless the address belongs to a verified account that is an active member or is whitelisted.
- Verified owner and staff accounts pass the organization's list. A platform ban still stops them.
- The answer is the same for each reason. The number of queries is the same for 1 and 10 people.

No other rule looks up the account of the person's address.

**Waitlist offers.** The buyer can use their own offer for another person. The offer is then used up.

**Invitation waivers** never cover a ticket for another person. A buyer who already holds tickets for others does not get a waiver for their own ticket.

### Lock order

Lock the ticket before the `TicketDayMember` row. The check-in takes: `Payment`, tier, ticket, `TicketDayMember`, `Event`, `MembershipRecord`. The delete link and the clean-up take the ticket, then the row. So none of them can cross a check-in. See the [lock order](../engineering-notes.md#lock-order).

### Guest checkout

A guest who does not pay online confirms the cart with an emailed link. The link carries the cart in its URL.
An online cart that needs a [questionnaire](../engineering-notes.md#questionnaire-answers-of-guests-2118) is also confirmed first. Its link carries only a key.

- The names and emails are not in the link. They wait in the cache for one hour, under a random key (`day_member_guest_store.py`).
- A link that carries the cart has the key and the positions of the tickets with a person. For an online cart that needs a questionnaire, the cached cart has them.
- If the data is gone before the first successful click, the confirmation answers 400 (with the code `guest_cart_expired` for an online cart that needs a questionnaire). No ticket, place or payment is taken, and the token stays unused.
- The request step checks only the cart itself. The confirmation also checks the tickets and declined addresses that the guest holds.

Any other guest who pays online gets PENDING tickets and rows at once. A declined address then gets the neutral `day_member_limit` answer.

### What is never logged

- The task argument is the row id. The task keeps no result.
- The two emails to the person have `send_email(log=False)`: no `EmailLog` row and no subject in the logs. See [Email sending](email-sending.md#emails-that-are-not-logged).
- No log line of this feature carries the name or the address of a person. The log of an unhandled error masks `day_member` in the request body.
- The Django admin shows the state only. It never shows the name, email, code or hashes.

### Known limits

- The person gets no email when the date of the event changes.
- If the ticket is cancelled while the ticket email is being sent, the person gets no cancellation email.
- Staff cannot replace a person at the door.
- When a person has two tickets, they have one register entry. After the check-in, the staff detail of the second ticket shows no name.
- Names with zero-width joiners are refused. A space works.
- The buyer's PDF or wallet ticket is a second way in. Staff must confirm the person for it.
- A ticket tier that stops granting before a ticket is paid: the ticket email goes out with the next hourly run, not at once.
- An image-only rollback is not safe while these tickets exist. See the CHANGELOG.

---

## Private organizer notes

`OrganizationUserNote` (`src/events/models/user_note.py`, migration `0139`) is a private, editable note an organization keeps about a person. It targets exactly one of `user` or `record` (check constraint), so account-less register entries can carry notes too. It is keyed on `(organization, user)` rather than on the member row, so it survives removal and exists for attendees who were never members.

- **API** (`controllers/organization_admin/user_notes.py`, `manage_members`, session auth only): `GET | PUT | DELETE /organization-admin/{slug}/users/{user_id}/note`, and the same under `/member-register/{record_id}/note`. A linked entry proxies to the user's note; a merged entry has no note of its own (400). The body is sanitized Markdown, at most 5000 unescaped characters, never empty. A `PUT` for a user with no relationship to the organization (member, ticket holder or pass holder) is a 404, so the endpoint is not an existence oracle. `UserNoteSchema` returns `body`, `updated_at`, `updated_by_id` and `updated_by_name` (null once the editor's account is gone).
- **Visibility.** Never on member- or attendee-facing schemas, exports, notifications or OAuth app-token responses. Staff see it as `private_note` on member lists and register entries (`has_note`). Door staff with `check_in_attendees` see it **read-only** in check-in and member-scan responses (`include_note`, disabled when the caller uses an OAuth app token). It is excluded from the GDPR export.
- **Moves.** Linking an entry moves its note onto the user's note, appending with a dated separator and capping at the maximum length when both exist (`user_note_transfer`).

---

## Admin API

Mounted under `/organization-admin/{slug}`, all requiring `manage_members` and **session authentication only**: no OAuth scope's consent label promises the legal register (names and emails of people with and without accounts), so it is not on the app-token surface.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/member-register` | List entries, newest first; searchable on name and email. Filters: `kind`, `tier_id`, `user_id`, `include_merged`, `merged_into`, `is_open`, `has_account`, `ended`, `active_on`, `active_at`. `active_on` is a calendar day in the organization's timezone (overlap); `active_at` is an exact instant. Passing **both** is a 400. Each row carries `has_note`, `is_current`, the linked account's `member_status` and live subscription summary (for an unlinked open entry: its own account-less subscription, if any), invite status, `can_invite` / `invite_blocked_reason` and `name_check_pending` (see [Name check](#name-check)) |
| `POST` | `/member-register` | Add a manual account-less entry (`full_name`, `email`, `tier_id`, `valid_from`, `valid_until`) |
| `GET` / `PATCH` | `/member-register/{id}` | Read / edit. Linked live memberships are edited through member management (409) |
| `POST` | `/member-register/{id}/end` | End an entry (`cancelled` or `removed`); for a linked live membership this cancels the member |
| `DELETE` | `/member-register/{id}` | Hard-delete. **Owner only**; refused for the open entry of a live member, for a survivor with merged entries, and for an entry whose account-less subscription has payments |
| `POST` | `/member-register/{id}/invite` | Send or resend the claim link |
| `POST` | `/member-register/invite-all` | Invite every eligible entry (202, `{invited}`). Throttled to **5 per day** per user (`MemberRegisterBulkInviteThrottle`) |
| `POST` | `/member-register/{id}/merge` | Merge an account-less entry into this one |
| `POST` | `/member-register/{id}/unlink` | Reverse a link or merge |
| `POST` | `/member-register/{id}/subscriptions` | Open an OFFLINE-plan subscription on an account-less entry (`plan_id`, optional `initial_payment_*`); 201 `SubscriptionSchema`. Needs `manage_members` **and** `manage_subscriptions`. 404 while `FEATURE_ACCOUNTLESS_SUBSCRIPTIONS` is off (also exposed as `features.accountless_subscriptions` on `/version`). See [Subscriptions on entries without an account](#subscriptions-on-entries-without-an-account) |
| `GET` | `/member-register/possible-duplicates` | Unlinked entries that may duplicate a linked open one |
| `GET` | `/membership-requests/{id}/register-matches` | Unlinked entries that may be this applicant |
| `POST` | `/member-register/export` | Start an xlsx export (`active_on`, `include_merged`); 202 with a `FileExport` to poll. Export-throttled; see [Exports](exports.md) |
| `GET` | `/users/lookup?email=` | Resolve an **exact** verified email to a `user_id` plus their membership status, open register entry, pending request and pending invitation (`pending_invitation_id`), for the member-invitation flow. It returns a display name, never contact details. Every non-match (no account, unverified, guest, inactive) returns the same 404; throttled to 30 per hour per user because it is an account-existence oracle |
| `GET` | `/member-invitations` | Pending personal invitations (not expired, not accepted, invitee not already a member): invitee display name, tier, expiry |
| `POST` | `/member-invitations` | Invite an existing account (`user_id`, `tier_id`). Creates no membership and no register entry: the account gets a personal link (`membership_invitation_received`) and becomes a member only by accepting it via `/organizations/claim-invitation/{token}` (register source `token`). Only verified accounts. Valid 14 days; one invitation per account and organization, so inviting again renews it and re-notifies at most once every 24 hours. 400 `already_member` if the account has a membership row in any status |
| `DELETE` | `/member-invitations/{id}` | Withdraw a pending invitation (404 once it is accepted or expired) |

Single-entry invites are bound by the controller's write throttle, and the public preview by an anonymous 20/min throttle. The literal routes (`invite-all`, `possible-duplicates`, `export`) are registered before the `{id}` routes.

Tiers: `GET /membership-tiers` accepts `?kind=standard|temporary`, and tier schemas carry `kind`.

---

## Background tasks

| Task | Trigger | Purpose |
|---|---|---|
| `events.send_member_register_invite` | On commit after an invite | Emails the current claim link (only the record id travels through the broker; skipped if the record is gone, linked or has no token) |
| `events.auto_link_member_records` | On commit after email verification, and after the changes in [Name check](#name-check) | Links entries matching the verified email |
| `events.tasks.generate_member_register_export_task` | `POST /member-register/export` | Builds the xlsx |
| `events.send_day_member_email` | On commit, when a ticket for another person is ACTIVE | Emails the person |
| `events.cancel_day_members_of_event` | On commit, when an event is cancelled | [Cancels](#cancellation) the people of its tickets |
| `events.send_day_member_cancelled_email` | On commit, when a person's ticket or event is cancelled | Emails the person, then deletes their data |
| `events.erase_unconfirmed_day_members` | Each hour | [Clean-up](#deletion). It also queues lost ticket emails and finishes cancelled events |

---

## Related reading

- [Membership Subscriptions](membership-subscriptions.md) — the subscription state machine that drives access rows (and, through them, register records), including the offline join flow.
- [Membership Eligibility](membership-eligibility.md) — applications, and why temporary tiers cannot be applied for.
- [Eligibility Pipeline](eligibility-pipeline.md) — the membership access predicates and tier-level purchase rules.
- [Series Passes](series-passes.md) — pass tickets also grant day memberships.
- [Permissions](permissions.md) — `manage_members` and `check_in_attendees`.
- [Exports](exports.md) — the xlsx export pipeline.
