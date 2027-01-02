# By design: revel-backend

Policy-level intended behaviour that reviewers must not report as a finding. Each entry states the behaviour, the boundary (what is still a bug), and a reference. Reviewers and verifiers read this before reporting. Zero findings is a valid outcome; never pad a report.

## Shareable invitation and token links
- behaviour: organization and event invitation tokens (staff, member, attendee) are bearer tokens; any authenticated user holding a valid link can claim it. "Anyone with the link can claim it" is the feature.
- boundary: a claim must still respect global and organization bans and blacklists, expiry, usage limits, the token's scope, and its role ceiling (a link can never grant more than it was issued for, and never owner rights). Claiming must not leak anything beyond what the claim grants. Tokens issued for single use or a single recipient must not be replayable.
- reference: `docs/architecture/permissions.md`; maintainer decision.

## Personal membership invitations
- behaviour: a personal invitation (`OrganizationToken` with `invitee` set) is claimable only by its invitee, but its public preview (`GET /organizations/tokens/{id}`) and `X-Org-Token` view access behave like any membership link, so the invitee can see the organization before accepting. Staff with `manage_members` can see and withdraw pending invitations.
- boundary: a claim by anyone other than the invitee, any route that edits or lists personal invitations as shareable links (`/tokens`), a preview or response that exposes the invitee, or creating a membership before the invitee accepts are still bugs.
- reference: `docs/architecture/member-register.md` (member invitations); maintainer decision 2026-11-18.

## Staff-originated rows are masked
- behaviour: a box-office ticket, a staff-recorded RSVP or a staff-made event invitation shows staff only what staff supplied (the email they typed, the name they typed) unless the account is known to the organization through its own acts (`events/service/holder_visibility.py`); `StaffViewUserSchema` then returns `known: false` with profile fields `null`. Such rows also give no standing for RSVP on behalf, box-office sale by `user_id` or private notes. A holder who later acts becomes known, and their earlier rows unmask.
- boundary: any admin surface, export or staff notification that shows an unknown holder's phone, legal or preferred name, pronouns, bio or picture is a bug, as is a staff-made row counting as standing, or a new operation projecting `MemberUserSchema`/`MinimalRevelUserSchema` without an entry in `test_holder_profile_guard.py`. Members are never masked. A blacklist entry never creates a membership row for a non-member (legacy banned rows from earlier bans still count as known), and a waitlist entry consumed by a staff sale stops conferring standing (accepted, fails closed).
- reference: ADR-0020; maintainer decision 2026-11-19.

## Staff permissions do what they say
- behaviour: a staff member holding a permission (for example `manage_members` or `invite_to_event`) can perform exactly that action in their organization. The organization owner implicitly passes organization permission checks.
- boundary: a staff member without the permission, or acting on another organization's objects, is a bug. Staff must not be able to escalate to owner, grant themselves or others more than they hold, or edit owner-only fields. An OAuth app token must never exceed its granted scopes: the scope gate runs before any owner or staff shortcut.
- behaviour: direct staff changes (`/staff/{user_id}`) are first-party only. A ban by the owner ends the person's staff role, also through an app with `org:members`, on the member page and in the blacklist alike (decision 2026-12-24). For anybody else, a ban of a staff member answers 403.
- reference: `docs/architecture/permissions.md`, `docs/developer-guide/oauth.md`.

## Permission class plus manual owner check
- behaviour: object-level access is often enforced twice (a permission class and an explicit owner or organization check in the service). The duplication is defense in depth, not an inconsistency. A bare model class passed to `get_object_or_exception()` is still authorized by the permission class attached to the controller.
- boundary: a reachable path where no layer checks object ownership or organization is a bug.
- reference: `docs/architecture/permissions.md`, `docs/architecture/controllers.md`.

## Reusable unsubscribe tokens
- behaviour: unsubscribe links work on every click, from any email, at any time; they are not single-use.
- boundary: a token may only change the notification and suppression preferences of the user it was issued for, and nothing else. It must not be a credential for any other action, and it must not reveal account data.
- reference: `docs/architecture/email-sending.md`, `docs/architecture/notifications.md`.

## Identifiers and field names in eligibility and error responses
- behaviour: eligibility and validation responses include UUIDs, field names, statuses and next-step hints because the frontend needs them to guide the user (for example which questionnaire to fill in).
- boundary: responses must not expose another user's personal data, attendee-only information (address, attendee list, cancellation reasons) to someone who is not attending, or the contents of resources the caller may not see. Stack traces and internal exception detail must not reach the client.
- reference: `docs/architecture/eligibility-pipeline.md`.

## Attendance is ACTIVE or CHECKED_IN
- behaviour: "attending" means a ticket in status ACTIVE or CHECKED_IN. Only attending users see attendee-only information (address, attendee list, attendee-only resources and polls, and so on). A PENDING ticket (for example an unpaid wire transfer) does not unlock it. Notification audiences are deliberately broader and include PENDING buyers so they hear about updates and cancellations. Capacity, seat, discount and check-in counts use their own definitions.
- boundary: any code that unlocks attendee-only data from `status != CANCELLED`, from PENDING, or from ACTIVE alone (which drops checked-in attendees) is a bug; the definition lives in `Ticket.ATTENDING_STATUSES` and `Ticket.objects.attending()`. Conversely, narrowing a notification audience to attending tickets only is a regression.
- reference: `src/events/tests/test_attending_followups_1278.py`; maintainer decision (#1308).

## Venues are public
- behaviour: a venue (name, address, map URL and embed, city, capacity, description) is public information. It is nested in full in every event, event list, calendar, ticket and ticket-tier response, whatever the event's `address_visibility`. That setting governs only the event's own `address` and map fields (`EventDetailSchema.resolve_address` and siblings). An organizer who needs a hidden location uses a custom address instead of a venue; the frontend form says so (letsrevel/revel-frontend#1254).
- boundary: the event's own `address`, `location_maps_url` and `location_maps_embed` must still be gated by `Event.can_user_see_address` wherever they are returned. Admin-only venue data (sectors, seats, layout metadata beyond the public chart) stays behind organization permissions.
- reference: maintainer decision 2026-11-18 (re-confirmed after a scan flagged it).

## Platform fee is not refunded
- behaviour: when a ticket is refunded, Revel keeps its platform fee (the application fee), mirroring how Stripe keeps its processing fee on a refunded charge. This is a business decision, not an oversight.
- boundary: while the fee exists it must be apportioned correctly: mixed-price carts split it pro rata by ticket price with largest-remainder rounding, never evenly. Refund amounts must still never exceed what was paid for the ticket, and the organization's share must be refunded correctly.
- reference: maintainer decision; apportionment bug tracked and fixed in #753.

## Uniform price per cart
- behaviour: batch checkout is built on one price per cart (discounts are delivered as a price override computed from the tier price; line items and refund matching assume it). This is a known design constraint, not a defect.
- boundary: today no path may let two tickets in one cart end up with different effective prices. A change that introduces per-ticket price differences (per-seat-category pricing, partial discounts) must revisit every site that assumes a scalar cart price; flag a diff that does so without handling them.
- reference: `docs/engineering-notes.md` (checkout reserve/session split); maintainer decision.

## Discount uses follow unfinished checkouts
- behaviour: a discount code use is given back when a still-PENDING ticket is cancelled or removed, including an offline ticket the organizer moved back to pending with "unconfirm" and then cancelled (it is unpaid again). Confirmed (paid) tickets that are later cancelled or refunded keep their use.
- boundary: releasing a use twice for one ticket, or releasing for a ticket that never consumed one, is a bug.
- reference: owner decision 2026-11-18.

## `SYSTEM_TESTING` flag
- behaviour: `SYSTEM_TESTING` is an operational toggle for test and CI behaviour, set through the environment.
- boundary: it must not be settable from a request, and production configuration must not enable it.
- reference: `docs/adr/0008-environment-feature-flags.md`.

## LLM prompt-injection defenses
- behaviour: questionnaire answers are sanitized and evaluated with defensive prompting; these defenses were stress-tested and are accepted as they are.
- boundary: report only a concrete, demonstrated bypass that changes an evaluation outcome or leaks data across users, with the input that does it.
- reference: `docs/architecture/questionnaires.md`; maintainer decision.

## `update_db_instance` saves without `update_fields`
- behaviour: `common.utils.update_db_instance` is a deliberately generic helper; the caller decides which fields are written.
- boundary: a caller that feeds it unrestricted client input containing privileged fields is a bug; callers must pass a restricted schema dumped with `exclude_unset=True`.
- reference: `docs/architecture/permissions.md`; maintainer decision.

## Blacklist quick mode by user id
- behaviour: staff can blacklist an account in quick mode by `user_id` only when the account is a known holder of the organization (`is_known_holder`: it acted toward the organization itself, ADR-0020). For any other account the route answers the same 404 "User not found." as for an unknown id and creates nothing. Public token previews do not carry the issuer's id.
- boundary: a route that accepts an arbitrary user id and returns account data (name, email, existence) for an account that is not a known holder, or a blacklist response that reveals more about the account than staff could already see on its rows, is still a bug. User ids are not secret (they appear in media paths and elsewhere), so no rule may rest on staff not knowing an id.
- reference: issue #1453; maintainer decision 2026-12-17.

## Blacklist entries kept after an account is deleted
- behaviour: when an account is deleted or erased, its blacklist entries stay as unlinked entries with their identifiers and the identifiers that the account had at that time (phone number and Telegram username only for a known holder of the organization). This keeps the ban only. It applies no new consequences to other accounts that match those identifiers, because enforcement checks them at the gates. A ban deletes the waitlist entries of the person, so a person whose only own act was a waitlist entry is not a known holder after it (decision 2026-12-24: the account deletion then adds no phone number or Telegram username; the identifiers that the entry already holds stay).
- boundary: losing an identifier, showing staff a phone number or Telegram username of an account that was not a known holder, or a deletion that fails because of a concurrent entry, is a valid finding.
- reference: maintainer decision.

## Blacklist quick mode for an unverified account
- behaviour: quick mode for an account whose email is not verified (or a guest) does not link an unlinked entry that holds that email, and it is not refused by it. It creates a second, linked entry. The old entry keeps the email ban, and the new entry ties the ban to the account. Two rows can show one person until staff remove one (owner decision, #1553).
- boundary: linking a staff entry to an account through an email the account never verified, or refusing so that the ban stays tied only to an identifier the person can change, is a valid finding.

## Review scope rules
- Present-day only: a hypothetical future regression ("if someone removes this check") is not a finding.
- Legitimate access: if the "attack" needs access the caller already has, or the impact is trivial or indistinguishable from normal use, it is not a vulnerability.
- Feature requests: missing audit trails, extra logging, soft-delete suggestions, additional confirmation steps, and more throttling on endpoints that are already throttled go to the backlog, not a security report.
- boundary: a missing throttle on an expensive or abusable endpoint (LLM, file scan, geo, mass email) with no throttle at all remains a valid finding.
- reference: maintainer decision.

## Release notes describe effects, not weaknesses
- behaviour: CHANGELOG entries and release notes state the user-facing effect and the API contract of a change (status codes, error codes, fields). They do not use a `### Security` heading for quiet fixes, and do not describe a weakness, its trigger or its mechanics.
- boundary: a missing contract fact that clients or operators need (a new status code, a field change, a required operator step) is a docs finding; the absence of a security label or of exploit detail is not.
- reference: owner decision 2026-11-20.

## Check-in takes the tier lock
- behaviour: check-in locks Payment, then the tier and the ticket with `ticket_service.lock_tier_then_ticket`, like every other ticket writer. Scans of tickets of the same tier therefore run one after another, a few milliseconds each.
- boundary: a network call (Stripe, email, wallet) inside the check-in lock, or a lock held across more than the one short transaction, remains a valid finding.
- reference: owner decision 2026-11-22 (#1482).

## Account deletion: no row lock across the subscription cancel and the referral cleanup
- behaviour: a deletion run with a mark (`accounts.tasks.delete_user_account`) reads the account again immediately before the subscription cancel, immediately before the referral cleanup, and under the account row lock before the erase or delete. The lock is held for the last phase only. A change of the account state that commits after the check of the cancel or of the cleanup, and before that step ends, does not stop that step. A later step is skipped when its own fresh check fails; a check only sees the state at that moment, so a change that is undone before the next check (for example, a stale-deletion requeue whose dispatch fails and puts the old mark back) does not stop the later steps. The lock is not held across these two steps because the cleanup writes statement PDFs (file writes cannot be rolled back) and would contend with the payout disbursement task, and the cancel must commit on its own so that its Stripe call fires.
- boundary: a step that starts after its own check failed, an erase or delete of an account whose state changed before the locked check, or a new destructive step that has no check on a fresh read immediately before it, remains a valid finding.
- reference: owner decision 2026-11-23 (#1476, PR #1509).

## Ban-queued and admin-queued account deletion: a failed dispatch is logged only
- behaviour: an admin delete, "Force full delete" and an email or Telegram ban that clears the mark of a pending deletion queue one deletion run without a mark on commit. The domain ban does not: for an owner that is already inactive it only disarms the owner's OAuth apps and keeps the mark, so the self-service run and the stale-deletion sweep still own that deletion. When that dispatch fails, the code logs `account_erasure_dispatch_failed` (ERROR, user id only), the account stays inactive, and an operator queues the deletion again. There is no durable record and no automatic retry for these runs; the stale-deletion sweep covers self-service marks only. An operator alert on the log event is an infra follow-up.
- boundary: a failed dispatch that is not logged, that leaves the account active, or that gives the access back remains a valid finding.
- reference: owner decision 2026-11-23 (#1476, PR #1509).

## Sale records stay after an account deletion
- behaviour: a deletion, and the clean-up of a kept ticket, writes a `PlatformFeeRecord` for each paid sale that it removes, and copies its refunds. The record keeps the event name, the ticket number, the buyer country and the Stripe ids for 10 years, without a name, an email address or a user id. It is treated as personal data. A refund after the deletion changes only the record: no email to the buyer, no `ticket.refunded` event, and no credit note until #2143 is built (not a final rule). The tax is fixed when the ticket is removed. Records from before #2099 hold only the fee; they are not in the revenue and take no refunds. An event whose buyers all deleted their accounts can be deleted: its sales stay in the organization totals and the report, and not in the list by event, so that list can sum to less than the totals. The organization summary and the operator summary read the same rows as the revenue report (`events.service.collected_money`). The list of membership payments of an organization shows the records only with `include_removed=true`, without the name and with null for the subscription, the plan id and the period.
- boundary: a name, email address, user id, note or free text of a person in a record, a sale that counts twice or not at all in the revenue, in a summary, in the list with `include_removed=true` or in the platform fee invoice, a refund that goes to the wrong sale, or a record that is deleted too early or never, is a valid finding.
- reference: owner decisions 2026-12-30 (#2099) and 2027-01-01 (#2140), ADR-0023.

## Kept tickets of an erased account go after 120 days, also with an open refund or dispute
- behaviour: `events.service.kept_holdings_cleanup` removes each kept ticket of an erased account 120 days after its event, in any status, with its payment and refunds. An open refund or dispute does not extend the time. The attendee count of the past event goes down. `TicketTier.quantity_sold` stays, here and when a normal account deletion removes old issued tickets: it says how many places were sold, and a past tier sells nothing (#1639). `SeriesPass.quantity_sold` goes down for each removed active pass, because a pass can sell again. A pass that never covered an event stays, and the run logs how many there are. The same happens to a pass that loses its only date: the after-commit write of `HeldSeriesPass.last_covered_end` failed (logged as `held_pass_date_store_failed`), or staff changed the event of a tier link in the Django admin. After such a failed write, a pass that has an older date can go early. An event that moves to a later date while the run removes its tickets can still lose them: the run takes no event locks. For a cancelled pass, only its own tickets and the stored date count, and the links only when it has neither. A cancelled event that is over counts for the time of a pass like any other. Staff notifications with the holder's name stay until they are 90 days old. The beat task is created switched off.
- boundary: a ticket or pass that goes before its time, a pass that stays because its tickets went first, a changed revenue figure, a changed invoice, a row of a live account that is touched, or a name or email address in the log is a valid finding.
- reference: owner decision 2027-01-02 (#2100, #1639).

## Stored Stripe webhook events keep the payload of an erased buyer
- behaviour: `StripeWebhookEvent.payload` stores each Stripe event as it arrived, also for a buyer whose account is erased, so it can hold that buyer's billing details (name, email, address). It is an access-restricted audit log with no link to the user, it is deleted after `STRIPE_WEBHOOK_EVENT_RETENTION_DAYS` (90 days), and its content matches the billing details that kept payments of kept tickets retain for the same reason. The erasure clears `Payment.raw_response`, not this log.
- boundary: an API, export or staff view that serves these payloads, a retention longer than the setting, or a new copy of buyer details from this log onto another row after the erasure remains a valid finding.
- reference: owner decision 2026-11-23 (#1476, PR #1509); the privacy policy update for #1476 names it.

## Automatic member-register link on a verified email
- behaviour: when an account verifies an email, every unlinked, started, non-revoked member-register entry with the same email (`iexact`) is linked to it, and an open STANDARD entry gives an ACTIVE membership. The link waits while the name check applies (the account's name is similar to a blacklist entry, the person is not the owner, staff or an active member and has no approved verification). Nobody confirms the link. Staff get `staff_member_record_auto_linked`; the person gets `member_record_linked` (one per organization, only when the link leaves an ACTIVE membership; it replaces `membership_granted` on this path). This migrates existing members.
- boundary: a link for a guest, an unverified email, a revoked or merged entry, a future entry, a banned or hard-blacklisted person, or an automatic link that skips the name check (other than adoption) is a valid finding. So is a link that gives an ACTIVE membership with no notification to the person. A link that touches only closed or TEMPORARY entries sends nothing to the person by design.
- reference: owner decision 2026-11-21 (#1495).

## Docs state functional limits
- behaviour: docs and docstrings may state functional limits of a feature (what it does not cover, what is capped, what a caller must do).
- boundary: they never describe an unfixed weakness or how to trigger it. A doc that does is a finding; a doc that states an honest functional limit is not.
- reference: owner decision 2026-11-21 (docs-3).

## First verification keeps the signup password
- behaviour: someone can sign up with another person's email address. If that person clicks the verification link, the account becomes verified and keeps the password of the first signer, when nobody else signed up with the address in the meantime. When the signup was contested (`signup_contested_at`), verifying restarts the account (`adopt_unverified_account` drops the earlier credentials and resets the profile) and sends a password-reset email. The verification email has a "didn't sign up? delete the account" link.
- boundary: the account stays unverified until the link is used, and the link never signs anyone in. Accepted as it is. A path that skips email verification, or that gives the first signer access before the verification, is still a bug.
- reference: owner decision 2026-11-21 (U2).

## Member-register entries link on email verification
- behaviour: when an account verifies its email, register entries with that email link to it automatically (after the name check), and an open STANDARD entry gives an ACTIVE membership. This is intended: it migrates existing members into accounts. The person is notified (#1495) only when the link leaves an ACTIVE membership; a link that touches only closed or TEMPORARY entries sends the person nothing (see "Automatic member-register link on a verified email").
- boundary: a membership created for an invitation before the invitee accepts is still a bug.
- reference: owner decision 2026-11-21; #1495; `docs/architecture/member-register.md`.

## Series pass sweep and waitlist offers share the free seats
- behaviour: the reconcile sweep (`events.reconcile_series_pass_tickets`, every 15 minutes) issues a missing ticket to an ACTIVE pass holder when a seat is free, also when that seat became free after a cancellation and the waitlist has people on it. The sweep and `process_waitlist_for_event` count the same free seats, and the one that runs first gets the seat. There is no fixed priority: a holder can get a freed seat before a waitlist offer exists for it, and a waitlist offer that is created first holds the seat and the sweep then skips the holder.
- boundary: the sweep checks tier and event capacity under the locks (pending waitlist offers count as taken seats), the holder's blacklist or BANNED status and, for a members pass whose holder was a member at the purchase, the holder's ACTIVE membership (owners and staff exempt), and it never issues a ticket again that the organizer cancelled. A sweep that takes a seat that a pending waitlist offer holds, or that goes over capacity, is a valid finding.
- reference: owner decision 2026-11-26 (#1536, PR #1567).

## A broken cross-field rule blocks every save of the row
- behaviour: `TimeStampedModel.save()` with `update_fields` validates only the written fields with `clean_fields`, but `clean()`, the unique checks and the constraints run on the whole row. So when an earlier edit left a cross-field rule broken (for example `waitlist_cutoff_date` after `start`), every save of that row fails, a status change and a cancel too, until someone fixes the field. The API 400 and the admin message name the field.
- boundary: a save that fails because of an unrelated single field (a `clean_fields` check of a field that it does not write, or a stored image file) is a valid finding. So is an error that does not name the field.
- reference: owner decision 2026-11-26 (#1563, options B + A + D).

## Series pass coverage: event visibility and status are not checked after the link
- behaviour: the coverage gate and the covered-event check (`assert_event_change_keeps_coverage`) refuse an `event_type` stricter than PUBLIC, a series change and `requires_ticket` True → False. They do not check `visibility`, and they do not refuse a status change of a covered event (close, draft, cancel). `event_type` controls who may get a ticket; `visibility` controls only listing. A pass purchase refuses a covered event that is not OPEN (`get_quote`, `SeriesPassPurchaseService`), and a cancel is the pro-rata path.
- boundary: a new sale (a pass purchase) that accepts a covered event that is not OPEN is a valid finding. A holder extension (the link extension task, the activation backfill, an un-cancel and the reconcile sweep) skips CANCELLED and DRAFT events (`NO_HOLDER_TICKET_STATUSES`, #1645), so it issues a ticket for a covered event that is CLOSED; that is by design, not a finding. A holder path that issues a ticket for a DRAFT covered event is a valid finding. A path that links or issues a pass ticket for an event that is not PUBLIC is a valid finding.
- reference: owner decisions D1 and D2, 2026-11-28 (#1600); owner decision on #1645 (skip DRAFT, keep CLOSED), 2026-11-28.

## The Stripe prerequisite checks do not lock the Organization row
- behaviour: `check_online_tier_prerequisites` (tier create and update) and the series pass checks read the Organization row without a lock. A Stripe disconnect that commits after the check can leave an ONLINE tier or pass on an organization without Stripe. This is intended: the checkout checks `is_stripe_connected` again and refuses the sale.
- boundary: a checkout that sells an ONLINE tier or pass of an organization without Stripe is a valid finding.
- reference: owner decision 2026-11-28 (#1628).

## The Django admin does not run the API-only tier rules
- behaviour: the Django admin tier form and the tier inline on the event page save through the model only. They do not run the ONLINE price minimum (#1629) or the Stripe prerequisite check, which live in the API services. Only trusted platform staff use the admin. The minimum is not in `TicketTier.clean` on purpose: event duplication and recurring events copy tiers as new rows, and a model rule would refuse the copy of a legacy row.
- boundary: an API, service or non-staff path that skips the minimum or the Stripe check when the operation needs it is a valid finding. An operation needs the check when it changes the price or the payment method, or when it resumes sales. An edit that does not touch these (for example, a rename of an ONLINE tier) skips both checks on purpose (#1654).
- reference: review of #1602 and #1628/#1629 (2026-11-28); owner may veto.

## A discount on an ONLINE ticket floors at the online minimum
- behaviour: a discount code that takes a paid ONLINE ticket below 1.00 charges 1.00, in checkout and in both previews (`build_batch_pricing`, `preview_discount_code`). The recorded `discount_amount` is the base price minus 1.00. A discount to exactly 0.00 stays free. The floor never raises a price above its own pre-discount base. The code is not refused (owner decision, #1648). An Eventbrite class below 1.00 imports as a paused tier with a `tier_below_online_minimum` sync report entry, and that pause does not hide the class on the platform (ADR-0017, amendment 2026-12-28). Event duplication and recurrence keep such a tier paused (#1649). The floor applies to the gross unit price: for a reverse-charge buyer the charged net amount can be below 1.00, the same as for a tier priced 1.00 without a code.
- boundary: a path that prices a paid ONLINE ticket between 0 and 1.00 gross is a valid finding, unless the pre-discount price is itself below 1.00 and the charged price equals it. A path that quotes a different price than checkout charges is a valid finding. A reverse-charge net amount below 1.00 is not.
- reference: owner decision 2026-12-03 (wave plan Q8) and 2026-12-06 (#1648/#1649 plan).

## A deleted confirmed ticket keeps its discount use
- behaviour: when a confirmed (ACTIVE or CHECKED_IN) ticket goes away, its discount code use stays counted. This holds for a cancel, a refund, an admin ticket delete and a force full delete of an account (#1631). Only a PENDING checkout that ends unpaid gives its use back (`release_discount_uses`). A code with `max_uses` therefore counts every confirmed purchase, also one whose ticket no longer exists.
- boundary: a path that gives back the use of a PENDING ticket twice, or that keeps the use of an unpaid checkout that ended, is a valid finding.
- reference: owner decision 2026-11-28 (#1631 plan).

## A discount code that had a scope is never org-wide
- behaviour: a discount code that has or had a scope (`scope_required`) is never valid for the whole organization by accident. When a delete removes its last event, series or tier link, the code is valid nowhere, also after it is turned on again (#1812, #1826). An explicit organizer edit that removes the existing links (API/MCP update, or a Django admin save with a changed scope field) sets `scope_required` False: the code is org-wide again. An edit that sends empty scope lists to a code with no links keeps the flag (the frontend edit form always sends the lists), so a valid-nowhere code turned on again from that form stays valid nowhere; to make it org-wide, set a scope and then clear it. The flag comes from the edit's intent, never from a re-read of the links. The API/MCP create and edit lock the scope targets, then the code, and answer 409 when a target is deleted meanwhile (#1830). The Django admin takes no lock against a delete. A link that it commits during a delete has two outcomes: the cascade removes it and the code is valid nowhere, or (when it commits after the delete removed the through rows and before the series row) the delete fails its deferred foreign-key check and rolls back. Neither outcome leaves the code org-wide. Residual for one deploy: while pods of the previous release still run, a scope link that they write, or a delete that they run, can still leave a code org-wide (that release never sets the flag). This ends when the last old pod stops; it is not a finding. A Django admin scope write that races a delete of its target fails at commit, or deadlocks with the delete (Postgres stops one of the two).
- boundary: a path that makes a code org-wide without an explicit scope edit (a delete, a cascade, a bulk update, a copy) is a valid finding. A code that is valid nowhere after a delete is not a finding. The API does not expose `scope_required`, so a valid-nowhere code shows an empty scope in the frontend.

## The outbound client does not bound name resolution
- behaviour: `common.safe_http` starts its total deadline after the host is resolved. Name resolution uses the system resolver (`getaddrinfo`), which has no timeout argument, so a slow resolver can add its own timeout to a request. The module docstring lists this as a residual risk.
- boundary: a slow connect, a slow header phase or a slow body that runs past the total deadline is a valid finding.
- reference: lead plan approval for #1678 (2026-12-01).

## The admin lock on an organization destination is per row
- behaviour: a destination a Revel admin disabled (`disabled_reason` "disabled by an admin") cannot be enabled, edited (PATCH) or tested by its organization. The organization can still delete it and create a new destination with the same target, which is enabled at once. The lock does not follow the target. Against a determined abuser the operator suspends the organization.
- boundary: an organization path that enables, edits or test-sends a locked row, or that overwrites the admin reason, is a valid finding.
- reference: owner decision C and lead decision on the #1682 delta review (2026-12-02).

## Mapped error handlers keep the request's writes; only the unhandled 500 rolls back
- behaviour: `handle_general_exception` (every unhandled 500, and the 500 of a database error that is not a deadlock) and the deadlock 409 mark the request transaction for rollback. An exception that an app maps to a status (4xx, 502, 503, a static 500) does not: the writes before it commit and its `on_commit` callbacks run. The refund audit (FAILED `Refund` row, then `StripeRefundFailed` 502) and the VIES 503 (keeps `vat_id`) depend on this.
- boundary: an unhandled 500 that commits a write or runs an `on_commit` callback is a valid finding. A mapped error whose writes must not stay, and that has no inner `@transaction.atomic` around the raise and no rollback mark, is a valid finding. A locked re-read in an API path that answers 500 for a row deleted since the request loaded it is a valid finding; one in a Celery-only path that keeps `DoesNotExist` is not.
- reference: owner decision 2026-11-29 (#1627, #1644): rollback only for the unhandled 500; `get_object_or_404` at the locked re-read sites, no global `DoesNotExist` map.

## Organization webhook events differ from the staff pings
- behaviour: `ticket.sold` is sent when tickets become ACTIVE (paid or confirmed), not at a PENDING offline or at-the-door reservation. The event-cancellation sweep sends no `ticket.cancelled` (the summary counts those tickets). Partial refunds send `ticket.refunded`. `payment.disputed` carries no name and `event: null`. `contact_message.received` never carries the sender, the subject or the body. `series_pass.sold` and `membership.request_created` never carry a name, `user_id` or `registered_at`: the person never saw the attendee notice, which shows only on the event page (owner decision Q4, option a). Series-pass tickets send no `ticket.*` event.
- boundary: a ticket, refund, RSVP or membership-request entry point that does not emit and is not in this list is a valid finding. A payload that carries an email, a phone number, answers or free text is a valid finding.
- reference: owner decisions Q2-Q5 on the #1683 plan (2026-12-03).

## Attendee names in organization webhooks: the gate and its limits
- behaviour: an attendee name goes to an organization destination only through `may_share_attendee_name` (flag on, notice date set, destination opted in with the current terms version (a version bump pauses names until the organization accepts the new version), registration at or after the later of the opt-in and the notice date, no objection). Earlier registrations are never back-filled. A name that contains `@` is dropped at emit time, because an account name can be an email address. A guest name typed by a buyer for a third party is never sent: that person never saw the notice and cannot object (owner decision). Only the account holder's name is sent. The legal basis is legitimate interest with a notice (owner decision): there is no per-attendee consent checkbox.
- boundary: a path that sends `attendee_name`, `user_id` or `registered_at` to a destination without this gate, or that sends a name of a user who objected, is a valid finding.
- behaviour: the flag off/on window is handled operationally, not in code. While `WEBHOOKS_ORG_ENABLED` is off no organization shows the attendee notice, so names could flow on switch-on for people who registered while it was off. The operator closes this by setting `WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE` to the switch-on time when the flag goes on again. A missing code guard for this is not a finding.
- reference: owner decision D5 on the #1683 plan (2026-12-03).

## Organization webhook emits are best-effort
- behaviour: a failed organization emit is logged (`org_event_emit_failed`) and the event is lost. Nothing re-emits it. The caller's write stays. The summary `tickets_sold` counts tickets sold in the period that are still valid when it is sent, and `event_cancellations` is separate. The summary money fields hold online payments only; offline amounts are not included.
- boundary: an emit failure that rolls back the caller's write is a valid finding. A lost event after a logged emit failure, a summary that omits cancelled sales from `tickets_sold`, or missing offline amounts in the summary are not.
- reference: owner decisions D1 and D2 on the #1710 review (2026-12-03).

## Organization webhooks answer 404 while the flag is off
- behaviour: while `WEBHOOKS_ORG_ENABLED` is off, every organization webhooks route answers 404 `org_webhooks_disabled` (after auth, so anonymous callers get 401), nothing is emitted, the fan-out skips organization destinations and the summaries are operator-only. Existing organization destination rows stay and resume when the flag goes on. `/api/me/attendee-name-sharing` works with the flag off on purpose.
- boundary: an organization-scope event or summary that reaches a destination while the flag is off is a valid finding.
- reference: owner decision D5b on the #1683 plan (2026-12-03).

## Owner review after an ownership transfer (webhooks)
- behaviour: a transfer sets `owner_review_required` on every organization destination (an admin-locked or already-disabled one keeps its reason). `under_owner_review` (a disabled row with the marker, or with only the transfer reason written by the previous release) is the one rule. Until the owner enables it, only the owner can enable, test, PATCH or rotate it; staff can view, disable (the mark stays) and delete. A superuser can lock it, but lifting that lock leaves it under the owner's review and notifies the owner (#1747). Staff can create new destinations; the owner gets the "created" notice.
- boundary: a test-send that read the row before a transfer committed can still send one `test.ping` (no event data) during the 5 s send; no row lock is held across the outbound call on purpose (ATOMIC_REQUESTS). The drain re-checks a claimed request just before the send (#1746): a disable that commits after that read can still race one request (events emitted before the transfer only); no lock is held across the send on purpose. A claimed or late row of a disabled destination is skipped, never sent after a later enable. Any path that sends event data, or changes target, secret, event types or attendee names under the mark without the owner, is a valid finding.
- reference: owner decision (option A) on #1725 (2026-12-06).

## Event-cancellation refunds (webhooks)
- behaviour: `ticket.refunded` is not sent for refund rows with `source=event_cancellation`. The event-cancellation sweep can refund hundreds of tickets, and the organization summary counts them.
- boundary: a missing per-ticket refund event for the event-cancellation sweep is not a finding; a missing one for any other refund source is.
- reference: lead decision, Option A on sibling-6 of the #1683 review (2026-12-03).

## Cancelling an event releases its unpaid reservations
- behaviour: cancelling an event also cancels its unpaid (PENDING) reservations, online and offline. This is part of the cancel, so it needs only the permission for the cancel: `manage_event` on `update_event_status`, and `edit_event_series` on `cancel_series_occurrence`. `manage_tickets` (and its app scope) is required only for `refund_tickets=true`, which refunds paid tickets. An online payment that arrives after the release is refunded automatically.
- boundary: a cancel without `refund_tickets` that cancels or refunds a ticket that was paid before the release, a release for an event that is not CANCELLED, or a refund of paid tickets without `manage_tickets` is a valid finding.
- reference: `docs/engineering-notes.md` (Unpaid reservations of a cancelled event); owner decision 2026-12-24, lead decision 2026-12-25.

## Impersonated sessions: which writes are refused
- behaviour: `NotImpersonated` refuses actions that issue a credential, grant staff, change a factor or identity, start a payout account, or delete irreversibly (list in `docs/architecture/auth-sessions.md`). Routine organization work and protective actions stay open in an impersonated session: event invitation tokens, personal member invitations, member register linking, staff removal, OAuth app deactivate, OAuth connection revoke, organization Stripe account verify, and all read routes (including `GET /tokens`).
- boundary: an unguarded route that issues a credential, grants staff, changes a factor or identity, or moves money to a new destination is still a finding, as is a guarded route that loses a permission it had before (route `permissions` replace the controller's). `NotImpersonated` must not be added to a route that app tokens reach (`ScopedJWTAuth`) without a principal check.
- tenant sessions: the token lists (`GET /tokens`, organization and event) are refused under a tenant session, because they return shareable token ids (#1891).
- reference: #1667, #1671, #1674; owner decision 2026-12-06.

## MCP endpoint: dispatch, seam and tool rules (#1750)
- behaviour: `/mcp` runs each tool as an in-process call to one allow-listed REST route; the route's own auth, scopes, permissions and throttles decide. `ScopedJWTAuth` skips only DOT's `verify_request` for a request that carries the dispatcher-set Python attribute `_mcp_dispatch_token` whose checksum matches the bearer; every other app-token check still runs. Public reads (`search_public_events`, `get_public_event`) run as anonymous sub-requests. Session and impersonation JWTs get 401 on `/mcp`. `NotImpersonated` is not on mapped routes because it refuses every app token.
- boundary: a way to set the marker from outside (header, query, environ), a tool mapped to a route that does not use `ScopedJWTAuth` (non-anonymous tools), a tool that returns person data (names, emails, attendee/member/holder lists), a questionnaire evaluation tool, a notifying/public write without the confirm gate, or a tool that deletes rows or replaces a set without `confirm: true` and a preview of what changes (ADR-0022 rule 7) is a valid finding.
- reference: ADR-0022; owner decisions 2026-12-07.

## MCP previews fail closed (#1762)
- behaviour: a confirm-gated tool's preview reads REST routes with the caller's auth. A non-2xx preview read stops the call, so the user never confirms without the preview's facts. Event previews read event-admin routes that need `EventPermission("invite_to_event")`; a staff member with the write permission (for example `delete_event` or `manage_tickets`) but without `invite_to_event` gets a 403 from the preview, so the preview step fails for them. The workflow is preview, then confirm. A call that sends `confirm: true` at once skips the preview, and the write route applies its own permission check. This is rare (the default is True) and safe.
- boundary: a preview that proceeds without a required fact (for example the announcement audience), or a preview that shows person data, is a valid finding. A tool that is only stricter than its route through this preview gate is not.
- reference: #1762; lead decision 2026-12-10. Follow-up idea: per-read required/optional preview reads.

## MCP potluck items: names are event content (#1762)
- behaviour: `list_potluck_items` and `update_potluck_item` return an item's `name`, `item_type` and `quantity`, even for items an attendee created. They drop the attendee-written `note` and never return the creator or the assignee: the list and update tools return only the `is_assigned` (anyone holds it) and `is_owned` (the caller holds it) booleans; update returns them correctly since #1808.
- boundary: a potluck tool that returns `note`, a creator or assignee id/name, or any claim history is a valid finding.

## Potluck: attendee app-token twins and quiet closed creates (#1911, #1908, #1828)
- behaviour: the `me:potluck` scope reaches only the `attendee-*` twin routes. `AttendeePotluckPermission` has no owner/staff shortcut on `potluck_open`; entitlement is `user_may_hold_potluck_claims` (which counts owner/staff as entitled, as in the app). The session routes keep `PotluckItemPermission`, which lets staff create on a closed potluck. A claim ignores `potluck_open`, in the app and in MCP.
- behaviour: an item created while `potluck_open` is false sends no notification (owner decision 2026-12-21, #1908); claims and unclaims on a closed potluck still notify. An automatic claim release notifies like a manual unclaim, except when the event is cancelled or the item is deleted in the same transaction (event-delete cascade).
- behaviour: owner and staff can use the `me:potluck` twins without a ticket or RSVP, because `user_may_hold_potluck_claims` counts them as entitled. This is parity with the app; the scope label and the tool text say "attend or organize".
- behaviour: a claim (and an add-and-claim) re-checks entitlement under `FOR SHARE` locks on the user's ticket and RSVP rows, then locks the item (the release signals' order: ticket/RSVP, then item). A concurrent RSVP YES→NO or ticket cancel is therefore either refused (403) or released after the claim commits. The remaining gap: losing owner/staff status at the same moment has no row to lock, so a claim can land just after the role is removed. Accepted.
- behaviour: the list twin returns `note` over REST for any event the caller can see, like the session list; only the MCP tools drop it.
- boundary: a `me:potluck` route that lets staff skip the attendee rules, a claim for another user, or a release storm on event cancel/delete is a valid finding.
- reference: #1762; owner decision via lead 2026-12-09.

## org:settings scope and update_contact_email
- behaviour: `org:settings` maps `edit_organization`, so app tokens with it can edit the organization profile (`PATCH /organization-admin/{slug}/profile`, profile fields only), branding, tags, venues, seating layouts and resources over REST and MCP. `update_contact_email` and the full `PUT /organization-admin/{slug}` are session-only on purpose (financial identity in the response; membership policy, payment instructions and revenue cadence in the body). MCP drops every `billing_`/`vat_`/`tax_`/`stripe_` key except the pricing facts in `KEEP_KEYS` (`vat_rate`, `vat_country_mismatch`; #1756), at any depth, so a VAT rate shows over MCP but `vat_id` and the billing fields never do. `vat_exemption_reason` stays hidden on purpose on every tool except the three admin ticket tier tools (`list_ticket_tiers`, `create_ticket_tier`, `update_ticket_tier`), which keep it through the per-tool `keep` of `Tool` (#1762); `KEEP_KEYS` matches by name at any depth, and the organization's field is free billing text, so it must never go into `KEEP_KEYS`.
- boundary: another route that redirects money, ownership, identity or outgoing email, returns financial identity, or sets membership policy and becomes reachable through `org:settings` is a valid finding.
- reference: ADR-0022; owner decision 2026-12-07.

## MCP ticket attribution returns UTM tag values (#1762)
- behaviour: `get_event_ticket_attribution` and `get_organization_ticket_attribution` return the `utm_source`, `utm_medium`, `utm_campaign` and `utm_content` values with a count per bucket, as the REST route does for the same organizer. The values are campaign labels from links the organizer made; the tools return no buyer field.
- boundary: a tool that returns a buyer, ticket or user field next to a bucket, or attribution for an event the caller cannot manage, is a valid finding. Per-recipient tags that an organizer puts in their own links are the organizer's data, not a leak by the tool.

## Questionnaire answers stay out of MCP and behind Turnstile (#1822)
- behaviour: the two answer routes (`submit_questionnaire`, `submit_membership_questionnaire`) take session JWTs only and need a `turnstile_token` for a `ready` submission when Turnstile is configured. Cloudflare rejections fail the request. During a Cloudflare outage, a 5xx, or an `internal-error`, the shared verifier accepts any nonempty token without checking it (deliberate fail-open). Draft saves skip the token (autosave cannot use a single-use token). The guest route `submit_guest_questionnaires` (#2118) is anonymous, refuses a signed-in caller and needs a `turnstile_token` for every request when Turnstile is configured. No MCP tool, OAuth/MCP access token or API/app token may answer or submit a questionnaire. A client with a session JWT can call the routes. `test_no_tool_answers_a_questionnaire` guards the catalog.
- boundary: a tool or app-token route that answers a questionnaire, an LLM evaluation started before the token check, or a `ready` submission accepted without a token while Turnstile is on is a valid finding. Turnstile on draft saves, poll votes or organizer editing is out of scope.
- reference: maintainer decision 2026-12-10.

## OIDC SSO on custom domains (#1891)
- behaviour: a tenant OIDC sign-in reaches the custom domain with a hand-off token (`oidc-login-tenant`, about 60 s, single use). It arrives only after the user confirms the destination on the platform page `/auth/oidc/confirm`. The token can only give a session bound to that host, and it is re-checked at exchange. This is not an "account token on a tenant domain". A tenant host can receive the hand-off for a login that the user confirmed for that host.
- boundary: a hand-off or session that is valid for a different host, a platform session from a tenant flow, a hand-off sent without the platform confirm, or a tenant login that skips the host re-check is a valid finding. Exception: during a rolling deploy, an older release's callback ignores the tenant host in the state entry and completes a normal main-site sign-in in the same browser. No token reaches the custom domain, so that outcome is not a finding.
- reference: #1891; docs/architecture/white-label.md.

## Staff and superusers cannot use SSO on custom domains (#1891)
- behaviour: the callback refuses staff and superuser accounts for a tenant flow (`oidc_staff_tenant`), and the exchange refuses them again. They sign in on the main site.
- boundary: a staff or superuser tenant session created through OIDC is a valid finding. The refusal itself is not.
- reference: #1891.

## OIDC confirm routes: one 401, token kept on a mismatch (#1891)
- behaviour: `POST /auth/oidc/confirm/describe` and `POST /auth/oidc/confirm` return the same 401 for every failure. A wrong `Origin` or a missing or wrong `oidc_confirm` cookie does not burn the pending token. The token is single use only when the confirm succeeds, and it lives 5 minutes.
- boundary: a route that gives different answers that tell a caller which check failed, or a token that works twice, is a valid finding. A token that stays valid after a mismatch is not: the cookie and the `Origin` check already bind it to the browser.
- reference: #1891.

## NotTenantSession passes requests without JWT claims (#1891)
- behaviour: `NotTenantSession` reads the claims of the session JWT. A request with no claims, such as an OAuth app token, passes. The guard exists to keep a tenant session from creating a credential that outlives it. App tokens are not tenant sessions.
- boundary: a credential-minting route that a tenant session can reach, because it lacks the guard, is a valid finding. A claim-less request that passes the guard is not.
- reference: #1891; docs/architecture/white-label.md.

## OIDC exchange binding: a refusal burns the hand-off (#1897)
- behaviour: `POST /auth/oidc/exchange` consumes (blacklists) a hand-off token on every binding refusal: a bound token with a missing or wrong `binding`, and an unbound token while `OIDC_EXCHANGE_REQUIRE_BINDING` is on. So whoever sees the callback URL can end that sign-in; the user starts again. This is deliberate: `binding_hash` is chosen by whoever built the `/start` link, so a token that its own frontend could not redeem must not stay redeemable for the holder of another secret. The confirm routes (previous entry) keep the opposite rule because the API picks that secret. Do not align the two.
- boundary: a refused hand-off that can still be redeemed afterwards, or a bound token redeemed without the matching secret, is a valid finding. The sign-in DoS by a URL holder is not.
- reference: #1897; docs/architecture/auth-sessions.md ("Browser binding of the hand-off").

## A tenant session can edit the profile; account takeover needs a secret (#1891)
- behaviour: a tenant session can still edit the profile. Email change needs the current password plus a link sent to the new address. Account deletion and password reset need a link mailed to the account address. 2FA changes need the password. Starting an ownership transfer needs a usable password that checks out (and the OTP when 2FA is on), so it stays open to tenant sessions without NotTenantSession. So a tenant session cannot take over the account. The owner of the domain does not read the account mailbox.
- boundary: a route that changes email, password, 2FA, transfers ownership or deletes the account from a tenant session with no password and no mailbox link is a valid finding. Profile edits are not.
- reference: #1891; open check result.

## Staff digest of skipped documents fails closed on the stored event (#1913)
- behaviour: a staff member gets a skipped invoice or credit note in the daily digest only when they hold `manage_tickets` on every event of its payments AND on its stored event (copied from the source invoice's first payment). A credit note for event B of an invoice stored under event A therefore needs A and B. Staff denied only on A do not get it. The owner gets every document.
- boundary: a staff member who receives a document while lacking the permission on one of its payment events or on its stored event is a valid finding. A staff member who misses a document because of the stored event is not: this is deliberate until the covered events are recorded when the document is created (#1924).
- reference: #1913, #1924; `src/events/service/skipped_fiscal_document_service.py` (`_send_digest`, `_staff_document_groups`).

## Event overrides do not apply to organization or series actions (#1917)
- behaviour: a per-event staff override decides only on paths that act on one event: `EventPermission`, `ManagePotluckPermission`, `PollPermission` for a poll of an event, the inline event-admin checks and the Telegram invitation-request buttons. `CanDuplicateEvent` uses the `default` map: a duplicate is a new event of the organization, so an override on the source event does not grant `create_event`. Organization, series, questionnaire and series-pass-link checks also use the `default` map.
- behaviour: routes gated by the `default` map that target one event (poll create, announcements to one event) add the event check on top. They need the permission in the `default` map AND for the event, so an override that only grants it for the event does not open them. The announcement read routes (list, detail, recipient count) use the `default` map only.
- behaviour: permissions are checked when a staff member acts. A scheduled announcement is checked when it is scheduled; the beat task sends it later without a new check, so a later override (or default-map change) that revokes `send_announcements` does not cancel it. The owner or a permitted staff member can unschedule it.
- behaviour: an event's series is a field of the event. `edit_event` on the event (from the `default` map or the override) may set or clear `event_series_id`, as before #1917; the series pass coverage rules still apply.
- boundary: a path that acts on one event and ignores that event's override is a valid finding. So is a path that lets an override on one event grant an action on another event, on the series or on the organization.
- behaviour: permission checks run on the row the controller or permission class loaded, before the service takes its row lock; the service does not check again under the lock. This is the pattern of every object-permission route. A concurrent change by another permitted user (moving a poll or an announcement to another event) between the check and the lock is not re-checked.
- behaviour: deleting an event deletes its polls (`Poll.event` cascade, #1816). `delete_event` on the event (from the `default` map or the override) is enough; the owner-only rule applies to the poll delete route only.
- reference: #1917; owner decision on #1918 (2026-12-17): series pass notices need the permission on every covered event.

## A guest "no" or "maybe" for an event that the request cannot open
- behaviour: `POST /events/{event_id}/rsvp/{answer}/public` with `no` or `maybe` for an unknown or hidden event (also behind an ended invitation link) answers the same 200 for every such request. Nothing is saved and no link is claimed. The confirmation email goes only to a guest who said yes to that event.
- boundary: an answer that differs between such requests, an email to anybody else, or a write before the confirmation is a valid finding. A "yes" keeps its 404 and 410.

## One ticket over the limit
- behaviour: an invitation with `overrides_max_attendees` lets a person without a ticket buy one ticket of a tier with no seat and no group, although the event maximum or the tier quantity is reached. So `quantity_sold` can be higher than `total_quantity`, and the attendee count higher than the maximum. A pending waitlist offer (not cutoff) still lets its holder buy one ticket, so the event can end over its maximum by one ticket for each open offer, also when the organizer lowered the maximum or the venue capacity while offers were open (tickets only).
- boundary: a second ticket over the limit for one person, a ticket over a sector capacity, a seated or group ticket, or a box office or series pass sale that uses the waiver is a valid finding.
- reference: `docs/architecture/eligibility-pipeline.md` ("One ticket over the limit").

## A Revel draft neither stops nor starts an outside sale
- behaviour: a live platform listing of a draft event keeps selling, because an imported event starts as a draft while its sale runs on the platform. The import sets public or unlisted visibility from the platform, so to publish the event keeps the sale. When the organizer chose private visibility or added a required event checkbox, to publish it stops the sale. A push of the draft leaves hidden ticket classes hidden, also when the tier is no longer paused in Revel, until the organizer resumes the listing or opens the event.
- behaviour: a tier that the import paused (`TierLink.paused_by_import`) stays on sale outside until the organizer pauses the listing, or resumes the tier and pauses it again. A tier that is skipped only for `tier_no_capacity` keeps its class on the platform. A push does not change or delete that class, but it can hide or show it.
- behaviour: a class that is not free and has no price is not imported. Like every class that Revel does not manage, it stays on sale on the platform after a stop, and the report names it.
- boundary: a live listing of a non-draft event that is private, members-only, hidden, closed, cancelled screened by a questionnaire or with a required event checkbox, and is never stopped is a valid finding (a cancelled event with auto-sync on is cancelled by the push).
- reference: ADR-0017 (amendment 2026-12-28).

## `name_check_pending` does not read the account
- behaviour: the register mark compares the name that staff typed into the entry with the blacklist. It can differ from the result of the automatic link when the account has another name.
- boundary: a register response that tells staff whether an account exists for an entry's email, or that uses the account's name for the mark, is a valid finding.
- reference: `docs/architecture/member-register.md` ("Name check").

## Register adoption without a name check
- behaviour: `adopt_unlinked_record` links an entry with the same verified email when the person becomes a member another way. It runs no name check: a member is not asked to verify. A personal invitation claim and an application approval have no name check either.
- boundary: adoption for a person who is not becoming a member, or an automatic email-verification link without the check, is a valid finding.
- reference: `docs/architecture/member-register.md` ("Name check").

## A ban ends the "yes" on upcoming RSVP events, not the ticket
- behaviour: after a new ban commits, a task changes the person's "yes" to "no" on RSVP events that have not started, and the waitlist runs. Tickets stay. A "yes" that staff record after that stays. People who were banned before this rule existed keep their old "yes" (no backfill). The banned person is not told.
- behaviour: a "yes" that staff record in the seconds before the task runs becomes "no". A second new entry that matches the same person ends the "yes" again. If the task is lost, the "yes" stays until staff change it. A phone number change of an account does not start the task, and neither does a verified email or Telegram connect that matches only an entry linked to another account.
- boundary: a new ban by one of the two ways (blacklist entry, BANNED on the member page) that does not start the task, a place that is not given to the waitlist, or a person who can say "yes" themselves after the ban is a valid finding.
- reference: `docs/architecture/waitlist.md` ("After a ban").

## Checkbox answers: who is asked, and when
- behaviour: a guest confirmation by email stores the answers of the request and does not check the current checkboxes. A box that was added, edited or made required in the hour of the link does not block it. A token from before #2071 has no answers, so a required box refuses it.
- behaviour: box office sales and comps, staff RSVPs and pass tickets issued after the purchase have no answers and are never refused for a required box. An optional box that the client does not send passes and is not stored.
- behaviour: a repeated "yes" with an account needs no answers when the newest stored ones accept every box required now. A guest "yes" is always asked.
- behaviour: OAuth apps with the scope of the route see `has_checkbox_answers` on tickets and RSVPs. The answers are `null` for them.
- behaviour: the attendee export has the checkbox answers for everyone who can export (`manage_event`), also without `manage_tickets` or `invite_to_event` (owner decision 2026-12-30). An OAuth app can start the export but cannot read its result.
- behaviour: register copies of the answers stay after the ticket, the event or the account is deleted, like the other acceptance evidence.
- behaviour: a required checkbox that is added to a tier with a live outside listing counts from the next push. With auto-sync off, the class stays on sale until the organizer pushes, as for the other tier-level listing rules. A required checkbox on the event stops the sale at once.
- boundary: a self-service path that issues a ticket or saves a "yes" past a required box, a stored text that comes from the request, an answer that changes after it is stored, or an answer in an API list, an app token response or an MCP tool is a valid finding.
- reference: `docs/architecture/checkboxes.md`.

## Day memberships for other people: the ban rule
- behaviour: the checkout refuses a person who could not buy their own ticket (`day_member_refused`), with one answer for every reason. So a buyer can conclude that something blocks this person (owner decision). At most 5 refused checkouts in 24 h limit the testing of a list.
- behaviour: a similar name stops the checkout unless the address belongs to a trusted account of the organization (active member, whitelisted, staff or owner). So the answer can depend on the account of the address (owner decision). Refusals for similar names count for the same limit, for guests too.
- behaviour: a ban after the purchase does not touch the ticket. At the check-in a banned person is let in without a membership, and staff see `banned`. The buyer sees `checked_in` in each case.
- boundary: an answer that tells the reasons apart, a register record for a banned person, a state after the purchase that shows a ban to the buyer, or a ban flag for an OAuth app token is still a bug.
- reference: `docs/architecture/member-register.md` (Day memberships for other people); #2072.

## Day memberships for other people: what stays on the row
- behaviour: a `TicketDayMember` row stays after a deletion, without personal data: it marks the ticket as "for another person". Keyed hashes of declined addresses stay until the clean-up. A confirmed row keeps its random `code`, so that a second scan says "already checked in".
- boundary: a name or email on an `erased` or `confirmed` row, a hash that survives the clean-up, or a way to turn such a ticket into the buyer's own is still a bug.
- reference: `docs/architecture/member-register.md` (Day memberships for other people); #2072.

## Day memberships for other people: who sees an address
- behaviour: the ticket search of staff finds a waiting person by the full email address only (upper and lower case ignored), not by a part of it. The search by the buyer's email also matches parts. The answers do not show the address before the check-in (owner decision).
- behaviour: the email and the page of the person name a guest buyer without a name by their email address, but never in the subject (owner decision). A buyer with an account and without a name is never named by an address.
- boundary: the person's address in a staff answer, a search with an app token that finds a person, a hit on a part of the person's address, a hit after the deletion or cancellation, or the buyer's address in the subject, on the row or in a log is still a bug.
- reference: `docs/architecture/member-register.md` (Day memberships for other people); #2072.

## Day memberships for other people: cancellation email and saved files
- behaviour: the cancellation email is sent once and can be lost (a crash, a broker failure, a cancellation during the send of the ticket email). It can come twice only when the mail server took the message and the connection ended before its answer: a failed send is tried again, because a lost email is worse than a second copy. The data is deleted in each case.
- behaviour: a downloaded PDF or a saved wallet pass keeps the person's name after a deletion. Its code no longer works. There is no wallet update service.
- behaviour: a cancelled event that opens again leaves its tickets for other people without a person. The buyer's own waitlist offer can be used for another person.
- boundary: two cancellation emails for another reason, a name or address that stays longer than the clean-up, a file with the ticket id or data of the buyer, or a stored file of the person is still a bug.
- reference: `docs/architecture/member-register.md` (Files of the person, Cancellation); #2072.

## Day memberships for other people: suppressed and failed emails look the same
- behaviour: `events.send_day_member_email` sets only `email_failed_at` for a suppressed address and for a send that failed all retries. The buyer sees `not_sent` for both.
- boundary: any answer that tells the two apart, or a send to a suppressed address, is still a bug.
- reference: `docs/architecture/email-sending.md` (Emails that are not logged); #2072.

## Day memberships for other people: neutral answer for a declined address
- behaviour: an unconfirmed guest who pays online and enters an address that declined gets `day_member_limit`, not `day_member_declined`. The caller did not prove their address.
- boundary: the address must still be refused. An answer that tells an anonymous caller what another address holds is still a bug.
- reference: `events/service/day_member_rules.py`; #2072.

## Day memberships for other people: the organizer notice on copies and new versions
- behaviour: a copied tier (duplicate, recurring occurrence) gets the confirmation of its source within the same organization, with the same user, time and version. A new notice version does not stop tiers that are on sale; it is asked at the next change that needs a confirmation.
- boundary: a confirmation that moves to another organization, a tier without any confirmation that takes a person, or an app token that confirms is still a bug.
- reference: `events/service/day_member_notice.py`; #2072.

## A new guest account gets the typed name and pronouns at the request
- behaviour: an anonymous guest RSVP or checkout that creates the guest account stores the typed first name, last name and pronouns on it at once, before the email link is confirmed. A later guest request never changes them (owner decision: the pronouns are treated like the name). A paid online guest gets no email link, so a write at the confirmation would lose them.
- boundary: a guest request that changes a stored name or pronouns, also an empty value, is still a bug. So is an unconfirmed paid guest whose profile staff can see: they see only what is on the ticket.
- reference: `events/service/guest.py` (`get_or_create_guest_user`); #2117.

## The attendee export shows the notes and the typed pronouns to everyone who can export
- behaviour: the attendee export has the note of a ticket purchase, the note of an RSVP and the pronouns that a guest typed for a ticket. Everyone who can export (`manage_event`) sees them, also without `manage_tickets` or `invite_to_event` (owner decision 2026-12-30, the same rule as for the checkbox answers). An OAuth app can start the export but cannot read its result.
- boundary: the profile pronouns of an unknown or erased holder in the export, or a note or typed pronouns in an app token response, a webhook, an MCP tool, the ticket PDF or the check-in, is still a bug.
- reference: `events/service/export/attendee_export.py`, `docs/architecture/exports.md`; #2116, #2117.

## Questionnaire answers of guests: the same answer for every address
- behaviour: `POST /events/{event_id}/questionnaires/public` answers "check your email" for every address that can use a guest action, also when the person answered before, is approved or rejected, or got 3 emails in 24 h (then no email goes out). A full account gets `guest_account_exists` and a banned address 403, as in the other guest routes (owner decisions 2026-12-30).
- behaviour: with the event setting on, the answer to an anonymous RSVP "yes" or a cart does not depend on the questionnaire answers that are stored for the address. The click on the email link checks the questionnaire. An online cart takes this way when the event has a questionnaire and the invitation link of the request does not waive it. An address with a personal waiver or a member exemption thus confirms too. There is no hold before the click, so a tier can be sold out at the click.
- behaviour: a repeated click on the link of such an online cart returns the reservation of the first click while it can be paid, also when the link is older than one hour. Only the person with the emailed token gets it. An expired link never reserves or issues anything.
- behaviour: after the deadline every address is refused, also one whose invitation by email waives the deadline. Only the waiver of the invitation link in the request counts.
- behaviour: `POST /guest-questionnaires/confirm` returns the invitation link token of the request (`event_token`) while the pending answers exist, so the page can open a private event. The requester had the link and gave it for this address (lead decision 2026-12-30). The uses of a link limit the places, not the number of people who send answers. An expired or used confirmation token returns none.
- behaviour: a person with a ban in the organization gets the same answer at the request, and `guest_questionnaires_closed` at the click. The request must not show the ban.
- boundary: any response, status, error or link use of an anonymous request that depends on the stored answers of the address is a bug. So is an online cart that reserves in a request that did not check the questionnaire. A tier that becomes online between the request and the click is no finding: the click proved the address.
- reference: `events/service/guest_questionnaires.py`, `events/service/guest_cart_store.py`, `StoredAnswers` in `events/service/event_manager/enums.py`; #2118.

## Guests at a full event or a sold out tier: the link of the request decides
- behaviour: the event maximum and the tier quantity apply to an anonymous RSVP "yes" or cart for every address. Only an invitation link in the request that may exceed capacity lifts them. A personal invitation that may exceed capacity counts at the click on the email link, or after a login (owner decision 2027-01-02).
- behaviour: an RSVP or a cart that is confirmed by email claims the link at the click, and the request takes no use of it. A click takes a use only when the link gives the person something new. The first such click gets the last use: a later click with a used-up link is refused on a full event (owner decision 2027-01-02). A link that expired or was deleted before the click does not count either, as for the guest questionnaires. A paid online cart that reserves in the request claims the link there.
- boundary: a capacity answer to an anonymous request that depends on the personal invitation of the typed address is a bug.
- reference: `link_waives_capacity` in `events/service/capacity_waiver.py`, `personal_capacity_waiver` in `EligibilityService` and `BatchTicketService`.

## Questionnaire answers of guests: the delete link
- behaviour: the link has no expiry and also works after the guest becomes an account or the event is deleted. While a submission of the request exists, it deletes all answers of the person to that questionnaire, later ones too. After that, later answers have only their own link. With `per_event=False` the approval ends on every event. Tickets, RSVPs and member register entries stay.
- behaviour: a rejected submission keeps its row and verdict without any content, so the attempt limit and the waiting time still count (owner decision 2026-12-30). An approved or pending one is deleted, and the person can answer again. Staff cannot evaluate a submission without content through the API. The Django admin (superusers) does not stop it.
- boundary: a GET that deletes, a link that reaches the answers of another person or of another questionnaire, or content that stays on a rejected submission is still a bug.
- reference: `events/service/guest_questionnaires.py` (`delete_answers`); #2118.

## The questionnaire result always goes to a guest by email
- behaviour: for a guest, `QUESTIONNAIRE_EVALUATION_RESULT` ignores silence, the email switch, a disabled type and the digest (owner decision 2026-12-30). A guest cannot see the result anywhere else. A suppressed address still gets nothing.
- boundary: an account that gets it against its settings, or another type that ignores the settings of a guest, is a bug.
- reference: `GUEST_REQUIRED_EMAIL_TYPES` in `notifications/enums.py`; #2118.

## The attendee list says who is owner or staff (#2134)
- behaviour: each person in the attendee list of an event has `role`: `owner`, `staff` or `null`. Everyone who can see the person in the list sees the role. Owners and staff have no opt-out for the label (owner decision 2026-12-31). The role never adds a person to the list.
- boundary: a role that puts a person in the list, or a role on a person the viewer cannot see in the list, is a valid finding.
- reference: `events/service/attendee_list.py`.

## Member changes in the Django admin
- behaviour: an edit of an existing member uses `update_member` with the API rules (#2151). One rule differs: a platform admin can ban a staff member; the API allows this only to the organization owner (owner decision 2027-01-01).
- behaviour: a member row that is added in the admin is a plain insert and does not touch subscriptions. Set to active makes no Stripe call, and a paused subscription stays paused, as in the API.
- behaviour: on the organization page a pause runs after the commit, one transaction for each member. A failed pause does not change the status and shows an error. The other edits of the page stay, also those of the same member row, and the error says so.
- boundary: an admin edit of an existing member's status that leaves a live subscription billing, or a pause that replaces a newer status, is a valid finding. The delete of a member in the admin is #2152.
- reference: `docs/engineering-notes.md` ("Lock order"), `src/events/admin/member_status.py`.
