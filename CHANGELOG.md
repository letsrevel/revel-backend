# Changelog

All notable changes to the Revel Backend are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Release authors: a release that the previous release's code cannot run against needs a `Restore-only` marker. See "Restore-only releases" in [CONTRIBUTING.md](CONTRIBUTING.md#restore-only-releases).

## [Unreleased]

### Changed

- Tickets and passes that stay after an account deletion are now removed when their time is over, with the holder's name, email address and billing details (#2100).
  - A ticket goes 120 days after its event, also when it was cancelled or has an open refund or dispute.
  - A series pass goes 120 days after its last covered event, when its series has no upcoming event.
  - A cancelled pass does not wait for upcoming events, or for events that the series pass covers later.
  - A pass that never covered an event stays.
  - A removed active pass gives its place on a limited pass back.
  - The attendee count of the past event goes down with each removed active or checked-in ticket.
  - A removed ticket is no longer in the lists and exports.
  - The revenue, the sold count of the ticket tier, and the issued invoices and credit notes do not change.

### Fixed

- A membership that a person paid after it ended no longer stays active in Stripe when the first cancel fails (#2169).
  - The nightly check sends the cancel again until Stripe confirms it, for 30 days.
  - Revel does not return the first payment, so staff still refund it by hand.
- The waitlist of a full event no longer gets the notice of a free place after the event has ended (#2100).
- A kept ticket of a deleted account that was cancelled later stays for its full time, also when the deletion of the account runs again (#2100).

### Deployment

- Migration `events/0192_held_pass_last_covered_end` adds one nullable column and changes no data.
- Migration `events/0193_remove_due_kept_holdings_periodic_task` adds a daily task that is switched off.
  - Run `python manage.py remove_due_kept_holdings` to see the counts.
  - The command deletes nothing without `--apply`.
  - Then switch on "Remove due kept tickets of deleted accounts" in the admin.
  - The first runs also remove everything that is already overdue.

## [3.43.0] - 2027-01-02

### Added

- The membership payment list of an organization can also show the succeeded and refunded payments of deleted accounts, without the name (#2140).
  - Set the new query parameter `include_removed=true`.
  - The default is `false`, and the list then stays as it was.
  - With the parameter, the succeeded and refunded rows add up to the membership total of the revenue report.
  - API schema change for all clients: `subscription_id`, `plan_id`, `period_start`, `period_end` and `payment_method` of this list can now be null.
  - They are null only for payments of deleted accounts.
  - A plan filter hides these payments, because they have no plan id.

### Changed

- The organization summary and the operator summary now use the same rule as the revenue report for ticket payments and refunds (#2140).
  - A payment counts only while the tier of its ticket is an online tier.
  - A pass that was paid online and gave a ticket on an offline tier no longer counts here, because the report shows it as an offline sale.
- The `unhandled_exception` log of the API follows the failure log rule.
  - It has `error` (the type and the codes) and `exception` (the frames) in place of the `traceback` and `exception_message` fields.
  - A database error adds its SQLSTATE and, when available, the constraint, table and column, in this log and in other failure logs.
  - More request keys are hidden, and the `path` field of the request and error logs shows `REDACTED` in place of a token segment.
- On a full event or a sold-out ticket type, a guest needs an invitation link that may exceed capacity to say "yes" or to get a ticket.
  - A person with a personal invitation logs in or creates an account first.
- A guest RSVP or order that is confirmed by email uses the invitation link at the click in the email, not at the request.
  - A click takes a use of the link only when the link gives the person something new.
  - The first such click gets the last use.
  - A link that ends before the click no longer counts.
  - A paid online order that reserves at once still uses the link at the request.

### Fixed

- The money totals of the organization summary and the operator summary stay the same after a buyer deletes the account (#2140).
  - The organization summary is now also sent when its only activity is an online ticket sale of a deleted account.
- A late Stripe event no longer counts a failed refund of a membership payment again (#2141).
  - The payment is no longer marked as refunded, and the live subscription is no longer cancelled.
  - Revel now always reads the current refunds from Stripe.
  - If Stripe does not answer, nothing changes until Stripe sends the event again.
- A later Stripe event no longer moves the date of a partial refund of a membership payment (#2141).
  - The date now moves only when the refunded amount goes up, so the refund stays in its period of the revenue report.
  - Dates that are already stored do not change.
- Deleting a member in the Django admin now has the same effect on live subscriptions as in the API (#2152).
  - The live subscription ends, and Stripe stops the billing.
  - This applies to the delete page, to the delete checkbox on the organization page and to the bulk delete.
  - On the organization page, the delete is refused if the user of that member changed after the page was opened.
- A person who becomes a member again keeps the new membership when Stripe ends their old subscription late (#2152).
  - Before, this cancelled the new membership if the old subscription had a pending downgrade.
- The Django admin no longer moves a member with a live subscription to another user or organization (#2153).
  - It shows an error, and nothing is saved.
  - Staff must end the subscription first.
  - Before, the first user stayed subscribed and Stripe kept billing them.
- A save of more Django admin pages that were opened earlier no longer puts old values back (#2154).
  - On the event page: invitations and waitlist entries.
  - On the organization page: event series, venues, questionnaires and staff.
  - On the pages of a membership tier and of an event invitation.
  - An edited row is refused if it changed after the page was opened.
  - The error asks for a reload of the page.
  - A row that was removed after the page was opened no longer blocks the save, unless you edited that row.
  - The same applies to a row that links to something that was deleted meanwhile, for example a membership tier.
- Email digests no longer lose or skip notifications when the hourly digest job runs late, is missed or stops early (#2105).
  - A daily or weekly digest goes out at the next run of the job, not a day or a week later.
  - A digest starts at the last run that served the user, so a gap between two runs or the 25-hour day in autumn loses nothing.
  - A notification is marked as sent only if it was in the email.
  - If the job stops in the middle, the next run sends what is left.
  - A digest can go out twice only if the job stops in the moment between the send and the save of its record.
  - A notification that cannot be shown in the email is left out and logged as an error, and the rest of the digest goes out.
  - An error in the digest of one user no longer stops the digests of the other users.
  - A change of the digest settings, or an unsubscribe, while the job runs is respected.
  - If you move the send time to a time that is past but later than your last digest run, the next run sends one digest with the new notifications, outside the usual send time.
  - A change from a weekly to a daily or hourly digest can also send one digest outside the usual send time.
  - That digest holds the notifications since the last weekly digest, which were lost before.
  - The digest job starts to track each user at its first run after this release, so a digest that was missed before that run is not sent late.

## [3.42.1] - 2027-01-01

### Fixed

- A save in the Django admin no longer puts back an old status or tier of an organization member (#2144).
  - A member row that you did not edit on the organization page is not written.
  - An edited row, and each save on the member page, is refused if the member changed after the page was opened.
  - The error asks for a reload of the page.
  - A member row that was removed after the page was opened no longer blocks a save of the organization page, unless you edited that row.
- A change of a member's status in the Django admin now has the same effect on live subscriptions as in the API (#2151).
  - Banned or cancelled: the live subscription ends, and Stripe stops the billing.
  - Paused: the live subscription is paused too.
    - A subscription that is already set to end at the end of its period is not paused, and it still ends then.
  - Active: a paused subscription stays paused.
  - The admin refuses these changes, as the API does:
    - A ban of the organization owner.
    - The status "awaiting payment" set by hand.
    - A change from "awaiting payment" to active or paused.
    - A tier that differs from the plan of the live subscription.
  - If Stripe does not answer, the member is not paused, and the admin shows an error.
    - On the member page, nothing is saved.
    - On the organization page, only the status stays as it was, and the other edits are saved, also those of the same member.
- A save of a Django admin page that was opened earlier no longer puts old values back (#2150).
  - On the event page, an RSVP or a waitlist offer that you did not edit is not written.
  - On the organization page, a membership tier that you did not edit is not written.
  - An edited row is refused if it changed after the page was opened.
  - The same applies to each save on the pages of an RSVP, a waitlist offer, an invitation request, a whitelist request, a membership request and a membership record.
  - The error asks for a reload of the page.
  - A row that was removed after the page was opened no longer blocks the save, unless you edited that row.
    - This applies to RSVPs, waitlist offers, tickets and ticket tiers on the event page, and to membership tiers on the organization page.

## [3.42.0] - 2027-01-01

### Changed

- **An account deletion no longer changes the organizer's revenue** (#2099).
  - Each ticket and membership that was paid stays in the revenue pages and in the revenue & VAT report.
  - Revel keeps the date, amount, tax, country, refunds, ticket number, payment references and what was sold.
  - The record has no name and no email address.
  - In the membership sheet of the report, the name and the email address of a deleted member are empty.
  - A refund that Stripe reports after the deletion is in the revenue too.
  - Revel deletes these records after 10 years.
  - The time starts at the end of the year of the sale, of the event or of the last refund, whichever is later.
  - When the event of such a sale is deleted later, the sale stays in the totals of the organization and in the report.
    - It is not in the list by event, so that list can sum to less than the totals.
  - Sales of accounts that were deleted before this release do not come back.
- Platform fee invoices: a ticket without a platform fee stays in the ticket count and the ticket revenue after its buyer deletes the account (#2099).
  - No fee changes.
- Refunds made in the Stripe Dashboard for a purchase of several tickets, when some of them were removed with the account (#2099):
  - Revel records a refund of the whole remaining amount on all of the tickets.
  - For a part refund, Revel tells the organizer and does not guess the ticket.

### Deployment

- Migration `events/0190_sale_records` adds columns and one table, and changes no data.
- Migration `events/0191_delete_expired_sale_records_periodic_task` adds the daily task that deletes old records.
- After a rollback to the previous release, a deletion keeps only the platform fee of a sale.
  - Those sales do not come back.
  - The previous release does not record a refund that Stripe reports for a kept sale. Check those refunds by hand, or replay the events after the next upgrade.
- After a rollback to the previous release, saved event permissions that name only some rights deny all the others for that event (#2137).
  - An event without any named right is not affected.
  - The general permissions of the staff member decide again after the next upgrade.
- The website can hide an event action that the API allows, until its own update for #2137 is deployed.
  - Deploy the backend first.

### Fixed

- A save in the Django admin no longer overwrites staff permissions that changed at the same time (#2136).
  - The organization page always keeps the stored per-event permissions.
  - On the organization page, an edited staff row is refused if its general permissions changed after the page was opened.
  - The staff page refuses a save if any of the permissions changed after the page was opened.
  - The error asks for a reload of the page.
- A staff member's permissions for one event change only the rights that they name (#2137).
  - A right that is left out now follows the general permissions of the staff member, not a standard value.
  - The API returns only the rights that are named for the event.
  - This applies to stored permissions too: some staff can get a right for an event that was "no" before, because their general permissions allow it.
  - Permissions that were saved through the API before this release name every right, so they do not change.

## [3.41.0] - 2026-12-31

### Added

- The attendee list of an event says who is the owner or a staff member of the organization (#2134).
  - The new `role` field is `owner`, `staff` or `null`.

### Fixed

- Hourly digest emails now go out at each hourly run, not about once a day (#2081).
  - Daily and weekly digests now go out once for a send time near midnight or at half past an hour.
- A save of a staff member's permissions keeps the per-event or default permissions that the request omits (#2130).
- Staff members can now have per-event permissions (#2130).
  - A save or a new staff member with `event_overrides` returned a server error, and nothing was saved.
  - The staff list and the permissions of a user with stored per-event permissions returned a server error.
- Contact message emails and notifications no longer link to a page that does not exist (#2131).

## [3.40.0] - 2026-12-31

### Added

- The attendee export shows how each attendee answered the checkboxes of the event and of the ticket tier (#2085).
  - Each different text has its own column, with "Accepted", "Not accepted" or "No answer".
  - A new sheet, "Checkboxes", has the full texts.
  - On a group ticket, only one row of the group has the answers.
  - The file does not change for an event without stored answers.
- **Ticket notes**: a buyer can add a note to a ticket purchase (#2116).
  - A buyer can send one note to the organizer, with an account or as a guest, for free and paid tickets.
  - The organizer turns it on for each event with the existing setting for RSVP notes, `accept_rsvp_notes`.
  - The note has 200 characters at most.
  - The limit of an RSVP note stays at 500.
  - The organizer sees it in the ticket list, in the notification about the new ticket and in the attendee export.
  - The buyer's privacy export contains it.
  - A deleted account leaves no note on a ticket that stays.
- **Guest pronouns**: a guest can give pronouns with an RSVP or a ticket (#2117).
  - They are always optional.
  - A new guest account gets them, and an existing one does not change.
  - The organizer sees them in the ticket list and in the attendee export, on the guest's own ticket.
  - A new name on the ticket removes them from the ticket.
- **Guests can answer the questionnaires of an event without an account** (#2118).
  - The organizer turns it on for each event with `accept_guest_questionnaires`.
  - It is off by default.
  - The guest confirms the answers with a link in an email within 24 hours.
  - The organizer does not see the answers before that click.
  - Several questionnaires of an event are confirmed with one click.
  - The result always comes by email.
  - A guest who needs a questionnaire for a paid ticket confirms the order with a link in an email, and pays after the click.
  - No place is reserved before the click on the order link.
  - The emails about the answers have a link to delete them.
  - An approval that depends on deleted answers then ends, and tickets stay.
  - Questionnaires with a file question are not open to guests.

### Changed

- English dates and times now show the day before the month and a 24-hour clock (#2108).
  - For example: "Friday, 6 February 2026 at 19:00 CET".
  - This applies to emails, notifications, documents and wallet passes.
  - The other languages do not change, except in the notification digest email.
  - The digest now uses the date format of each language, not one US format for all.
- A guest can put more tickets in one cart when the names have non-Latin letters or emoji (#2116).
- The attendee export has a "Note" column, also for the notes of RSVPs (#2116).
- Ticket and RSVP notes are shown as plain text on one line in Telegram and in-app messages (#2116).

### Fixed

- Waitlist: the notice about a free place goes out only when a full event gets a free place (#2041).
  - Before, it also went out when a ticket or an RSVP was deleted on an event that was not full.
  - A delete of many tickets or RSVPs sends one notice for each event, not one for each row.
  - A place that a running waitlist offer keeps counts as taken, as in the checkout.
- Waitlist: the notice about a free place that is not reserved now says so (#2041).
  - Before, it said that the person was selected from the waitlist.
- Waitlist: a person whose offer notice could not be created gets it at the next hourly run, and never twice (#2045).
- `GET /my-status` shows a remaining ticket to a person with a waitlist offer only on the tiers that the checkout sells them (#2048).
- The ticket tier list no longer marks a best-available tier of a standing sector as open to a person with a waitlist offer (#2048).
- Exports no longer fail when a text contains characters that a spreadsheet cannot store (#2085).
- A listing on an outside platform now uses the venue capacity (#2042).
  - A ticket type without its own quantity gets the lower of the event maximum and the venue capacity.
  - An event with a venue capacity and no maximum can now list such a ticket type.
  - A new venue capacity, or a delete of the venue, now updates an auto-synced listing of an event that has not ended.
- A resume of an outside listing no longer puts a ticket type on sale that Revel does not list there (#2086).
- The AI assistant preview for an event change mentions notifications only for changes that send them (#2016).
- The name or the pronouns of a guest, or a ticket note, with a NUL character now give `422`, not a server error (#2116).
- The emails that confirm a guest RSVP or a guest ticket order now say that the link works for 1 hour (#2118).
  - Before, they said 24 hours.

## [3.39.1] - 2026-12-30

### Fixed

- The two wallet badges in ticket and membership emails no longer stick out of a phone screen (#2072).
  - The second badge goes to a new line when there is no space for it.
- The email to a person who gets a day membership ticket no longer shows double parentheses around the contact address (#2072).
  - This was so in all languages except English, for an organizer without a verified contact address.

## [3.39.0] - 2026-12-30

### Added

- **Checkboxes on events and ticket tiers**, for example to accept house rules (#2071).
  - An organizer can add up to 3 to an event and up to 3 to each ticket tier, as markdown text.
  - Each checkbox is required or optional.
  - The buyer answers them at checkout or with a "yes" to the event, with an account or as a guest.
  - A series pass asks for all its events at once.
  - Revel stores each answer with the exact text and the time.
  - A later edit by the organizer does not change a stored answer.
  - A missing required checkbox gives `400` with the code `checkbox_required`.
  - A checkbox that changed in the meantime gives `409` with the code `checkbox_changed`.
  - Staff read the answers on the single ticket, RSVP and member register entry.
  - The ticket and RSVP lists say only if there are answers.
  - OAuth apps cannot read the answers.
  - A "yes" in the Telegram bot gets a link to the event page when the event has a required checkbox.
  - A ticket tier with a required checkbox is not listed on other platforms.
    - For a tier that is already listed there, this counts from the next push to the platform.
  - An event with a required checkbox cannot be on sale on other platforms, and a live sale there stops.
  - The buyer's data export has the answers.
- **Day memberships for other people**: one buyer can buy for up to 10 people (#2072).
  - The organizer sets a limit of 1 to 10 on a tier that grants a day membership.
  - A limit above 1 needs a confirmed organizer notice and a verified contact email.
  - A cart item takes `day_member: {full_name, email}`, with an account or as a guest.
  - Each person gets an email with their own QR code, PDF, wallet passes, the required checkbox texts and a delete link.
  - The email names the buyer, and a guest without a name is named by their email address (not in the subject).
  - The person gets an email when their ticket or the event is cancelled, and their data is then deleted.
  - The checkout refuses a person who could not buy their own ticket (`day_member_refused`).
  - A person becomes a day member only at the check-in.
  - The data of a person who does not check in is deleted within 48 hours after the event, or after check-in closes if that is later.
  - The buyer cannot change a person after the purchase.
  - New routes: `GET|DELETE /day-member-pass`, `GET /day-member-pass/pdf`, `GET /day-member-pass/wallet/apple`, `GET /event-admin/{event_id}/day-member-notice`.
  - New fields: `day_member` on buyer tickets, staff ticket lists and details, and check-in answers; `day_members_allowed` on the event tier list, `day_member_notice` on the staff tier, `acceptance_method` on register entries, `accepted_via` on their checkbox answers.
  - Tier create and update take `day_member_notice_version`, from `GET /event-admin/{event_id}/day-member-notice`.
  - The staff ticket search finds a person by name and by full email address, and the answer does not show the email.
  - The check-in takes `confirm_person` and `without_membership`, and accepts the code `guest:<uuid>`.
  - Error codes: `day_member_required`, `day_member_not_allowed`, `day_member_duplicate`, `day_member_is_buyer`, `day_member_declined`, `day_member_refused`, `day_member_limit` (429), `day_member_confirmed`, `day_member_notice_required`, `day_member_contact_required`.
  - Check-in codes (409): `day_member_confirm_person`, `day_member_missing`, `day_member_not_informed`.
  - OAuth apps see no person, and no MCP tool takes or returns one.
  - The data export has the notices that the user confirmed, and only the state of each ticket for another person.

### Changed

- A tier that grants a day membership accepts a limit of 1 to 10 tickets per person, not only 1 (#2072).
- A ticket for another person cannot be renamed, by its owner or by staff (`409`) (#2072).
- A ticket for another person never uses an invitation waiver, and a member card scan never checks it in (#2072).
- A notification digest delays only the email (#2077).
  - Telegram and in-app notifications go out at once.
  - Before, a person with a digest got no Telegram messages, except for the types that never wait for a digest.
- Event reminders, event cancellations, event changes and waitlist offers never wait for a digest, on any channel (#2077).
  - Each person can still turn these types off.
- A person who already has a place at an event cannot join its waitlist (#2078).
  - A place is a "yes", or a ticket that is not cancelled.
  - An unpaid ticket counts while it is held.
  - The access rules (`GET /events/access-rules`) say this too.
  - `POST /events/{event_id}/waitlist/join` answers `400` with a `detail`.
  - A person who is already on the waitlist still gets the `200` answer.

### Fixed

- A person with a digest and with email turned off gets the emails that a per-type setting asks for (#2077).
  - They go out at once, because this person gets no digest email.
- An email that was sent at once does not come again in the digest while its delivery is pending or failed (#2077).
- Telegram notifications show no waitlist or sign-up buttons to a person who already has a place (#2078).
  - A "yes" on an event without tickets gets the buttons "Not Going" and "Maybe".
- Two online payments for the same event that complete at the same moment no longer block each other (#2072).
  - Before, the tickets of one payment could stay pending until Stripe sent the event again.

### Deployment

- **Restore-only:** older code cannot read the new report codes of a platform listing, so its listing endpoints fail for an event with a required checkbox that is listed outside (#2071).
  - After an image-only rollback, older code also cannot delete an RSVP, an event or an account that has checkbox answers.
  - In that case, check for failed account deletions.
- Migration `events/0185_ticket_checkboxes` adds two tables and four columns, and needs no backfill (#2071).
  - It locks `events_event`, `events_tickettier`, `events_membershiprecord` and `events_ticket` in one transaction, and builds an index on `events_ticket`.
  - Deploy it at a quiet time, because checkouts wait for it.
  - A checkout at the same moment can make the migration fail.
  - A failed migration changes nothing and can run again.
- Migration `events/0186_ticket_day_members` adds two tables and the nullable column `membershiprecord.acceptance_method`, and needs no backfill (#2072).
  - The column locks `events_membershiprecord`.
  - The new foreign keys lock `events_ticket`, `events_tickettier`, `events_organization` and `accounts_reveluser` against writes until the transaction ends.
  - Deploy it at a quiet time.
- Migration `events/0187_erase_day_members_periodic_task` adds the hourly task `events.erase_unconfirmed_day_members` (#2072).
- New optional settings: `DAY_MEMBER_RETENTION_HOURS`, `DAY_MEMBER_RETENTION_MARGIN_HOURS`, `DAY_MEMBER_MAX_PERSONS_PER_TIER`, `DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY`, `DAY_MEMBER_MAX_EMAILS_PER_ADDRESS_DAILY`, `DAY_MEMBER_MAX_REFUSALS_DAILY` (#2072).
- Deploy together with the frontend that supports day memberships for other people: the emails link to its pages (#2072).
- After an image-only rollback, older code does not know the tickets for other people (#2072).
  - A ticket that becomes active under older code gives the buyer a membership.
  - A check-in shows the buyer, not the person.
  - The person's QR code and links do not work, and the clean-up does not run.
  - Older code can fail to delete a ticket, tier, event or account that has these rows.
  - Before a rollback, set the limit of these tiers back to 1, which stops new sales.
  - Then wait one hour, so that open guest links and unpaid online checkouts end: older code would give the buyer these tickets.
  - Then cancel the pending tickets that have a person, before the older code runs.

## [3.38.1] - 2026-12-29

### Fixed

- Event notifications and attendee lists of large events need much less database time (#2052, #2053).
  - The queries multiplied rows when an event had many tickets, RSVPs and invitations.
  - The people in the results do not change.
- The `migrate` command needs about 3 GB less memory (#2057).
  - On an empty database, the measured peak went down from 4.0 GB to 1.2 GB.

## [3.38.0] - 2026-12-28

### Added

- The answer for an ended invitation link (`410` of `GET /events/tokens/{token}`) has `event_id` (#2047).
  - A guest who said yes can use it to change the answer to no or maybe from the page of an ended link.

### Changed

- The public ticket tier list says `capacity_waived: true` to a person with a waitlist offer for a full event (#2047).
  - This applies to each sold-out tier on which the checkout still sells one ticket to this person.
  - `total_available` does not change.

## [3.37.0] - 2026-12-28

### Added

- A page with all access rules in plain words: who can see an event, RSVP or get a ticket (#2036).
  - The new public route `GET /events/access-rules` returns the same text by `topic`, and the list of topics without it.
  - The new read-only MCP tool `explain_access_rules` gives this text to an AI assistant.

### Changed

- Only an offer that the organizer revokes keeps a person out of later waitlist offers (#2039).
  - Before, a person also got no more offers when they had an offer and answered "no", or when the event was cancelled or the waitlist was closed.
  - These people can now get an offer again, after the people without an ended offer.
  - Such offers have the status `expired`, not `revoked`, and `expires_at` is the time at which they ended.
  - Offers that became `revoked` before this release stay as they are, whatever the reason, and still keep the person out.
  - The organizer can reactivate such an offer.
- While Revel makes waitlist offers, only the person with the offer gets a message about a free place (#2039).
  - Before, everybody on the waitlist also got the general notice.
  - The general notice still goes out without a time window and after the cutoff date.

### Fixed

- A waitlist offer that ends unused now goes to the next person (#2039).
  - People without an ended offer come first, by join date.
  - An offer counts as ended when the person did not use it: its time ran out, the person gave it up, or the event was cancelled or the waitlist closed.
  - The others follow, by the time their last offer ended, oldest first.
  - The lottery also draws the people without an ended offer first.
  - The last offer to everybody at the cutoff date does not change.
- Revel makes no automatic waitlist offers for a draft, closed or finished event (#2039).
  - Nobody could use such an offer.
  - The offers start again when the event opens.
- `waitlist_position` follows the order of the offers (#2039).
  - For a lottery it is still the place by join date.
  - It counts only the people who can get the next offer.
- The waitlist gets the notice about a free place also when the venue capacity made the event full (#2039).
- The owner and staff can no longer say a new "yes" for themselves on a cancelled or finished event (#2037).
  - They get the same answer as other people.
  - "No" and "maybe" are still possible, and so is a "yes" on a draft or closed event.

## [3.36.0] - 2026-12-28

### Added

- The public ticket tier list has `capacity_waived` on each tier (#2032).
  - It is true when the tier or the event is sold out and the viewer can still buy one ticket of this tier.
- The staff list of membership requests has `similar_blacklist_entries` (`id` and `name`) on each pending request, and approval stays possible (#2032).
  - The items of this list now use the schema `OrganizationMembershipRequestAdminSchema`.
- Member register entries have `name_check_pending`, which is true when the name in an unlinked entry is similar to a name on the blacklist (#2032).
- Platform listing reports have the new codes `event_hidden`, `event_closed`, `event_cancelled`, `event_questionnaire`, `sale_stopped` and `sale_stop_failed` (#2032).

### Changed

- A guest "no" or "maybe" for an event that the request cannot open now answers 200, not 404 or 410 (#2032).
  - This applies, for example, when the invitation link has ended.
  - The answer is the same for every such request.
  - A guest who said yes gets the confirmation email, so the guest can still change the yes.
- An invitation that may exceed capacity (`overrides_max_attendees`) now also works for tickets: its holder can buy one ticket over the event maximum and the tier quantity (#2032).
  - The person must hold no ticket for the event.
  - Seated and group tickets, box office sales and series passes are not covered.
  - The capacity of a standing area still counts.
  - The event status, the waitlist and the tier list give the same answer as the checkout.
  - Guests get the same rule.
  - A pending waitlist offer still lets its holder buy one ticket.
  - A tier sold over its quantity shows 0 tickets left.
- The remaining tickets in a person's event status no longer include places that waitlist offers keep for other people, as in the checkout (#2032).
- The automatic link of a member register entry waits while the account's name is similar to a blacklist entry and is not verified (#2032).
  - The owner, staff and active members do not wait.
  - The link starts again when staff approve the verification, when the person becomes staff or the owner, when the blacklist entry is removed, renamed or linked to an account, or when the name of the account changes.
  - A personal invitation links without this check.
- A ban now ends the "yes" of the person on RSVP events that have not started, and the place goes to the waitlist (#2032).
  - This applies to a blacklist entry and to the "banned" status on the member page.
  - Tickets stay, and the person gets no message.
  - People who are banned already keep their "yes".
  - Staff can still record a "yes" for a banned person.
- An event that is imported from an outside platform gets its visibility from there: public when it is listed, unlisted when it is not (#2032).
  - It was private before.
  - It is still a draft, so nobody outside the staff sees it before it is published.
  - The followers of the organization get the notice of a new event when a public one is published.
- An import from an outside platform no longer stops a sale there (#2032).
  - Without Stripe, or below the online minimum, an imported paid tier is still paused in Revel, but its ticket class stays on sale on the platform.
  - When the organizer resumes the tier and pauses it again, the class is hidden there.
  - The pause of the listing also hides it.
- An import from an outside platform skips a ticket class that is not free and has no price (#2032).
  - Before, it became an online tier with the price 0.
  - The import report names the class, and the class does not change on the platform.
  - It stays on sale there when Revel stops the sale of the listing, like every class that Revel does not manage.
- The update of a platform listing sends no currency when no ticket tier of the event can be listed (#2032).
  - A tier without a known quantity that already has a ticket class on the platform still gives its currency.
- A push keeps the ticket class of a tier that has no quantity on an event without a maximum (#2032).
  - Before, the push deleted the class on the platform, or hid it when tickets were sold.
  - The report still asks for a quantity.
- Only an event that is open to everybody can be on sale on an outside platform (#2032).
  - It must be a public event with public or unlisted visibility, not closed or cancelled, and without an admission questionnaire.
  - Revel stops the sale of a live listing that no longer fits, with auto-sync on or off, and tries again every 15 minutes if the platform refuses.
  - Publish and resume answer 400 for such an event.
  - Push also answers 400, except for a cancelled event that can be pushed: the push cancels its listing.
  - When the platform refuses to cancel a listing, Revel stops its sale.
  - A draft does not stop the sale, and publish and resume accept it.
  - The push of a draft does not start a stopped sale again: the organizer resumes the listing or opens the event.
  - When the organizer sets an imported event to private and publishes it, its outside sale stops.
  - After the deploy, Revel also stops the live listings of events that have not ended and do not fit now.
  - Tickets that are sold outside stay.

### Fixed

- When a ticket tier moves to a full standing area while a person checks out, the checkout says that the area is full and no longer sells a ticket over its capacity (#2032).

### Deployment

- **Restore-only:** older code cannot read the new report codes of a platform listing, so its listing endpoints fail for an event whose outside sale was stopped (#2032).
  - The 15-minute job can write these codes soon after the deploy.
  - After a restore, the older release can put a stopped listing on sale again at its next push.
  - So check the live listings before you start the older release.

## [3.35.0] - 2026-12-27

### Added

- `GET /events/calendar` and the MCP tool `list_public_calendar` accept `search`, the same text search as in the event list (#1614).

### Changed

- More failure logs hold the type and the codes of an error, and the log processor masks more forms of email addresses (#1632, #1650).

### Fixed

- A new event and tier pair that is twice in one series pass request creates one link and no longer answers 400 (#1660).
- A verified account that changes its email gets the referral code of an approved invite for the new address, if the invite is still open (#1468).
  - A person who already has a referral code, active or disabled, keeps it as it is.
- The check that refuses the platform's own hosts as custom domains also works for internationalized domain names (#1944).
- `bootstrap_events`, `bootstrap_demo_video`, `bootstrap_test_events` and `bootstrap_perf_tests` send no operator webhook events (#1985, #2018).
- The demo seeds clear `paused_by_tier_delete` when they resume the sales of a ticket tier (#1974).
- Update of the billing profile, and set and removal of its VAT ID: when the profile is deleted at the same moment, the answer is 404, not 500 (#1868).
- Series pass extension: an event or a held pass that is deleted during the run is skipped, and the other pass holders still get their tickets (#1869).
- Event copy and new series occurrences: when a linked membership tier, questionnaire or resource is deleted at the same moment, the answer is 409 and nothing is written (#1867).
  - The daily generation of series occurrences tries again after such a conflict, also for a deleted venue or sector.
  - The API delete of a questionnaire or a resource answers 409 when a copy links it at the same moment.
- Discount codes (#1830):
  - Two scope edits of the same code at the same moment no longer merge, and the later edit replaces the lists that it sends.
  - An edit of a code that is deleted at the same moment answers 404.
  - A create or an edit answers 409 when an event, series or ticket tier of the scope is deleted at the same moment.
- Polls: a poll that is moved away from its event while the event is deleted no longer leaves its questionnaire and votes behind (#1830).
- Replacing the events of a questionnaire no longer restores a link to a recurring-series template that another editor removes at the same moment (#1421).

## [3.34.0] - 2026-12-26

### Added

- `holder_banned` tells staff whether the person is banned from the organization.
  - It is in the response of a box-office sale, a staff RSVP (create and update) and a check-in.
  - The sale, the RSVP and the check-in go through as usual, and staff decide.
  - For a person the organization does not know, `holder_banned` uses only a blacklist entry with their email.
  - The rule for unknown persons also applies to offline payment confirmations.

### Changed

- The organization token list filters on `grants_membership` and `grants_staff_status` (#1999).
  - These filters replace `membership_pass`.
- The MCP tool `update_series_template` asks for confirmation when a propagated change sets `waitlist_open` or `max_attendees` (#1803).
- The MCP tool `update_event` asks for confirmation when it links series passes.
  - Pass holders get tickets and notifications.
- For each message they send, the Telegram send tasks and the broadcast confirmation log ids and flags, not the text.
- The dietary summary of an event shows the entries marked as public to the people who attend the event and to its staff.
  - To attend means an active or checked-in ticket, or a "yes" RSVP. Other signed-in people get empty lists.
  - The view of the staff does not change.
- Poll results that are not anonymous show voters by name to people who are not staff. The email address is for staff only.
  - `user_email` is null for these viewers. `user_display_name` is null when the voter has no name or the name holds an email address.
- Staff views show phone numbers to the owner and to staff with the organization-level `manage_members` permission.
  - A per-event override does not count.
  - For other staff `phone_number` is null.
  - This applies to the members list and the single member, the ticket list and the single ticket, the box office (sell and reseat) and the series pass holders.
  - A connected app also needs the `org:members` scope.
- Box-office sales and new staff RSVPs (`POST`) answer 400 for a cancelled or finished event.
  - `POST` answers 400 also when the person already has an RSVP.
  - `PUT` on an existing RSVP still saves corrections, and answers 400 only for a change to "yes".
  - Draft and closed events are still allowed.
- A box-office sale that is refused creates no guest account.
- Cancelling one occurrence of a recurring series also ends its pending waitlist offers, as cancelling an event does.
- The waitlist of a cancelled event makes no automatic offers and sends no automatic "spot available" notifications.
  - A notification that is already in progress at the cancel can still go out.
- Guest checkout for free, offline and at-the-door tickets checks the cart before it sends the confirmation email.
  - `POST /events/{event_id}/checkout/public` answers 429 when the tier is sold out, and still 400 with the eligibility details when the event is full.
  - It answers 400 when the cart is over a per-person limit or a seat is sold, and 409 when another buyer holds the seat.
  - The confirmation link checks everything again, and also counts the tickets that the guest already holds and the earlier uses of a discount code.
- A guest checkout or a guest RSVP that is refused saves nothing: no guest account, no invitation and no use of the invitation link.
- A guest RSVP to an event that needs a ticket answers 400 with `requires_ticket`, and no email goes out.
- An admission questionnaire that several events share has one set of attempts and one waiting period per person.
  - A questionnaire with `per_event` keeps separate attempts for each event.
- A decision on an invitation request is final for the person who asked.
  - `DELETE /events/invitation-requests/{request_id}` answers 400 for a decided request.
  - A pending request can still be withdrawn, and so can an approved one whose invitation was removed.
  - A new request after a rejection answers 400 with "Your invitation request was rejected."
- The attendee list shows "Attendee" as the `display_name` of a person who has no name.

### Fixed

- A guest who said yes to an event can change to no or maybe at any time, also when the event is full or the RSVP deadline is over.
- `GET /organization-admin/{slug}/tokens?membership_pass=…` no longer answers 500 (#1999).
- A `can_retake_after` that is too large to store answers 422 (#1999).
- `POST /telegram/connect` accepts only digits and spaces in `otp`, and answers 422 otherwise (#1999).
- Closing the waitlist through series template propagation revokes the pending offers of those occurrences (#1803).
- A membership card scan returns the profile picture URLs of the member.
- The submissions list and the email verification and email change answers return the profile picture URLs of the user.
- The ticket checkout, guest confirmation and event status answers return the event thumbnail URLs.
- The event series follow answers return the series thumbnail URLs.

## [3.33.0] - 2026-12-25

### Added

- Staff get a new alert, `staff_banned_buyer_paid`, when a payment for a ticket or a series pass arrives from a person who is banned from the organization.
  - The ticket or pass is valid, and staff decide whether to keep it or to cancel and refund it.
  - The alert needs the `manage_tickets` permission.
- Confirming an offline payment for a ticket or a series pass returns `holder_banned`, so staff see whether the holder is banned from the organization.
  - The confirmation itself does not change.

### Changed

- The personal data export holds your own details in these places:
  - A whitelist request shows its message, status and dates, without the matched entries.
  - A potluck item you claimed shows its note only when you created the item.
  - A ticket shows the guest name only when it is your own name.
  - A membership register entry made from a ticket shows the name only when it is your own name.
  - An invoice that was not issued shows no line descriptions and no PDF link.
  - A skipped invoice or credit note shows its lines without the descriptions.
  - An ownership transfer you gave does not show the recipient address.
- Account deletion: a contact message that the person sent to an organization keeps its text, and shows no sender address.
  - This also applies to messages of accounts that were deleted earlier.
- Files: the daily sweep of unreferenced files also counts uploaded questionnaire files.
  - It deletes them only when the kwarg `questionnaire_dry_run` of its beat row is `false`.
- Platform fee invoices: the monthly invoice counts the fee of a payment that was refunded before the invoice run, because the platform fee is not refunded.
  - The ticket and membership counts include the payment, and the revenue lines show the amounts before refunds.
- Referral payouts: the monthly share is calculated from the same fees as the platform fee invoice.
  - The fees of refunded payments, and of payments that an account deletion removes from this release on, count.
  - A payout that exists does not change.
- Admin: the platform fee totals on the dashboard and in the operator summary count the same fees as the platform fee invoice.
- Events: a member with the status "banned" now gets the same answer as a blacklisted person for tickets, RSVPs, waitlists, series passes and invitation links.
  - They can still open an event they hold a ticket for.
- Organizations: only the owner can ban a staff member on the member page, as for the blacklist (403 for anybody else).
  - The ban removes the staff role, and lifting it does not give the role back.
  - A banned person cannot be made staff (400), and the owner cannot be banned (403).
- Organizations: an open membership link now has the same name verification step as a membership application.
  - The claim answers 400 with the eligibility body and its `next_step`.
  - Personal invitations and staff links do not change.
- Waitlist: a ban takes the person off all the waitlists of the organization and ends their open offers.
- Waitlist: offers and "spot available" notices go only to people who can still attend.
  - A person who is banned, whose membership ended (members-only event) or who has no invitation (private event) is skipped, and the place goes to the next person.
- Waitlist: creating or reactivating an offer for a person who cannot attend (banned, no active membership for a members-only event, no invitation for a private event) now answers 400.
- Series passes: on a members-only pass, a holder who bought it as a member and is not an active member now gets no tickets for events added later.
  - The tickets they have stay valid.
  - When they are an active member again, they get the missing tickets for events that have not started and have room.
- Cancelling an event without refunds also cancels its unpaid reservations, online and offline.
  - Their places and discount uses go back.
  - Paid tickets do not change.
  - There is no new payment link, and an online payment that still arrives is refunded in full.
  - An offline payment that still arrives is for the organizer to return.
  - The reservations do not come back when the event is opened again.
  - This also applies when one event of a recurring series is cancelled.
  - The cancelled reservations stay on record, so the event cannot be deleted afterwards (409), as after a cancellation with refunds.
- Cancelling an event, with or without refunds, ends the open Stripe payment page of a reservation when nothing in it is left to pay.
- A person who is banned from the organization after they reserve gets no payment link, and an open Stripe payment page is ended when possible.
  - This applies to accounts, guests and series passes.
- A ticket checkout for a cancelled event is refused, also when it started before the cancellation finished.
- Series passes: when a covered event is cancelled before the buyer pays, the price of the unpaid pass goes down by the share of that event, online and offline.
  - A new payment page charges only for the other events.
  - A payment page that was already open charges the old total, and the share of the cancelled event is refunded.
  - When a buyer already sent the old amount of an offline pass, the organizer returns the difference.
  - When all covered events are cancelled, the unpaid pass is cancelled too.
- Webhooks: `ticket_count` in `series_pass.sold` counts only the tickets that are not cancelled.

### Fixed

- Account deletion: uploaded questionnaire files, requested exports, logos of OAuth apps, and the PDF and wallet files of tickets and passes that go with the account are deleted from storage.
  - Valid tickets and passes keep their files, and a logo that another app uses stays.
- Account deletion: when the person had an RSVP or a membership, the attendee count, the waitlist and the notice to the organizer are all updated.
- Refunds: the organizer is told when a refund made in Revel fails after its ticket was removed with the buyer's account.
- Refunds: a refund made in Revel for a ticket that was removed with the buyer's account is not recorded on another ticket of the same purchase.
  - Neither covers a refund made in the Stripe Dashboard.
- Platform fee invoices: the monthly invoice counts the fees of payments that an account deletion removes from this release on.
  - For each of them, Revel keeps a record of the amounts, dates and Stripe ids, without a name or an email address.
- Account deletion: a run that a temporary database error (for example, a deadlock) stops is tried again, up to 4 times with a growing wait.
  - The account stays inactive between the tries.
  - A deletion that an admin or a ban started is not tried again when the account is active again.
- Waitlist: a person whose offer for an event expired was skipped in later batches while they had an open or revoked offer for another event.
  - They are now selected again.

### Deployment

- Migration `events/0183_contact_messages_without_account_lose_the_address` changes data only, prints counts, and can run again safely.
- Migration `events/0184_platform_fee_record` adds a table only.
- Do not deploy while the monthly platform fee invoice run (day 1 of the month, 02:00 UTC) or the referral payout calculation (day 1 of the month, 06:00 UTC) is running.
  - After a rollback, deploy this release again before the next of the two runs.
- Migration `notifications/0046_staff_banned_buyer_paid` changes only the list of notification types.
  - It needs no backfill.

## [3.32.1] - 2026-12-24

### Fixed

- Demo mode: the nightly demo data reset now has its own time limits (25 minutes soft, 30 minutes hard), so it can seed every demo persona. (#2001)

## [3.32.0] - 2026-12-24

### Added

- Events: `check_in_lead_minutes` sets how long before the event start check-in opens, from 0 to 1440 minutes (24 hours), with 60 as the default. (#1996)
  - A ticket tier's own opening time wins, then the event's `check_in_starts_at`, then the lead time.
  - The opening follows the event when its start moves.
  - Duplicated events and the events of a recurring series copy the value.
  - A series template edit can apply it to future events.

### Changed

- Events: check-in now opens 1 hour before the start, instead of at the start, for every event without an opening time, existing events included. (#1996)
- Events: a create or edit that makes check-in end at or before the opening that comes from the lead time is now refused (400). (#1996)
  - This includes a start that moves so late that check-in would open at or after the check-in end time.
  - It also includes an edit of the event or a ticket tier that leaves the tier without any time to check in.
  - An event with its own opening time does not check its tiers when it is edited.
  - An older event whose check-in time was already empty can still be edited, published, cancelled and duplicated.

### Deployment

- Migration `events/0182_event_check_in_lead_minutes` adds one column with a database default and a CHECK constraint on `events_event`. It needs no backfill (#1996).
- After a rollback to 3.31.0, a recurring series whose template has a ticket tier that closes check-in before the event start cannot generate new events (#1996).
  - No data is lost: the generation continues on the next run of a version with this change.

## [3.31.0] - 2026-12-22

### Changed

- Demo: visitors can pay by card (Stripe test mode) for tickets of the event hall persona, because `reset_events --venue-card-payments`, which the scheduled demo reset uses, moves the connected test account there from Revel Events Collective (#1989).

## [3.30.0] - 2026-12-22

### Added

- Demo: the persona organizations show more features (#1984).
  - Event hall: a membership with a member price, a club night series with a series pass and a discount code, a sold-out night with a waitlist, accessible seats and a staff account.
  - Queer collective and cultural association: a poll with votes, a sent announcement and pending membership requests.
  - Sex-positive community: an invitation link, a blacklist entry and a file-upload question in the application form.

## [3.29.0] - 2026-12-22

### Added

- Demo: one realistic organization for each of nine kinds of organizer (LARP, tantra studio, sex-positive community, queer collective, cultural association, theatre, conference, comedy club, event hall) (#1980).
  - The new command `bootstrap_demo_personas` creates them, only with `DEMO_MODE` on.
  - `bootstrap` and `reset_events` run it too.

## [3.28.1] - 2026-12-21

### Fixed

- MCP: `/mcp` supports protocol revision `2025-11-25`, and `initialize` no longer answers 400 when the `MCP-Protocol-Version` header names a revision the server lacks: it negotiates the version in the request body instead. Other requests with an unsupported header still get 400, and the refused value is now logged. Revision `2026-07-28` (no `initialize`) is not supported. (#1893)

## [3.28.0] - 2026-12-21

### Added

- The 403 for a register transition that needs the manage-subscriptions right carries `code: "subscription_authority_required"` next to `detail` (#1970).
- OAuth scope `me:potluck`: an app or MCP assistant can add a potluck item and claim it, claim an item, or release an item it holds, for its own user at events the user attends or organizes (#1911).
  - New routes `GET|POST /api/events/{event_id}/potluck/attendee-items` and `POST .../{item_id}/attendee-claim|attendee-unclaim`. They apply the attendee rules with no organizer shortcut.
  - New MCP tools `list_attendee_potluck_items`, `add_and_claim_potluck_item`, `claim_potluck_item` and `unclaim_potluck_item`. The writes ask for confirmation first.
  - A dynamically registered connector whose scope list was never changed gains the scope; its user approves it on the next connect. Manual apps and narrowed connectors keep their list.

### Changed

- A potluck item created while the potluck is closed no longer sends a notification. The item is still created (#1908).

### Fixed

- A body datetime with a UTC offset of 16 hours or more (for example `+23:00`) answers 422 instead of 500 on every write route (#1940).
- A refund bracket more than ten years before the event answers 422 on write. A stored bracket that large no longer breaks the cancellation preview (#1949).
- A stored bracket that large pays out as the ten-year bracket, the same as the preview shows (#1949).
- An event or organization token `duration` over ten years answers 422 instead of 500 (#1949).
- A ticket tier that a membership tier delete paused now stays paused on event copies and new series occurrences. An organizer's own pause still resets on a copy, unless the organizer paused the tier before the delete: the delete marks that tier too (#1837). Tiers paused by such a delete before this release cannot be told apart: check copies of them by hand.
- Deleting a membership tier no longer opens a poll that only that tier limited. That side of the poll (voting or results) becomes staff-only, and the Django admin names the affected polls (#1838).
- The Django admin lists a membership tier with applications or subscriptions as protected before the delete runs. The bulk delete and the delete view log and count only the tiers they really deleted (#1840).
- A membership tier delete leaves no open member register record at the deleted tier, also when a member joins that tier during the delete. A conflicting change at that moment gives a 409 that the client can retry (#1841).
- Two people who claim the same potluck item at the same time can no longer both get it: one claim wins, the other gets "already claimed" (#1829).
  - Claiming an item someone else holds now answers 400, not 500.
  - A claim re-checks the claimer's ticket or RSVP under a lock. A claim at the same moment as an RSVP change to no is refused with 403, or released right after it with the usual notice.
- A database lock timeout answers a retryable 409 with `code: "concurrent_change"`, like a deadlock, instead of 500 (#1911).
- An automatic release of potluck claims (RSVP changed to no, ticket cancelled) now notifies like a manual release. A cancelled or deleted event sends no release notices (#1828).

### Deployment

- After the rollout, when no old container serves requests, run `python manage.py backfill_dcr_me_potluck` once. It gives `me:potluck` to connectors that old containers registered during the deploy. It is safe to run again (#1911).

## [3.27.0] - 2026-12-20

### Fixed

- A ticket's tier must belong to the ticket's event, enforced by a database constraint (#1967).

### Deployment

- Before `migrate`, this must print 0: `Ticket.objects.exclude(tier__event_id=F("event_id")).count()`. The migration is safe to re-run if it stops.
- If the index build was interrupted, `DROP INDEX CONCURRENTLY IF EXISTS unique_tickettier_id_event;` then re-run `migrate`.

## [3.26.0] - 2026-12-20

### Added

- Check-in: a scan outside the check-in window now answers 400 with a `code` of `check_in_not_open` or `check_in_closed` (#1959).
  - The 400 body also has the window times `opens_at` and `closes_at`, and `tier_name` when the tier has its own window.
  - Send `force=true` in the request body to check in anyway.
  - `force` covers the window only: event status, ticket status and price rules still apply.
  - It needs the same permission as a normal check-in (`check_in_attendees`).
  - Each forced check-in is logged as `check_in_window_overridden`.
  - The `detail` text is unchanged.
  - The FE must run `pnpm generate:api`.

### Fixed

- Invitations: "waives purchase" gives the invitee one complimentary ticket through the normal checkout again (#1961).
  - It works on every paid tier the invitee may buy from: online, offline and at the door, seated or not.
  - A free tier stays a normal free checkout.
  - The ticket is active at once, with a price of 0.00.
  - There is no payment, no Stripe checkout and no invoice.
  - The invitee gets the free-ticket email, and staff get the new-ticket alert.
  - The waiver wins over pay-what-you-can, discount codes and seat prices, and a discount code in the same checkout is not used up.
  - An invalid discount code still gets its normal 400; check out again without it.
  - The waiver covers one ticket, and a first checkout with more than one ticket gets a 400.
  - The waiver is used while the invitee holds a ticket for the event, and works again when that ticket is cancelled.
  - Guest checkout never gets a complimentary ticket.
  - An invitation link with "waives purchase" gives a complimentary ticket to each registered user who claims it; use the link's maximum uses to limit it.
  - Capacity, per-user limits, eligibility and the questionnaire rules stay the same as for a free ticket.
  - The ticket's `sale_source` is the new value `invitation_comp`. The FE must run `pnpm generate:api`.
  - Check-in ignores a price typed for a complimentary ticket: its 0.00 stays.
- Tickets: an online-tier checkout that a discount code or a pay-what-you-can amount makes free now sends the free-ticket email and the staff new-ticket alert (#1961).
  - Before, it sent neither.

### Changed

- Offline payments: "unconfirm payment" refuses a complimentary ticket with a 409, for invitation comps and for box-office comps (#1961).
  - A comp took no payment, so there is no payment to undo. Before, a box-office comp on an offline tier could be moved back to pending.
  - "Confirm payment" on a comp that an older release moved back to pending restores the comp's 0.00 and ignores a typed price.

### Deployment

- **Restore-only:** older code cannot read `sale_source` = `invitation_comp`, so its staff ticket list, ticket detail and seating ticket responses fail once a complimentary invitation ticket exists (#1961).
  - An operator who must roll back by image can first run `UPDATE events_ticket SET sale_source = 'checkout' WHERE sale_source = 'invitation_comp';`. It maps the value to one the older code knows.
- Migration `events/0179_ticket_sale_source_invitation_comp` changes only the field's choices: no SQL change (#1961).

## [3.25.0] - 2026-12-19

### Added

- Member register: the subscription summary on a register entry now has the subscription `id`, so staff can open the subscription of an entry without an account (#1956).

### Fixed

- A user whose invitation waives the application deadline can now submit the admission questionnaire after the deadline (#1958).

## [3.24.0] - 2026-12-19

### Added

- Member register: staff can open an offline-plan subscription on a register entry without an account and record its payments (#1874).
  - Such a subscription gives no access and sends no notices.
  - When the entry is linked to an account, the subscription and its payments move to that account.
  - The create route is off until `FEATURE_ACCOUNTLESS_SUBSCRIPTIONS` is set.
  - API: subscription and payment responses now have a nullable `user_id` and a new `record_id`.

### Fixed

- Member register: ending or unlinking a linked entry needs only `manage_members`, unless the unlink hands a live subscription back to the entry, which also needs `manage_subscriptions` (#1950).
- Member register: the staff permission for register subscriptions is checked on the current state, inside the locked change (#1950).
- Member register: concurrent links, subscribes and checkouts for one account now answer a retryable 409 instead of an error (#1950).
- Subscriptions: a lost renewal reminder is queued again by the next daily run (#1950).
- Member register: a scheduled cancellation stays when a subscription changes owner (#1950).

### Deployment

- Leave `FEATURE_ACCOUNTLESS_SUBSCRIPTIONS` off for this release (#1874).
  - An image rollback to a release before this one is unsafe once a subscription without an account exists.
  - Older code fails on such rows in staff lists, the revenue report and a beat task.
- Migration `events/0178_subscription_accountless_record` makes `user_id` nullable, adds the `record` foreign key and a CHECK constraint, and validates the `user_id` foreign key and the CHECK again under a lock on `events_membershipsubscription`. It is quick at the current table size; deploy outside peak hours (#1874).
- Frontend: run `pnpm generate:api`. Subscription and payment responses now have a nullable `user_id` and a new `record_id`; `GET /api/version` shows the flag as `features.accountless_subscriptions` (#1874).
- Turn `FEATURE_ACCOUNTLESS_SUBSCRIPTIONS` on only with this release deployed (it includes the #1950 hardening) (#1950).

## [3.23.0] - 2026-12-18

### Added

- Ticket tiers: refund brackets and the self-cancellation deadline can be set to the minute, still relative to the event start (#1768).
  - Use `minutes_before_event` in each `refund_policy` bracket and `cancellation_deadline_minutes` on the tier; the MCP ticket-tier tools accept them too.
  - The hour fields still work, are kept in sync (rounded down) and are deprecated; if both are sent, minutes win.
  - Tickets bought earlier keep their refund policy, and their refunds do not change.

### Deployment

- Until the frontend tier form sends minutes, the web form has limits (#1768).
  - A save keeps a minute-precision deadline only while its hours are unchanged.
  - An edit of the refund brackets rounds them down to whole hours; set minute values through the API or the MCP tools.
- Rollback safety: two refund brackets cannot fall in the same hour before the event yet (for example 100 and 90 minutes), so the previous release can still read every stored policy after an image-only rollback; the release that drops the hours mirror lifts this (#1948).

## [3.22.0] - 2026-12-18

### Added

- OIDC sign-in: the one-time sign-in token from the provider callback can now be bound to the browser that started the sign-in, on the main site and on custom domains. The frontend sends the SHA-256 of a per-sign-in secret as `binding_hash` to `/api/auth/oidc/{provider}/start` and the secret as `binding` to `POST /api/auth/oidc/exchange`. A token bound to a secret is refused (`401`) without the same secret, and the refusal consumes it. `OIDC_EXCHANGE_REQUIRE_BINDING` (default `False`) also refuses tokens that carry no binding. (#1897)
- System check `common.W008`: a warning when OIDC providers and custom domains (`CUSTOM_DOMAIN_CNAME_TARGET`) are configured but `FRONTEND_BASE_URL` and `BASE_URL` are not on the same site. Sign-in on custom domains does not work on such a deployment. (#1896)

### Changed

- System check `common.E002` now also fails when `CUSTOM_DOMAIN_URL_TEMPLATE` does not put `{hostname}` in the host part of the origin. (#1896)
- When an OIDC sign-in that started on an active custom domain fails because it was cancelled, the provider failed or the sign-in expired (`oidc_denied`, `oidc_provider`, `oidc_state`), the browser now goes to the login page of that custom domain. Other failures, and sign-ins that started on an unknown or inactive host, still go to the main-site login page.

### Fixed

- API: bad input now answers 4xx instead of 500. This covers a `null` in the dietary-preference and notification-preference PATCH bodies, a time zone on `digest_send_time`, a UTC offset the database cannot store in a date query parameter, a malformed multipart body, and a `can_retake_after` of a type that is neither a number nor an ISO 8601 duration. Those preference fields are no longer nullable in the OpenAPI schema.
- Staff permissions: a per-event permission override now applies on every path that acts on one event. This covers the event-admin routes, potluck management, polls of an event (also when a poll is created on an event or moved to another one), announcements to one event's attendees, and the Telegram Accept and Reject buttons of an invitation request. Actions on the organization or a series still use the default permissions (#1917).
- Staff notices: the series pass purchase and cancellation notices go to staff who have `manage_tickets` on every event the pass covers (#1918).

### Deployment

- This release adds no migration. Deploy order is free.
- Frontend: run `pnpm generate:api` (new optional `binding` field on `POST /api/auth/oidc/exchange`). Turn on `OIDC_EXCHANGE_REQUIRE_BINDING` only after a frontend release that sends the binding is deployed, and at least 20 minutes later (sign-ins already started can still produce unbound tokens until then; longer if `OIDC_LOGIN_TOKEN_LIFETIME_SECONDS` was raised).
- Rollback: once the frontend sends the binding, roll the API back only together with the frontend, or keep `OIDC_EXCHANGE_REQUIRE_BINDING` off. An API from before this release ignores the binding, so sign-in still works, unbound.

## [3.21.0] - 2026-12-17

### Changed

- OAuth: a dynamically registered client is now verified automatically, and shown under the vendor's name, when all its redirect URIs are the exact callbacks of Claude or ChatGPT. Self-hosters can change the list with `OAUTH_DCR_TRUSTED_CLIENTS_JSON`.

### Deployment

- This release adds no migration. Deploy order is free.

## [3.20.4] - 2026-12-17

### Changed

- Public API: the public previews of organization tokens (`GET /api/organizations/tokens/{token_id}`) and event tokens no longer include the `issuer` field. The organization-admin and event-admin token lists still include it. Clients that read `issuer` from a preview must stop doing so.
- Blacklisting by account (quick mode, `user_id`) now works only for accounts known to the organization: members, staff, people who bought tickets, RSVPed, applied, or took another action toward the organization themselves. For any other account the request returns 404 "User not found.". Use the manual mode with an email address for other people. (#1453)
- The staff permission "view organization details" now controls the organization's billing identity in the organization admin. Staff without it see the VAT id, tax number, billing name, address and email, and the Stripe account id and email as empty values, and they cannot change them.

### Fixed

- A global email ban deactivates every non-staff account whose address matches the banned one after normalization (letter case, `+tag` suffix, dots in Gmail addresses). The admin action "Ban selected users" does the same when a matching ban already exists.
- After the deploy, run `python manage.py sweep_email_bans` (a dry run that prints counts), then `python manage.py sweep_email_bans --apply`. It deactivates active accounts that an existing email ban covers, at the banned spelling or at another spelling of the address. Each OAuth app that such an account owns is switched off, and that app's tokens are revoked for every user of the app. The dry run lists each affected account by id, with its verified flag and the action (`--show-emails` adds the address, for the operator only). Deactivated accounts get the ban notification. Inactive accounts lose only their sessions, OAuth credentials and OAuth apps; their deletion requests are kept.
- People banned from an organization cannot see its polls or their results, vote, or withdraw a vote.
- Questionnaire submissions of one person for one questionnaire are handled one at a time, so the attempt limit always holds.

### Deployment

- This release adds no migration. Deploy order is free.
- **After the deploy, an operator runs `python manage.py sweep_email_bans` once.** First as a dry run (the default), which lists the affected accounts by id and flags. Then with `--apply`. `--show-emails` adds the addresses to the listing and is for the operator only.

## [3.20.3] - 2026-12-17

### Changed

- OAuth: a `prompt=none` request with no prior grant now gets the error redirect only for reviewed apps and for apps an operator marked to skip the consent screen. Other apps get a 400 on the Revel page, with no redirect. An app that has a prior grant still gets the silent code redirect. (#1932)
- Editing an OAuth app's name, description, redirect URIs, scopes, homepage or privacy-policy link, or uploading its logo, clears its reviewed badge. This includes a client update through the dynamic registration endpoint. (#1932)
- MCP: the venue seat tools (`create_venue_seats`, `update_venue_seats`, `update_venue_seat`) now show a preview before they put seats on sale or add them. Taking seats off sale (`is_active=false`) needs no preview. (#1932)
- Markdown: a `class` on a code block is kept only when it has the form `language-<name>`. (#1932)
- A password reset and an admin password change now also disconnect linked Telegram accounts, like the other account-recovery paths. (#1934)
- Rate limits on sign-in, registration, password reset, verification resend, referral applications, city lookup, register invitation links and media validation now apply per client IP for all clients, also for requests that carry a signed-in browser session. (#1934)
- Member-register invitations now share the organization's daily limit of invitation emails to people without a Revel account with event invitations. "Invite all" sends up to the daily invitation limit; the rest are sent on later runs. (#1934)
- Admin Google sign-in is limited to staff accounts. Only an existing, active staff or superuser account whose Google email is verified can sign in. Google sign-in no longer creates accounts. `GOOGLE_SSO_STAFF_LIST` and `GOOGLE_SSO_SUPERUSER_LIST` no longer create or promote accounts on their own. (#1934)
  **Operators, before you upgrade:** make sure that every admin who signs in with Google already has an active staff or superuser account with the same email. Create a missing one with `python manage.py bootstrap_admin` (or `createsuperuser`), then sign in with Google. See [Admin Google sign-in](docs/self-hosting/tiers.md#admin-google-sign-in).

### Deployment

- This release adds no migration. Deploy order is free.
- **Operators, before you upgrade:** every admin who signs in with Google needs an existing, active staff or superuser account with the same email (see the admin Google sign-in entry above).

## [3.20.2] - 2026-12-17

### Changed

- Staff notifications about one event now go only to staff who hold the required permission for that event. An event-level permission override now decides, in both directions; before, only the default permissions counted (#1913).
- A notice about a payment that covers several events (refund that could not be matched, failed refund, payment dispute) now goes only to staff who hold the permission on every one of those events (#1913).
- The daily digest of skipped invoices and credit notes now shows each staff member only the documents of events where they hold the "manage tickets" permission. A document that covers several events needs the permission on all of them. The owner still gets every document (#1913).
- RSVP notifications (new, changed, cancelled) now go only to the owner and to staff with the "invite to event" permission. Before, every staff member received them (#1913).
- Notifications about new followers of an organization or an event series now go only to the owner and to staff with the "manage members" permission. Before, every staff member received them (#1913).

## [3.20.1] - 2026-12-16

### Fixed

- Saving an event in the editor no longer fails with "changed elsewhere" (412). The proxy adds a `-gzip` suffix to the ETag of compressed responses, and `If-Match` now ignores it (#1921).

## [3.20.0] - 2026-12-16

### Added

- **Group tickets**: a ticket tier can set "people per ticket" (1 to 20), so one ticket admits a group with one price and N places, and the whole group is checked in with one scan (#1770).
  - Tier capacity and the event's per-user limit count places, the tier's per-user limit counts groups, and the event's limit must be at least the group size (#1770).
  - A group is bought, cancelled, refunded and checked in as one ticket. It is one ticket in My tickets, the event status, the checkout responses, the admin ticket list, the wallet pass and the PDF (#1770).
  - The ticket responses carry `group_size` (the people admitted) and `group_members` (the other people, with their names) (#1770).
  - A scan of the group ticket checks in the whole group, and a second scan says when the group came in. A price typed at the door is the group total (#1770).
  - A tier can set "require guest names", so every companion needs a name at checkout (#1770).
  - A group gets one invoice line and one purchase email (#1770).
  - The purchase emails, the payment confirmation and the "ticket confirmed" email say it is a group ticket for N people. They name the other people when names were given (#1770).
  - The `ticket.sold` webhook counts a group as one ticket and has a new `places` field with the people admitted. The `ticket.cancelled` webhook is sent once per group and carries `group_size` (#1770).
  - The attendee export has a Group column, with one row for each person (#1770).
  - Group tiers do not work with assigned seating, category prices, series pass links, day memberships or the box office, and the group size changes only before the first sale (#1770).
  - Waitlists are not supported yet for group tickets: an event cannot have a group tier and an open waitlist at once (#1770).
- Deploy note: the migration only adds columns, and after an image rollback to the previous release the old code can cancel one ticket of a group on its own, which is accepted (#1770).
- API note: the frontend must run `pnpm generate:api` for the new tier fields `people_per_ticket`, `require_guest_names` and `groups_available`, and the ticket fields `group_size` and `group_members` (#1770).

### Changed

- The passive waitlist "spot available" notice now counts places (people) instead of distinct buyers, so it also fires when a buyer with several tickets or a group cancels on a full event (#1770).

### Fixed

- An offline refund no longer sends the waitlist "spot available" notice a second time (#1770).
- `GET /dashboard/events` with `include_past=true` now returns past events too. The MCP tool `list_my_events` inherits the fix (#1914).

## [3.19.1] - 2026-12-16

### Changed

- A refused token refresh now writes one `token_refresh_rejected` warning log line (operator-facing, no change to the API response) (#1496).
  - The field `reason` is one of `invalid`, `expired`, `user_missing`, `session_not_allowed`, `tenant_invalid` or `reused`.
  - For `reused`, the fields `grace_reason`, `blacklisted_age_s` and `lineage_live_tokens` tell a lost rotation from a revoked session.
  - The line has `user_id`, `sid` and `token_age_s` when known. It never holds a token value.

### Deployment

- This release adds no migration. Deploy order is free.

## [3.19.0] - 2026-12-15

### Added

- The MCP server can create organization link and text resources, attach them to events and series, and ask for confirmation when visibility goes beyond members, while file resource creation stays REST-only (#1762).
- MCP: the `create_potluck_item` tool lets an organizer add a potluck item (#1762).
  - It needs the `org:potluck` scope and the `manage_potluck` organization permission.
  - The item starts unclaimed, and the result has no note.
  - The call needs `confirm=true`, because attendees get a notification.
  - It uses the new REST route `POST /events/{event_id}/potluck/organizer-items`. The session-only attendee create route is unchanged.

### Deployment

- This release adds no migration. Deploy order is free.

## [3.18.0] - 2026-12-15

### Added

- Single sign-on with an OIDC provider now works on organization custom domains (#1891).
  - The user confirms the destination on the main site, then returns to the custom domain signed in.
  - The session is bound to that domain, like a password login there.
  - Staff and superuser accounts must sign in on the main site.

### Changed

- OAuth app consent and registration, invitation-link creation and viewing, staff grants and member invitations, payout-account (Stripe) onboarding, integration connections, webhook destination secrets and Telegram linking now require signing in on the main site (a session started on a custom domain gets 403 `tenant_session`) (#1891).

### Deployment

- This release adds no migration. Deploy order is free: old frontends never send `return_host`. Ship it together with frontend v2.54.0.

## [3.17.0] - 2026-12-14

### Fixed

- A data migration repeats the move of `private` organizations to `members-only`, for any row written after the first run (#1886).
- Announcement sends and sweeps lock only the announcement row, not the organization row, so they no longer wait on flows that lock the organization first (#1885).
- The series digest now goes to members and followers only for open occurrences, and draft occurrences produce a separate notice for the owner and staff only (#1884).

## [3.16.0] - 2026-12-13

### Changed

- An organization is now never less visible than its live events need, so the organizer link on a public event page no longer leads to a 404 (#1882).
  - A public, unlisted or invite-only event needs the organization to be at least unlisted. A members-only event needs at least members-only. A staff-only event needs nothing.
  - Publishing an event, creating it live, widening a live event's visibility or moving it into the future, auto-publishing series occurrences, and propagating a template visibility now check this rule.
  - When the organization is too low, the request returns 409 `org_visibility_too_low` with `required_min`, `current` and `allowed`. Send the same request again with `org_visibility` (one of `allowed`) to raise the organization in the same step.
  - The `org_visibility` field is on the event status, create and edit bodies, the series template edit body and the series generate body. The MCP tools `publish_event`, `update_event` and `generate_series_events` accept it too.
  - Lowering an organization's visibility below what its live, not-yet-ended events need returns 409 `org_visibility_below_live_events` with `required_min` and `blocking_events`.
  - The daily series generation creates occurrences as drafts when the organization is too low for them.
- Organizations no longer accept the `private` visibility, and a request with it returns 422 (#1882).
  - For an organization, `private` meant the same as `members-only`. Existing private organizations move to `members-only`.

### Fixed

- `PUT /event-admin/{event_id}/schedule` and the MCP tool `update_event_schedule` now require `sessions` (#1846).
  - A request without `sessions` returns 422 and leaves the schedule unchanged.
  - Send `"sessions": []` to clear the schedule.

## [3.15.0] - 2026-12-12

### Changed

- The event slug route (`PATCH /event-admin/{event_id}/slug`) and the four event logo and cover art routes accept an optional `If-Match` header (#1857, #1859).
  - A stale version returns 412 `precondition_failed` and changes nothing.
  - Without the header, there is no check.
  - The routes send the new `ETag`.
  - The two delete routes send it as a header on the 204 response.

### Fixed

- More requests no longer fail with a server error (500) when a row that they use is deleted at the same moment (#1864, #1858, #1701).
  - An RSVP answers 404 when its event is deleted at the same moment, also for a guest RSVP and its email confirmation (#1864).
  - Duplicating an event, or generating the events of a recurring series, answers 409 and asks to try again when a venue or sector that the copy uses is deleted at the same moment (#1858).
  - Nothing is created when the copy answers 409.
  - A seated ticket tier whose sector was deleted must be fixed before the copy works.
  - Changing a webhook destination that waits for the owner's review answers 404 when its organization was deleted at the same moment (#1701).
  - A checkout that saves the billing details to the profile no longer fails when the profile is deleted at the same moment; the profile is created again with the submitted details (#1701).
- Staff also get the "membership request" notice at once when a blacklist entry is removed (in the app or the Django admin) or renamed, or a whitelist request is saved in the Django admin, and an application then waits for their decision (#1855).
  - Only the applicants that the entry matched are checked again. An application that another blacklist entry, a whitelist step or a questionnaire still holds back sends no notice.
  - Linking an entry to an account does not do this: those applicants hear on their next read, as before.
- Membership: a free join refuses a user who is banned or hard-blacklisted in the organization, also when the user is staff, as the staff approval already does (#1856).
- Membership: a free join no longer undoes a staff pause that is saved at the same moment (#1845).

## [3.14.0] - 2026-12-12

### Added

- FAQ lists on events, event series and organizations, public and returned in the detail responses (#1801).
  - Each entry is a plain-text question (1 to 200 characters) and a Markdown answer (up to 2000 characters); a list holds at most 50 entries.
  - Organizers replace the whole list with `PUT /event-admin/{event_id}/faq`, `PUT /event-series-admin/{series_id}/faq` and `PUT /organization-admin/{slug}/faq`.
  - The MCP tools `update_event_faq`, `update_series_faq` and `update_organization_faq` do the same.
  - Event duplicates and new series occurrences copy the event FAQ.
  - These routes and the event schedule route accept `If-Match` and return 412 on a stale version.
- Organizations can require a complete profile (profile picture, pronouns and a name) before someone becomes a member (#1853).
  - The new organization setting `requires_full_profile` is off by default. It is in the organization edit and admin read schemas and in the Django admin.
  - The join eligibility check answers `requires_full_profile` with the next step `complete_profile` and a new `missing_profile_fields` list. The definition is the same as for events.
  - `POST /apply`, `POST /subscribe`, the legacy membership request and an open invitation link answer 400 with the eligibility body, and create no application. The Telegram bot tells the person to complete the profile.
  - Existing members, applications that are pending or approved, open subscriptions, staff, and memberships that staff grant are not affected.

### Fixed

- Staff now get the "membership request" notice when an application starts to wait for their decision, not when the row is created (#1818).
  - An application that still waits on the applicant, a questionnaire evaluation or a whitelist step sends no notice yet.
  - The notice is sent once for each application. A new column `staff_notified_at` records it.
  - A questionnaire evaluation that is approved later, a whitelist approval, or a submitted questionnaire that needs no evaluation, also sends the notice. The applicant does not need to open the application again.
  - Applications that are pending at upgrade time count as already notified.
  - An application that the previous release creates during a rolling deploy can send one extra notice.
- Organizations: the Django admin refuses to delete an organization while one of its events has an active, checked-in or cancelled ticket (#1797).
  - The message says to cancel those events instead.
  - An organization with no tickets, or only unfinished checkouts, is still deleted.
- Organizations: deleting an organization also deletes the questions and votes of its organization-level polls (#1820).
- Organizations: deleting an organization in the Django admin no longer can deadlock with a webhook destination that is disabled at the same time (#1799).
- Membership tiers: deleting a membership tier pauses the sales of each ticket tier that was restricted only to it, which before became open to every member (#1823).
  - A ticket tier that is also restricted to another membership tier is not changed.
  - The Django admin names the paused ticket tiers.
  - The MCP `delete_membership_tier` confirm text says that they are paused.
- Some requests no longer fail with a server error (500) when a row that they use is deleted at the same moment (#1810, #1814, #1824, #1701).
  - A signed-in checkout, or a paid online guest checkout, answers 409 and asks the buyer to try again when a capacity-limited general-admission sector of the cart is deleted after the cart was read. Nothing is bought.
  - Creating or updating a ticket tier or an event with a venue or sector that does not exist (also one deleted at the same moment, or one of another organization) answers 404.
  - An RSVP to an event that is being deleted answers 404 in most cases. A small window still answers 500 (#1864).
  - Some other organizer and account actions answer 404 when their item was deleted at the same moment. Turning two-factor authentication on or off, or creating an organization, answers 403 when the account was deleted.

### Changed

- Routine dependency update: celery 5.7.0, httpx 0.29.0, django-unfold 0.112.0, django-solo 2.8.0, euinvoice 0.2.2, instructor 1.18.0 and other patch and minor bumps (#1850).

### Security

- Dropped the `orjson` dependency in favour of the stdlib `json` module, which removes its open advisories from the dependency tree. The GDPR data export keeps the same output format (#1848).

## [3.13.0] - 2026-12-11

### Fixed

- Editing or scheduling an announcement now locks the row and checks its status on the locked row. A send that commits meanwhile is no longer overwritten: a sent announcement keeps its status, `sent_at` and `recipient_count`, and the request gets a 422. Both routes save only the fields they change. Deleting an announcement takes the same lock, so a delete cannot remove a row that was just sent. (#1809, #1634)
- Editing a potluck item no longer sends a claimed or unclaimed notice. Only a change of assignee notifies. The update response now carries correct `is_assigned` and `is_owned` flags, so the MCP `update_potluck_item` tool needs no `confirm` and returns both flags. (#1806, #1808)
- Events: an event delete, or a series delete, is refused with a 409 when an event that has not ended has a yes or maybe RSVP; the message says to cancel the event instead (#1817).
  - Past events, and events whose RSVPs are all "no", are still deleted.
- Discount codes: a code limited only to the events, series or tiers that a delete removes is deactivated and kept, instead of becoming valid for the whole organization (#1812).
  - A code that has or had a scope is never valid for the whole organization by accident.
  - When a delete removes the last event, series or tier of a code, the code is valid nowhere, also if it is turned on again (#1826).
  - An organizer edit that removes all the events, series and tiers of a code (API, MCP or Django admin) still makes it valid for the whole organization.
  - Saving a code that already has no scope does not make it valid for the whole organization.
  - Migration `events.0168` marks every existing code with a scope.
- Polls: deleting an event, or a series, also deletes the questions and votes of its polls (#1816).
- Events: the refusal to delete a series whose series pass was ever held now says that such a series cannot be deleted and to cancel its events instead (#1815).

### Changed

- Questionnaires: `POST /events/{event_id}/questionnaire/{questionnaire_id}/submit` and `POST /me/organizations/{slug}/membership-questionnaire/{questionnaire_id}/submit` take an optional `turnstile_token`. When bot protection is configured, a `ready` submission without a valid token gets a 400 before anything is saved or evaluated. Clients must send the token (drafts do not need one). The token is single-use, so a failed submit needs a fresh one (#1822).
- Membership: when a membership questionnaire is approved and the user has nothing left to choose, the user becomes a member at once (#1834).
  - The user gets the membership welcome instead of the "continue joining" result notice.
  - The tier must be fixed: a tier-specific questionnaire, or the organization default with exactly one standard tier.
  - That tier must have no active plans, and no staff approval may be required.
  - Refused users (for example banned or paused) stay approved and not joined.
  - A membership the user already holds (any status except cancelled) is never changed.
  - Earlier approvals are not changed.

## [3.12.0] - 2026-12-10

### Added

- MCP: public event, series, organization and reference reads, event revenue, ticket attribution and subscription metrics aggregates, waitlist settings, and the tier VAT exemption reason in tier results (#1762).
- MCP: potluck item list and update, unschedule an announcement, and set the events or series of a questionnaire (#1762).
- MCP: delete tools for events, event series, ticket tiers, series passes, discount codes, announcements, venues, sectors, seats, price categories, membership tiers and plans, resources, questionnaires and their parts, and potluck items (#1762).
  - Also clear tags, remove logos and cover images, and unassign a questionnaire.
  - A call without `confirm: true` returns a preview and changes nothing; the client shows it, then calls again with `confirm: true`.

### Changed

- Events: `DELETE /api/event-admin/{event_id}` and `DELETE /api/event-series-admin/{series_id}/` refuse an event, or a series with an event, that has an active, checked-in or cancelled ticket, with a 409 that says to cancel the event instead (#1784).
  - An event with no tickets, or only unfinished checkouts, is still deleted.
  - The Django admin single and bulk deletes of events and series follow the same rule for every user.
  - An organization delete is not guarded yet (#1797).
  - The frontend must regenerate its API client.
- Questionnaires and venues: deletes that would destroy submitted answers or seat links are refused (#1762).
  - A questionnaire section, question or option delete answers 409 once the questionnaire has a submitted (READY) answer.
  - A venue sector or venue delete answers 400 when a seat has a ticket or an active hold.
  - A venue sector or venue delete answers 409 (try again) when a tier, event or ticket is linked to it while the delete runs.
  - The frontend must regenerate its API client.

### Fixed

- Notifications: a membership application now sends one notice for each party that matches the outcome (#1807).
  - Staff get "applied to join" only when the application waits for their review.
  - A free tier join sends staff the new "member joined" notice and the person one welcome notice.
  - A paid or free plan sends "member joined" when the first payment completes the application, not at apply time.
  - An offline plan sends staff only the "joined, awaiting payment" notice.
  - "Member joined" goes only on a first join: the person had no member record in the organization before. A lapsed (cancelled) member who comes back is not a first join.
  - A cancelled member made active again by a free tier or a free plan (also when staff create the free subscription) gets one welcome notice. On an online plan they get the payment receipt, as before.
  - The outbound webhook `membership.request_created` is not changed.
- Questionnaires: future occurrences of a recurring series keep their questionnaire when the questionnaire's event list is replaced (#1762).
  - The replace and assign responses list the same events as the questionnaire read.
- Announcements: an announcement that the scheduler sends while someone unschedules it stays sent and cannot be sent twice (#1762).
- Admin: an RSVP that staff add in the Django admin has source "staff", not "self".
  - This covers the add form and the event page inline.
  - RSVPs that staff added before this fix keep source "self".
- Admin: deleting a webhook destination locks the destination row before the cascade, as the API delete does.
  - A concurrent disable can no longer deadlock with the delete.
- Questionnaires: after the application deadline, a rejection in cooldown or out of attempts now gets the same reason and next step as before the deadline (#1780).
  - An expired approval after the deadline now gets `APPLICATION_DEADLINE_PASSED`; before, it got `QUESTIONNAIRE_MISSING`. The user stays denied.
- Questionnaires: a negative retake cooldown is refused on create, update and in admin (#1791).
  - A stored negative value is set to zero.
- Events: an event or series-template update without `If-Match` no longer drops a visibility toggle that another update changed at the same time (#1783).
- Telegram messages show code spans, bold and italic from markdown fields correctly, and no longer fail on link titles with quotes; a merged register note no longer loses the entry's text in a rare truncation case; `resanitize_markdown` processes every row even when a legacy row fails validation (#1782, #1787, #1788).

## [3.11.1] - 2026-12-09

### Changed

- Admin: the RSVP list shows the newest RSVP first. It has source, created and updated columns, filters for source, organization and creation date, a date drill-down, and search by user email. Source, created and updated are read-only on the RSVP form (#1793).

## [3.11.0] - 2026-12-09

### Added

- Events: `GET /api/event-admin/{event_id}`, every event-admin route that returns or changes the event, and `POST /api/organization-admin/{slug}/create-event` send an `ETag`. `PUT /api/event-admin/{event_id}` takes an optional `If-Match` header and answers `412` with `code: "precondition_failed"` when the event changed since that version was read. Without the header, the update works as before. `ETag` is in the CORS exposed headers and `If-Match` in the allowed request headers. The MCP `get_event` tool returns a `version`, and `update_event` takes an optional `version`. Event `updated_at` now also changes on slug, status, waitlist-settings and template-propagation saves. The frontend must regenerate its API client (#1777).

### Changed

- Ticket tiers: the default "General Admission" tier, which a ticketed event without tiers gets, starts with sales paused. Nobody can get a ticket from it until the organizer resumes its sales. An event created through the MCP connector gets no default tier, because the assistant adds its own tiers (#1766).
- `DELETE /api/event-admin/{event_id}/ticket-tier/{tier_id}` refuses a tier that has an active, checked-in or cancelled ticket, with a 409 and a message: pause or hide the tier instead. A tier with no tickets, or only unfinished checkouts, is still deleted. The Django admin delete follows the same rule. The frontend must regenerate its API client (#1776).

### Fixed

- Eligibility: after the application deadline, the check now uses the newest questionnaire submission, not the oldest. A user who retakes a rejected questionnaire and is approved can now access the event (#1759).
- Markdown text (event, organization, questionnaire and other descriptions) is stored as typed: `&`, `<` and `>` no longer come back from the API and the MCP tools as `&amp;`, `&lt;` and `&gt;`, and `>` blockquotes and `&` in link URLs survive a save. Disallowed HTML is still removed. A new `resanitize_markdown --decode-entities --before <datetime>` option fixes the rows that were saved before, including schedule session descriptions and the change history of legal texts and plans. Models without `updated_at` (user bios) are skipped and listed; run them with `--model` (#1772).
- Event notifications: a change to a draft event sends no "Event Updated". The person who changes or publishes an event gets no "Event Updated" or "New Event" for their own change; other staff still do (#1769).
- OAuth: `/.well-known/oauth-authorization-server` lists only the grants we serve (`authorization_code`, `refresh_token`). It no longer lists the device code and client credentials grants (#1773).
- Telegram: a system announcement shows each link once, as a link, and keeps the bullets of a list (#1775).
- Questionnaires: creating a questionnaire accepts `can_retake_after` as an ISO 8601 duration string (`P1D`), as its schema advertises. Seconds still work (#1790).
- MCP: `tools/list` is smaller (from about 187 KB to about 151 KB for 100 tools). Input schemas drop the automatic `title` keys, and JSON-RPC results and tool result text use compact JSON. The web server builds the tool schemas at start-up, so the first `tools/list` no longer takes about 0.7 s (#1758).
- MCP: tool results show the `vat_rate` and an event's `vat_country_mismatch` warning again. VAT IDs and billing fields stay hidden (#1756).
- MCP: the server sends a connector icon in `serverInfo.icons` (512 and 192 px PNG, SVG), and the API host serves `/favicon.ico` (#1761).
- API docs: the schedule session times, the tier cancellation deadline and the announcement offset now state their unit with an example (`duration_minutes`: 180 = 3 hours). The duration fields (tier check-in offsets, questionnaire `can_retake_after` and `max_submission_age`) say they take an ISO 8601 duration string.

### Docs

- Docs sync: fix stale docs (i18n languages, `make check` steps, `make setup` effects, rotation steps, names and paths). `reset_events` help and prompt now say it deletes all users except `@letsrevel.io`. `make e2e-seed` runs `migrate` first.
- MCP: new organizer guide, and a notice that no personal data goes through the MCP server.

## [3.10.0] - 2026-12-08

### Added

- MCP server at `POST /mcp`, on by default. MCP hosts such as Claude and ChatGPT connect through the OAuth provider (dynamic client registration and PKCE) and act for the user. They can set up an organization end to end: organization profile, venues, events, ticket tiers, series and passes, discount codes, questionnaire definitions, membership tiers and plans, and announcements. Each tool runs an existing API route with that route's scopes and permissions. No tool returns attendee or member personal data or evaluates questionnaire submissions. Tools that notify people, publish something or start sales return a preview until the call carries `confirm: true`. No tool deletes anything. `MCP_ENABLED` turns the endpoint off and `MCP_WRITE_TOOLS` turns the write tools off. `GET /api/version` reports `features.mcp`. New protected-resource metadata at `/.well-known/oauth-protected-resource/mcp` (#1750).
- OAuth scope `org:settings`: an app token can edit the organization profile, branding, tags, venues, seating layouts and resources. The consent screen needs the new label. Membership policy, payment instructions and the revenue report cadence stay out of this scope (#1750).
- `PATCH /api/organization-admin/{slug}/profile` edits the organization profile (description, visibility, contact method, city, social links) and returns the public organization fields. App tokens with `org:read` and `org:settings` use this route. The frontend must regenerate its API client (#1750).
- `GET /api/event-admin/{event_id}` returns an event to its staff, drafts included. The frontend must regenerate its API client (#1750).

### Changed

- Checkout: a paid ONLINE ticket with a flat price below 1.00 is charged as 1.00, as the series-pass quote already did. The VAT preview and the discount quote show the same amount. A price of 0 and the other payment methods are unchanged. Stored prices are unchanged (#1743).
- `POST /api/organization-admin/{slug}/update-contact-email` and `PUT /api/organization-admin/{slug}` refuse app tokens. Only a signed-in session can change where the organization's mail goes, or use the full organization edit, which returns billing and tax data and sets membership policy (#1750).

### Fixed

- Updating an announcement's audience now replaces the stored audience. Before, an update that set only one targeting option (for example all members) kept a stored event or tier target, and that older target won when the announcement was sent (#1750).
- Email tasks (`send_email`, `send_account_email`, the guest RSVP and ticket confirmations, and the organization contact verification) no longer store their arguments in task results, so link tokens and email bodies stay out of the result table. Failures of these five tasks no longer show in the admin task-health panel (#1733).
- Organization webhooks: a destination of an organization that changed owner stays under the new owner's review when a Revel admin lifts an admin lock on it, and the owner gets a notice. An ownership transfer keeps the earlier reason of an already-disabled destination, and a destination under review gets no admin-disable notice. The destination API has a new read-only field `owner_review_required` (#1747).
- Webhooks: a drain checks a claimed delivery batch again just before the send, and skips it when its destination was disabled (#1746).
- Webhooks admin: the enable toggle of the destination change form uses the same locked path as the enable and disable actions (#1734).
- Webhooks: deleting an organization destination through the API at the same time as a disable or an ownership transfer no longer fails with a database deadlock.
- Admin: the organization of a membership tier is read-only after the tier exists, so a tier with tokens or members cannot move to another organization (#1745).
- Membership: reactivating a cancelled member through a record link sends only the `membership_granted` message, not also `membership_card_updated` (#1502).
- Organization tokens: a new token that grants neither membership nor staff status is refused by model validation. Existing tokens of that kind keep working until they expire (#1735).

## [3.9.0] - 2026-12-06

### Changed

- Impersonated sessions: more actions return 403 with code `impersonated_session`. These are organization API token create, update and delete; adding staff and changing staff permissions; the personal data export; organization Stripe connect; and deleting, activating or uploading a logo for an OAuth app (#1671, #1674).
- Email-change undo: a refusal with `email_taken` no longer uses up the undo link. The owner can retry with the same link once the address is free, until the link expires (#1674).
- Admin: the event token and organization token admins refuse states that the token API refuses. An event token cannot hold tiers of another event. The invitee fields of an organization token are read-only, and so are the grants of a personal invitation. A new organization token, or a change to its grants, must grant membership or staff status (#1637).
- Webhooks: when the ownership of an organization changes, its enabled webhook destinations are disabled and the new owner is asked to review and enable them again. Destinations that were already disabled are marked for the same review. Until the owner enables such a destination, only the owner can enable, test, change (`PATCH`) or rotate it. Staff get `403` with the code `owner_review_required`. A disable keeps the review mark. Destinations that a Revel admin disabled stay locked. Nothing is enabled again automatically (#1725).
- Webhooks: the owner is told when the signing secret of a generic destination is replaced (#1720).
- Webhooks: a delivery that is older than 24 hours fails on a `429` response, so a receiver that always answers `429` no longer keeps it pending until retention. Younger deliveries still wait for the pause to end (#1717).
- Webhooks API: on `PATCH` of an organization destination, an empty string `""` clears an optional field: `timezone` goes back to the default, and a Discord `credentials.thread_id` is removed. `null` or an absent field stays unchanged. The frontend must regenerate its API client (#1726).
- Webhooks: an edit of an operator destination in the Django admin saves only the changed fields, so it no longer reverts counters or credentials written at the same time (#1718). Updating or rotating the secret of a generic destination is refused while `WEBHOOKS_GENERIC_ENABLED` is off, as creating one already was (#1721).

### Fixed

- Checkout: a discount code no longer takes a paid online ticket below 1.00. The ticket costs 1.00 (a tier already priced below 1.00 keeps its own price), and the code preview and the VAT preview show the same price. A discount to 0.00 stays free (#1648).
- Integrations: an Eventbrite ticket class priced below 1.00 now imports as a paused tier with a sync report entry (`tier_below_online_minimum`). A paused tier is hidden on Eventbrite at the next sync. Raise the price to resume sales; an organization without Stripe also gets the `stripe_not_connected` entry (#1649).
- Events: a duplicated or recurring event keeps an online tier priced below 1.00 paused, so the copy does not go on sale below the minimum (#1649).

## [3.8.1] - 2026-12-06

### Added

- Observability: the `/metrics` endpoint now exports `revel_post_deploy_tasks_failed{task_id}`, a gauge that is 1 when the latest run of a post-deploy task failed (#1715). The Telegram bot now logs a `telegram_bot_heartbeat` line every 5 minutes, so an alert can detect a stopped bot (infra#114).

### Fixed

- Notifications: an open-ended event no longer shows an end time in the app, email, Telegram, the calendar file or the Apple and Google wallet passes (#1722).
- Notifications: user-supplied names (organization, event, series, tier, user) show as plain text in the app, email and Telegram. Markdown, links and HTML in a name no longer take effect (#1719).
- Email log: the stored copy of an email no longer holds the secret part of one-time links, such as reset, verification, invitation, unsubscribe and ownership-transfer links. The email that is sent is unchanged (#1723).
- Notifications: stray HTML entities, such as `&nbsp;` and `&amp;`, no longer show as text in Telegram and in-app notifications (#1739).

## [3.8.0] - 2026-12-06

### Added

- Organizations: an owner can transfer the organization to another person. The owner confirms from their own mailbox, the recipient accepts with a verified account for the offered address, and the transfer completes after 48 hours. Either side can cancel until then. The Stripe account, VAT number and billing details stay with the organization. Every transfer is kept as an audit record. The flow is off until `FEATURE_ORGANIZATION_TRANSFER` is set. In the Django admin, the owner of an existing organization is read-only; superusers use the new "Transfer ownership" view, which needs a reason. `GET /api/version` returns `features.ownership_transfer`, so clients can hide the transfer entry points while the flag is off (#1668).
- Webhooks: organizations can add a `generic` destination that receives each event as a signed JSON POST at their own HTTPS endpoint. Requests follow the Standard Webhooks signing scheme. The signing secret is shown once, at creation and at rotation; after a rotation the previous secret stays valid for 24 hours (a second rotation in that time drops the oldest secret). Failed requests are retried 7 times over about 22 hours (429 pauses are not counted). The feature is off until `WEBHOOKS_GENERIC_ENABLED` is set (#1684).

### Changed

- Admin: the Sales group no longer has view access to email logs (#1723).
- Webhooks: Markdown in user-supplied names (organization, event, tier, attendee) no longer renders in Discord and Slack messages (#1693).
- Webhooks: disabling a destination no longer overwrites failure counters written at the same time, and admin bulk enable/disable takes row locks in a stable order (#1696).
- Deploy: the image label `io.letsrevel.requires.frontend` carries the frontend version range this backend works with (`[tool.revel].frontend` in `pyproject.toml`, checked by `scripts/compat_range.py`) (infra#106).
- OpenAPI: with pydantic 2.14, Decimal fields no longer carry a string `pattern` in the JSON schema. Validation is unchanged. Clients should regenerate their API client (#1737).
- CI: a release that adds migrations since the previous tag must be at least a minor bump. The new `release-bump` job checks release PRs, and `release.yaml` re-checks before it tags. The `/release` command never proposes a patch bump in this case (#1712).

### Removed

- The `notify_user_joined`, `notify_guest_user_joined` and `notify_organization_created` columns of `common_sitesettings` and `common_historicalsitesettings` (migration `common` 0029, phase 2 of #1685). Rollback to 3.7.x is image-only. Rollback to 3.6.x reads these columns. Reversing this migration re-adds them with every flag false, so the old values come back only from a database restore (#1705).

### Security

- Bump dependencies with security fixes (django, django-ninja, grpcio, lxml, sqlparse, jwcrypto, pypdf, filelock, httpx2, soupsieve) (#1737).

### Deployment

- Migration `common` 0029 drops three columns that 3.6.x reads. **Deploy 3.7.x first, and start this release only when no 3.6.x process is running.** A 3.6.x web or Celery container that is still running when 0029 applies fails on every `SiteSettings` read. A direct upgrade from 3.6.x applies 0028 and 0029 in one run, so it has the same window. A rolling deploy from 3.7.x is safe, because 3.7.x does not read the columns.

## [3.7.0] - 2026-12-04

### Removed

- Settings `DISCORD_ADMIN_WEBHOOK_URL`, `PUSHOVER_USER_KEY` and `PUSHOVER_APP_TOKEN`. The admin pings use Webhook Destinations only.
- `SiteSettings` fields `notify_user_joined`, `notify_guest_user_joined` and `notify_organization_created`. Migration `common` 0028 removes them from the model only. The columns stay in the database with a default of false, so old containers keep working. A later release drops the columns (phase 2 of #1685).
- The old Celery task names of the admin pings and the daily recap (`accounts.tasks.notify_admin_new_*`, `events.tasks.notify_admin_new_organization_*`, `events.tasks.send_admin_recap_*`, `events.tasks.send_daily_admin_recap`).

### Added

- Read-only **Webhook Deliveries** admin for the webhooks engine. The admin sidebar link opens it. The old `integrations` delivery list stays available at its URL.
- Organization webhooks: event types for organizations (#1683). An organization destination can subscribe to `ticket.sold`, `ticket.cancelled`, `ticket.refunded`, `payment.disputed`, `series_pass.sold`, `rsvp.updated`, `membership.request_created` and `contact_message.received`. The messages carry counts, amounts and links. They never carry an email address, a phone number, answers or message text.
  - A daily or weekly organization summary (counts only), with `summary_cadence`, `summary_hour`, `timezone` and `send_empty_summary` on the destination API.
  - An opt-in for attendee names (`include_attendee_names`), which needs the current organizer terms version (`GET .../webhooks/attendee-names-terms`). Names go only for registrations made after the opt-in and after the attendee notice went live. A new terms version pauses names until the organization accepts it again; `attendee_names_terms_current` on the destination shows this. Only ticket and RSVP events carry a name.
  - `GET`/`PUT /api/me/attendee-name-sharing`: a user can object to organizations receiving their name.
  - `features.org_webhooks` in `GET /api/version`, and `attendee_names_shared` on the event detail.
  - All of this is behind `WEBHOOKS_ORG_ENABLED` (default off). While it is off, the organization webhooks API answers 404 and nothing is sent to organization destinations.

### Fixed

- API: a request that fails with an unexpected error (500) now saves nothing. Its earlier changes are undone, and the emails and background tasks that it queued to run after the save are not sent.
  - An error that the API answers with a defined status (for example 400, 409, 502 or 503) works as before.
- API: a change to an item that someone deletes at the same moment now answers 404, not 500.
- Blacklist: an account no longer becomes the linked holder of an entry through a phone number that nobody verified. An entry still blocks every account with that phone number. At registration, only a verified email or a connected Telegram account links an entry (#1605).
- Blacklist: Telegram usernames now match without regard to case on every path, also for an entry that was stored in mixed case (#1606).
- Blacklist: an edit or a delete of an entry at the same moment as an account deletion no longer loses or restores an identifier, and no longer fails with an error (#1616).
  - In the Django admin, only the reason of an existing entry can be changed. The organization, the linked account, the identifiers and the names are read-only.
  - An entry that is gone when the edit is saved gives a message (admin) or a 404 (API). An API delete of an entry that is gone gives a 404. An admin delete of an entry that is gone succeeds without a message.
  - Connecting a Telegram account to an account that is being deleted is refused. Nothing is linked and the connect code stays valid.
  - Adding an entry that links an account (through the API or the Django admin) no longer links an account that is being deleted. A quick add of such an account is refused. A manual add then creates an unlinked entry. In the Django admin, the add is refused.
  - In the Django admin, attaching a Telegram account to a user now links that user's matching blacklist entries and applies their consequences. Attaching it to, or adding it for, an account that is being deleted is refused. A Telegram account that belongs to a user can no longer be moved to another user in one step: detach it first, then attach it.
  - A Telegram connect code can no longer move a Telegram account that already belongs to a user.
- Blacklist: a new task runs every 15 minutes and links the entries of verified accounts that the link after the email verification missed, with its consequences (#1622).
- Blacklist and members: a ban, a member removal or an account deletion at the same moment as a payment, a member edit or another account deletion no longer fails with a database error (#1653).

### Deployment

- Migration `webhooks` 0003 still imports the old Discord and Pushover values once. It reads them from the environment now, so a self-hoster who skipped 3.5 and 3.6 also keeps the pings. Check the admin after upgrading.
- After the upgrade has run migration `webhooks` 0003, remove `DISCORD_ADMIN_WEBHOOK_URL` from `.env`. Keep `PUSHOVER_*` only for Alertmanager.
- Messages that a 3.5.x or 3.6.x release left in the queue for the removed task names are dropped.
- Migration `common` 0028 does not drop columns. It sets a database default on three `SiteSettings` columns and removes the fields from the model state. Old containers and a rollback to 3.6.x keep working.
- **Organization webhooks (#1683): keep `WEBHOOKS_ORG_ENABLED` off in production until the updated Terms of Service and privacy policy are live.** This release can deploy with the flag off. Set `WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE` only when the frontend attendee notice is live: until then, attendee names cannot be turned on.
- Migration `webhooks` 0006 adds nullable columns (or columns with a database default) to the destination tables and a new `AttendeeNameObjection` table. A rolling deploy is safe.
- The frontend must regenerate its API client (`pnpm generate:api`) for the new fields and endpoints.
- New beat task `events.recover_blacklist_links`, every 15 minutes. The data migration `events` 0164 adds its row. An old worker may log one unregistered-task error during the rollout. Check after the deploy that the `Recover blacklist links` beat row exists and is enabled.
- Migrations in this release: `common` 0028 (state-only field removal; the columns stay until #1705), `events` 0164 (beat row) and `webhooks` 0006 (additive). Rollback to 3.6.1 is safe. No migration is a restore-only marker.
- Do not deploy between 09:00 and 09:10 Europe/Vienna: the daily recap of that day can be skipped.
- After the deploy, open the webhooks admin and check that the 2 operator destinations are still enabled.

## [3.6.1] - 2026-12-03

### Fixed

- Django admin forms now use the Unfold widgets for every declared field. Their inputs had no outline on the dark theme. The credential fields still never show a stored value.
- The webhook destination admin shows only the credential fields of the selected provider. The provider of an existing destination is fixed: its select is disabled.

### Deployment

- This release adds no migration. It changes only the Django admin. A rolling deploy is safe. Do not deploy between 09:00 and 09:10 Europe/Vienna: the daily recap of that day can be skipped.
- After the deploy, open the webhooks admin and check that the destinations are still enabled.

## [3.6.0] - 2026-12-03

### Added

- Organization webhook destinations API under `/organization-admin/{slug}/webhooks/`. An organization can list, create, read, update and delete destinations, enable and disable them, send a test and read the delivery log. `GET .../event-types` lists the event types a destination can subscribe to. `POST .../destinations/{id}/test` waits at most 5 seconds and is limited to 10 requests per hour for each user. `GET .../destinations/{id}/deliveries` is paged and has a `status` filter. Credentials are write-only: a response shows only `target_hint` (the host and the last 4 characters). An update merges the credential fields you send over the stored ones, and the provider cannot change. An organization can have at most `WEBHOOKS_MAX_DESTINATIONS_PER_ORG` destinations (default 10). A `400` error body has a stable `code`: `invalid_credentials`, `invalid_event_types`, `destination_limit_reached` or `provider_mismatch`. `credentials_check_unavailable` comes with a `503` when Pushover cannot be reached to check the credentials. `destination_changed` comes with a `409` when another update changed the credentials at the same time. A destination that a Revel admin disabled stays off: the organization's enable, update and test answer `400` with `disabled_by_operator`, and the owner gets a `webhook_destination_disabled` notice when the admin disables it. The frontend must run `pnpm generate:api`.
- New staff permission `manage_webhooks` (default off). Owners always have it. These endpoints accept a user session only: OAuth apps cannot use them, and an impersonated session cannot change anything.
- Slack as a webhook provider: an incoming-webhook URL (`https://hooks.slack.com/services/...`). Each event is one message with Block Kit blocks and a plain-text fallback. Slack treats `&`, `<` and `>` as control characters, so Revel escapes them. A `403`, `404` or `410` answer from Slack disables the destination. A `429` answer pauses it for the `Retry-After` time. Slack is also available for operator destinations in Django admin.
- The organization owner gets a notification (`webhook_destination_changed`) when a destination is created or gets a new target, and another (`webhook_destination_disabled`) when Revel disables a destination because it is gone or keeps failing. The messages show the target hint, never the credentials. Both types are transactional.
- A superuser can disable an organization destination in Django admin.
- Organizations cannot subscribe to any event type yet. The organization event types arrive with a later task of the same epic (#1677), so a new destination has an empty list for now.
- Operator events: `organization.first_event_published` (an organization publishes its first event), `organization.stripe_connected` (with `first`), `organization.stripe_disconnected` and `platform.fee_collected` (one per paid checkout session, with the fee per currency, and one per paid membership invoice). Each is sent once per real change, also when Stripe sends a webhook twice or late. A checkout on the platform's own Stripe account sends no `platform.fee_collected` (no application fee is charged there), and the admin actions that bind, unbind or clear the platform account send no connect or disconnect events. Existing operator destinations are subscribed to `platform.fee_collected`; the other three are offered in the admin. Organizations that already published an event, or are connected to Stripe, at upgrade time do not get a "first" event.

### Fixed

- Account deletion and erasure now blank the applicant email and note of the referral applications of the account (#1689). This covers rows that are linked to the account, and rows that are not linked but have a verified current email, or a recorded past email, of the account (also a `+tag` or Gmail dot variant). An unverified account does not match unlinked rows. The row stays, with its status, code and dates. A blocked row also keeps its normalized email as the block key, so the block still applies. A row whose mailbox belongs to another live account is not changed. The `referral.application_submitted` webhook payloads of these applications lose their email and note too.

### Deployment

- Migrations `events` 0162 (new table `OrganizationMilestone`), `events` 0163 (backfill of that table), `webhooks` 0004 (subscribes the operator destinations to `platform.fee_collected`), `webhooks` 0005 (the Slack provider choice) and `notifications` 0044 (two new notification types). A rolling deploy is safe.
- A post-deploy task (`backfill-organization-milestones-1681`) runs the milestone backfill again after the web rollout, so an event that an old container publishes during the deploy does not cause a second "first" event later. Check its status after the deploy.
- Organization destinations send only when the `celery_webhooks` worker runs AND the producers have `WEBHOOKS_QUEUE=webhooks`. The infra repo (infra#101) starts `celery_webhooks` and sets `WEBHOOKS_QUEUE=webhooks` in `docker-compose.yml` on `web`, `celery_default`, `beat`, `telegram`, `post_deploy` and `celery_webhooks`. Pull infra#101 and start `celery_webhooks` before the deploy. Without `WEBHOOKS_QUEUE` the deliveries go to the default queue and are still sent. The worker size variables `WEBHOOKS_CONCURRENCY`, `WEBHOOKS_MEM_LIMIT` and `WEBHOOKS_CPU_LIMIT` are for compose only.
- Do not deploy between 09:00 and 09:10 Europe/Vienna: the daily recap of that day can be skipped.
- Frontend: run `pnpm generate:api` to use the new API (new `409` code `destination_changed` and new `400` code `disabled_by_operator`).

## [3.5.0] - 2026-12-02

### Changed

- Referral payouts now follow the referral pinned to each organization when it is created, not the organization's current owner. A referral pinned to an organization keeps earning after the referred user deletes their account. Superusers may own more than one organization.
- **Breaking:** `POST /otp/verify` (enable 2FA) and `POST /otp/disable` now require the `password` field, in addition to the TOTP code. An account with no usable password gets `400`: it must set a password first. A wrong password gets `400`. After repeated wrong passwords the route answers `429` with `code: "password_locked"` and a `Retry-After` header. The limit is per account. `POST /otp/disable` checks the TOTP code first.
- **Breaking:** 2FA is now asked on every sign-in that issues tokens.
  - `POST /auth/oidc/exchange` answers `{"type": "otp", "token": ..., "return_url": ...}` for an account with 2FA on. The client finishes at `POST /auth/token/pair/otp`. A wrong code burns the temporary token. The user must start the OIDC sign-in again.
  - `POST /account/verify` and `POST /account/email-change-confirm` answer `token: {"type": "otp", "token": ...}` instead of a token pair for an account with 2FA on.
- An impersonated session is now refused (`403`, `code: "impersonated_session"`) on these actions: 2FA setup, enable and disable; email-change request; deletion request; identity unlink; OAuth consent screen and decision; OAuth app create, update and secret rotation; Telegram connect and disconnect; referral Stripe onboarding.
- While an email change can still be undone, a deletion request and a deletion confirmation are refused (`400`). A password-reset link or a deletion link made for another address than the current one of the account is refused.
- The email-change notice sent to the old address now contains the undo link.
- Each `GET /otp/setup` call issues a new 2FA secret while 2FA is off. Only the most recent QR code works.
- The OIDC profile-picture fetch now uses a new shared outbound HTTP client (`common.safe_http`). The webhooks engine uses the same client.
- The frontend must run `pnpm generate:api`.

### Added

- Webhook destinations in Django admin (**Webhook Destinations**) for the operator. The new user, new guest, new organization and referral application pings and the daily recap now go through the webhooks engine. An operator destination picks its event types and an optional daily or weekly summary at a chosen hour and time zone. Credentials are write-only. **Send test** shows the result at once. Access needs the model permissions on webhook destinations. Organization destinations are visible to superusers only, read-only, and can be disabled. Discord pings now arrive as embeds (a title and the same text). A burst of Pushover pings arrives as one "N Revel events" message that lists only the titles.
- Outbound webhooks engine (Discord and Pushover) with an outbox, retries and auto-disable. New environment variables: `WEBHOOKS_QUEUE` (default `celery`), `WEBHOOK_DELIVERY_RETENTION_DAYS` (30), `WEBHOOKS_MAX_DESTINATIONS_PER_ORG` (10), `WEBHOOKS_GENERIC_ENABLED` (false) and `WEBHOOKS_ALLOW_PRIVATE_TARGETS` (false). The retention sweep keeps events for at least 8 days, whatever `WEBHOOK_DELIVERY_RETENTION_DAYS` says, so that a weekly summary is not sent twice. New beat tasks: `webhooks.relay` (every minute) and `webhooks.retention` (daily).
- `POST /account/email-change-revert` with `{"token": ...}`. After a confirmed email change, the old address gets a single-use undo link. The link is valid for 72 hours. The undo restores the old address and ends all sessions. It removes the password and sends a password-reset email to the old address. It turns 2FA off if 2FA changed after the email change. It removes OIDC identities linked after the email change. It removes the Telegram links of the account. An undo voids the undo links of later email changes.
- Setting `EMAIL_CHANGE_REVERT_LIFETIME_HOURS` (default `72`).
- User fields `email_changed_at`, `totp_changed_at` and `identities_changed_at`, and the `EmailChange` table.

### Deployment

- Migration `webhooks` 0003 imports `DISCORD_ADMIN_WEBHOOK_URL`, `PUSHOVER_APP_TOKEN`, `PUSHOVER_USER_KEY` and the `SiteSettings` notification flags once, into operator webhook destinations with the same messages. After the upgrade these settings and flags are ignored. Check the admin after upgrading: a value that fails validation is skipped, and the migration output names the skipped provider. The daily recap beat row is replaced by `webhooks.dispatch_due_summaries` (hourly). During the rolling deploy one Discord ping can be sent twice. `PUSHOVER_*` stays in the infra `.env` for Alertmanager. Do not run the migration between 09:00 and 09:10 Europe/Vienna: the daily recap of that day can be skipped.
- A post-deploy task (`pin-organization-referrals-1669`) pins each organization to its owner's referral. With `deploy-rollout.sh` it runs after the web rollout, so it also covers organizations that old containers created while the deploy was in progress. With another deploy method, or to run it again: `manage.py pin_organization_referrals --dry-run`, then without `--dry-run`, after the last old web container stopped.
- One migration (`accounts` 0043). It adds nullable columns and a new table. A rolling deploy is safe.
- `EMAIL_CHANGE_REVERT_LIFETIME_HOURS` is a new optional environment variable. The default needs no change.
- Deploy the frontend `/account/email-change-revert` page with or before this backend release. The undo email links to it.
- Deploy the frontend that sends `password` to the 2FA routes and handles the `otp` answer together with this release. An old client cannot enable or disable 2FA, and cannot finish an OIDC sign-in of a 2FA account.

## [3.4.1] - 2026-12-01

### Changed

- Post-deploy tasks now run by default (`FEATURE_POST_DEPLOY_TASKS` defaults to `True`; set it to `False` to opt out). A new post-deploy task syncs the Stripe webhook endpoints whenever a release changes the event lists, so the manual `provision_stripe_webhooks --sync` step is no longer needed after a release once the deploy runs `manage.py run_post_deploy` (infra#92).

### Deployment

- The first run of the new sync task is a no-op on instances that were synced by hand for 3.4.0 (the command is idempotent).

## [3.4.0] - 2026-11-30

### Changed

- OpenAPI contract (declarations only, no runtime change): the event status and slug routes now declare the field-error `400` body (`{"errors": ...}`) as well as `{"detail": ...}`, and the event schedule route declares it as its `400` body. `POST /series-passes/{pass_id}/checkout` declares its `404`, `409` and `429` answers. The frontend must run `pnpm generate:api`.
- `GET /organizations/by-domain/{hostname}` now also returns the organization's `visibility` (new required field in the response schema; additive).

### Fixed

- A user whose notification preference row is missing no longer breaks delivery. Every delivery path now creates the default row on first read.
- Staff notifications for an RSVP (created, updated, cancelled) show the email, not the account name, when staff recorded the RSVP for a holder the organization does not know.
- A delayed payment method that Stripe reports as paid later now confirms the tickets and series passes, if the payment arrives while the reservation is held. Before, the buyer paid and got no ticket. A payment that arrives after the reservation expired is refunded in full. Real SEPA debit settles in days, so it is refunded for now.

### Deployment notes

- Run `manage.py provision_stripe_webhooks --sync` on production and on the demo after the deploy. The webhook endpoints must subscribe to `checkout.session.async_payment_succeeded` and `checkout.session.async_payment_failed`, or Stripe does not send these events.

## [3.3.1] - 2026-11-29

### Deployment notes

- Production runs 3.2.0, pinned with `REVEL_TAG=3.2.0`. The pin stays until a deploy names a new tag, so deploy with `./deploy.sh 3.3.1`. A deploy from 3.2.0 directly to 3.3.1 is safe, and 3.3.0 needs no separate step.
- Migrations: only `events` 0159 (from 3.3.0). It changes only `on_delete` and emits no SQL. This release adds no migration.
- Celery: this release adds no task and no beat row. 3.3.0 added the task `events.link_blacklist_entries_for_user`. During the rollout, an old 3.2.0 worker can reject this task. The ban still applies, because every check matches the entry identifiers.
- After the deploy, check that:
  - `/api/version` answers 3.3.1.
  - `manage.py check_orphaned_beat_tasks` shows no orphaned beat rows.
  - The web and Celery logs show no "unregistered task" errors.
  - Loki shows `blacklist_entries_linked` after an email verification.
  - The logs show no raw email addresses.
- Staff: some Django admin fields are now read-only, and a save is refused when the row changed after the page opened. Tell staff to reload the admin pages that they opened before the deploy.
- API: the changes are additive only (4 series pass link fields, `has_membership_plans`, and the 400/422 answers for series passes). Frontend 2.41.0 and 2.42.0 work with this release. The frontend release that contains frontend #1347 must deploy after backend 3.3.x.
- A database deadlock now answers 409 `concurrent_change`. Before, it answered 500.
- Rollback: `./deploy.sh 3.2.0`. No database step is necessary.

### Added

- Organization admin API: the organization details now include `has_membership_plans` (true when the organization has an active membership plan).
- Series pass admin API: each coverage row of a pass now includes the covered event's `event_type`, `event_visibility` and `event_status`, and the linked tier's `tier_purchasable_by`. The admin UI uses these fields to warn about coverage that buyers cannot use.

### Changed

- Django admin: the use count of event and organization tokens is read-only. A save of a token page writes only the fields of the form, so claims made while the page is open are kept, and a save over a value that changed after the page opened is refused. To re-open a used-up token, staff raise its maximum uses.
- Django admin: the organization of an event and the series pass of a held pass are fixed after creation, so that an open checkout cannot pay against a new parent.
- Django admin: the admin can no longer change ticket or series pass capacity behind the services.
  - Tickets and held series passes cannot be added in the admin. Their status and tier (or pass) are read-only.
  - The holder of a held series pass is read-only, and its own delete page is refused. A user delete still removes it.
  - The sold count of a ticket tier and of a series pass is read-only, so a save no longer writes back the count shown when the page opened.
  - A save of a ticket, ticket tier, series pass, held series pass, discount code or announcement writes only the fields of the form. A sold count, ticket status, check-in, code use count or send status that a service writes during the save is kept. The cancellation reason of a ticket is read-only.
  - On these admin pages, a save is refused when a value on the page changed in the database after the page opened. The staff user reloads the page and makes the change again.
  - Before, an admin add, status edit or held pass delete left the sold count wrong, so a tier or pass could oversell or lose places.
- Django admin: membership payments and customer profiles are protected like membership subscriptions.
  - Membership payments cannot be added in the admin, and an existing payment is view-only.
  - Customer profiles cannot be added in the admin. The user and organization of an existing profile are read-only, and its own delete page is refused. A user or organization delete still removes the profile.
- Series passes: a pass holder no longer gets a ticket for a covered event that is in draft. Before, only a cancelled event gave no ticket.
  - This applies when a pass is extended to a new event, when a pending pass is activated, and in the sweep that issues missed tickets.
  - The sweep issues the ticket when the event is open or closed again. An event that is un-cancelled to draft gives no ticket until then.
  - A closed covered event still gives its holders a ticket.

### Fixed

- Calendar: a request for week 53 in a year that has only 52 ISO weeks now answers 422. Before, it returned the first week of the next year (#1556).
- Series passes: two changes at the same moment can no longer together break the coverage rule of a series pass. The second change waits for the first, and is then checked against the committed state. It is refused only when it breaks the rule.
  - This applies to a new link through the API, and to a change of the event, the tier, or the pass rule or currency.
  - It also applies to a stricter tier rule and a looser pass rule on the same link.
- API: a request that the database stops because of a deadlock now answers 409 with the code `concurrent_change`, not 500. Nothing of the request is saved, so the client can send it again.
- Django admin: a series pass link that is added or changed in the admin now follows the same coverage rules as the API. The event must be public, open and ticketed, and its series must not repeat.
  - The admin shows the error on the event field. An existing link stays saveable for other edits.
  - A link saved in the admin and a change of its event, tier or pass at the same moment no longer both pass. The second one waits, and is then checked against the committed state. It is refused only when it breaks the rule.
- Series passes: an event that a series pass covers must keep requiring a ticket. A change to RSVP-only is refused while a pass covers the event.
- Ticket tiers and series passes: an ONLINE price below 1 is refused.
  - A tier edit that sends the unchanged ONLINE method no longer fails when the organization has no Stripe. The Stripe check runs only when the method changes or the edit resumes sales.
  - A tier edit can no longer set an ONLINE price below 1.
  - A series pass refuses ONLINE with a price below 1, when it is created or when its price or method changes.
  - A pro-rata quote of an ONLINE pass that falls below 1 is raised to 1. A quote of 0 stays free.
  - Existing rows below 1 stay editable for other fields. An ONLINE tier below 1 cannot resume sales until its price is 1 or more.
- A forced full delete of an erased account (a superuser admin action) gives back the places of the tickets and series passes that it deletes. A tier or series pass no longer stays too full.

### Security

- Log calls no longer pass email addresses, Telegram usernames, email or Telegram ban values, or ban reasons. They name an account by its Revel id. Two operational values stay: the Telegram bot logs the numeric Telegram id, and a processed domain ban logs the normalized banned domain.
  - A log processor also masks email-shaped text that a log line still carries, in any field, in a nested value, and in an exception text, also when the "@" is URL-encoded.
  - Known limits of that safety net: a rarer character in the local part, encoded dots, dotless domains and full-width at signs (#1632).
- The result of the task that deletes old unverified accounts no longer stores their email addresses.
- The result of the domain-ban task stores the ban id, not the banned domain.

## [3.3.0] - 2026-11-28

### Deployment notes

- **Deploy order from production v3.1.0:** do not deploy this release in one jump.
  1. Deploy the `3.2.0` image tag first, and let it run for about one day. If the v3.1.0 Stripe webhook step is not done yet, do it before this deploy. Use the 3.2.0 checks: `showmigrations` lists `accounts` 0042, `common` 0027, `events` 0158 and `oauth` 0003; the three new beat rows exist; the image sweep has `dry_run: true`.
  2. Then deploy 3.3.0 directly. 3.2.1 needs no separate step.
- This release has one migration, `events` 0159. It changes only `on_delete` and emits no SQL.
- After the deploy, check that:
  - `manage.py showmigrations events` lists 0159 as applied.
  - The Celery worker lists the new task `events.link_blacklist_entries_for_user`.
  - The web and Celery logs show no "unregistered task" errors. During the rollout, an old worker drops this task; the ban still applies, because every check matches the entry identifiers.
- In the first hour, look for these events in Loki: `blacklist_entries_linked`, `blacklist_link_task_not_queued`, `blacklist_link_after_verification_failed`. A blacklist create answers 201 or 400, and no longer 500.
- A rollback to 3.2.0 needs no reverse migration.

### Changed

- Django admin: the parent of a product is now fixed after creation, so that an open checkout cannot pay or issue tickets against a new parent.
  - The series of a series pass, the organization of an event series and the event of a ticket tier are read-only on the change page.
- Django admin: the event series admin shows more about the visibility of each series.
  - The series list shows the organization visibility (also as a filter) and the number of events, with a link to them.
  - The series page shows its effective public visibility and the reason for it.

### Fixed

- Series passes and ticket tiers: the API now refuses some invalid pass and tier settings with 400.
  - A series pass refuses a sales end at or before the sales start.
  - A series pass refuses the ONLINE payment method when the organization has no Stripe connection. A create, or an update that changes the method to ONLINE, answers 400, or 422 when the billing information is incomplete. An update that sends the unchanged ONLINE method is not checked, so an existing ONLINE pass stays editable.
  - A series pass or a tier refuses the FREE payment method with a price above 0.
  - A pass or a tier that already breaks one of these rules can still be saved for other edits.
  - Event duplication and recurring events copy a FREE tier with price 0.
- Series passes: an event that a series pass covers can no longer become private or members-only, or move to another series or out of its series.
  - The API answers 400 on `event_type` or `event_series`, and the Django admin shows the error on that field.
  - An event that already broke this rule before the check can still be saved for other edits.
- Ticket tiers: a tier that a series pass covers can no longer get a stricter purchase rule (a stricter "purchasable by" value, or a first membership-tier restriction) than the pass. The change answers 400; change the pass or unlink the tier first.
- Event series: a series page (by id, or by organization and series slug) now opens when the visitor can see at least one event of the series, also when the organization is private.
  - Before, a public event of a private organization linked to a series page that answered 404.
  - The visitor can follow such a series.
  - The series list and search, the series passes and the series resources still follow the organization rule, so they show nothing of a private organization.
- RSVPs, invitations, notification preferences and event-cancellation refunds: a failure to queue the attendee count update no longer turns a saved change into an error response, and no longer stops the steps after it (for example the staff notification of an RSVP). For an RSVP save or a ticket write that stamps its update time, a sweep every 15 minutes then corrects the count; after an RSVP delete, a lost update stays until the next rebuild of that event. An RSVP change also queues the update once, not twice.
- Blacklist: an entry stays in place when its linked account is deleted or erased.
  - The entry is no longer linked to the account.
  - It keeps its email, phone number, Telegram username and reason.
  - It loses its name fields.
  - It also keeps the email that the account had at the time of deletion.
  - It keeps the account's phone number and Telegram username only when the account is a known holder of the organization.
  - A value that the entry does not hold yet goes on it when the field is empty.
  - Otherwise the value goes on one new entry of the organization, unless another unlinked entry already holds it.
  - An identifier that another unlinked entry of the organization already holds stays on that entry.
  - The other identifiers move to that entry when it has no value for them.
  - The entry is deleted only when no identifier is left.
  - A new account that matches a kept entry is blacklisted at once.
  - Each organization links one matching entry to the new account, the oldest one. A match by email counts only when the email is verified, at registration or later.
  - A save of a blacklist entry in the Django admin now waits for the organization lock.
- Blacklist: a manual entry with the phone number or the Telegram handle of an existing entry now answers 400 with a clear message. Before, it answered 500. When the account already has an entry, or the linked entry of another (erased) account holds its email, quick mode and manual mode now refuse with "This user is already blacklisted.". When an unlinked entry holds the account's verified email, that entry is linked to the account and no second entry is created. A phone number or Telegram handle typed in manual mode is added to that entry. The response of a linked entry now shows its real creator.
- Blacklist: a registration or a Telegram connect no longer fails when two entries of one organization match the person, or when the account already has a linked entry there. Each organization links at most one entry to the account, and the ban applies in every matched organization, also when the only match is the entry of an erased account. Verifying an email, converting a guest account or changing to a new verified email now also links the matching entries. A registration links an entry by email only when the email is verified and the account is not a guest.
- Blacklist: an entry that matches several accounts of the organization now applies the consequences to each one. For example, an entry that links one account by its email and also holds the phone number of a staff member now removes that staff member too. The owner is never affected.

## [3.2.1] - 2026-11-27

### Fixed

- A save of a partly loaded record now writes only the fields that were loaded or set, as Django intends.
  - Before, it wrote every column, so it could undo a change that another request had saved to a column that was not loaded.

## [3.2.0] - 2026-11-27

### Added

- Storage: a daily task counts the stored image files (logos, cover images, profile pictures, OAuth application logos and their derived images) that no row uses and that are older than 7 days.
  - It starts as a dry run that only counts.
  - An admin can turn on its deletes in the beat task settings, with no deploy.

### Changed

- API: OpenAPI operationIds no longer end in a random 8-character suffix, so they are the same in every schema dump (for example `auth_obtain_token`). A generated client gets stable type names after one regeneration.
- Uploads: a new logo, cover image, profile picture or OAuth application logo is now stored under a random file name, not the name of the uploaded file. Files that are already stored keep their names.

### Fixed

- Image uploads (profile pictures, organization, event and series logos and cover images, OAuth application logos): the messages for an image that is too large ("Image must be under …MB.", "… megapixels.") and for a file that is not an image are now translated.
  - An uploaded file whose content is not an image now gets "File is not a valid image." from the field check itself. A file that is already in storage is not read again.
- Series passes: a pass holder who was on the waitlist of a covered event now leaves that waitlist when the pass gives a ticket for the event (free and offline passes, the offline confirmation, and tickets for events added to the pass later). An open waitlist offer of the holder for that event is withdrawn, so the spot goes to the next person. Before, the holder stayed on the waitlist and could get offers for a spot.
- Django admin: the "delete selected" action on organizations now removes the stored image files of the organizations and of their events and series (logos, cover art and their derived images) that no other row uses.
- OAuth applications: deleting an application (in the app settings, through client registration management, or in the Django admin, also with "delete selected") now removes its stored logo files that no other application uses.
- Series passes: a checkout of a pass that moves to another event series or organization at the same moment now answers 409 ("The events of this pass changed. Please try again."). The buyer can then try again with the pass as it is now.
- Admin: deleting a ticket in the Django admin now gives its place back to the ticket tier, and the admin refuses to delete a failed payment whose Stripe Checkout session is still open.
- Django admin: the membership admins can no longer change billing data past the subscription service. An existing subscription is view-only, and the add view is refused. A history revert is refused on the subscription, plan, payment and customer-profile pages; the history stays viewable. Subscriptions and payments cannot be deleted from their own admin pages, while deleting a user still works.
- Accounts: the set-password email that follows the email verification of a contested account now carries the return hint of the white-label organization site where the person signed up, as the other account emails do. The link stays on the platform, and the hint is added only while that organization site is still active.

## [3.1.2] - 2026-11-26

### Fixed

- Series passes: the activation of a pass (offline confirm or completed checkout) no longer issues a new ticket for an event whose pass ticket was cancelled meanwhile. A checkout of a pass that the organizer hides or deactivates at the same moment now answers 404.
- Events: the attendee count and the attendee visibility of an event are now updated also when a logo or cover image file of the event is missing from storage. Before, the update failed for such an event. A status change now also ignores invalid values in fields that it does not change; a cross-field rule that an earlier edit broke (for example a waitlist cutoff after the start) still blocks it, and the error names the field to fix.
- Events: the attendee count and the attendee visibility of an event are now rebuilt also when the background job could not be queued after a series pass issued tickets. A sweep every 15 minutes finds an event whose count is stale, for tickets written in the last 24 hours, and queues its rebuild again on each run until the count is correct. It cannot find a lost rebuild whose changes leave the count unchanged.
- Deleting an event, a ticket tier or an event series (in the API and in the Django admin), or an organization (in the Django admin), no longer fails when a series pass issues a ticket for that event at the same moment. A checkout that starts at the same moment as the delete now also gets its open Stripe Checkout session expired.

## [3.1.1] - 2026-11-26

### Fixed

- Attendee invoices: an edit or issue of a draft invoice that is deleted at the same moment (for example by a refund) now answers 404, not 500. A PDF download that makes the PDF of such a draft also answers 404.
- Event and organization lists: "Nearest first" (`order_by=distance`, the default) now orders events at the same place by start time, and organizations at the same place by name. Every order of these lists now ends with the id, so a row no longer repeats or goes missing between pages.
- Blacklist: a manual entry by email now answers "An entry with this email already exists." when an entry for an erased account keeps that email. Before, it created a second entry for the same person.
- Calendars (`GET /events/calendar` and `GET /dashboard/calendar`): a week, month or year now holds the events whose start date, in the event's own timezone, falls in it. Before, the API cut the period in UTC. An event that started near midnight UTC could be missing from the period where the calendar shows it.
- Django admin: deleting an event, ticket tier, event series, ticket or organization now ends the unfinished checkouts it removes, as the API does. The open Stripe Checkout sessions expire and the discount code uses go back. The tier and series inlines on the event and organization pages can no longer delete rows, because an inline delete skipped this cleanup.
- Django admin: a pending payment can no longer be deleted there. Deleting it left its pending ticket with no payment, so the seat was never released. The admin refuses the delete, for one payment and for a bulk delete.
- Django admin: the event status is read-only on existing events. Four actions (open, close, set to draft, cancel without refunds) need the change permission and change it through the same service as the API, with the same refund guard, waitlist handling and series pass issuance.
- Series passes: a purchase at the same moment as a cancel or un-cancel of a covered event now answers 409 ("The events of this pass changed. Please try again."). Before, the purchase could issue a ticket for a cancelled event or charge a price that did not match the issued tickets. Pass extensions and activations now issue no ticket for an event that was cancelled at the same moment.
- Series passes: when a covered event is added to a pass or un-cancelled, holders now get their ticket also when the background job could not be queued. A sweep every 15 minutes issues the missing tickets for events that have not started. The sweep issues no ticket when the tier or the event is full, or when the holder is blacklisted. Before, these holders had no ticket for that event. A ticket that the organizer cancelled is not issued again.

## [3.1.0] - 2026-11-25

### ⚠️ Upgrade notes: action required after you deploy

**Every instance that uses Stripe, including self-hosted ones, must update its Stripe webhook subscriptions after upgrading to this release.** Revel now listens to two more Stripe events, `refund.failed` and `refund.updated`. Stripe sends an event only when the webhook endpoint subscribes to it, and a deploy does not change that. If you skip this step, Revel does not learn that an automatic refund failed later, so nobody is told to refund the buyer by hand.

1. Upgrade as usual.
2. Preview the change, inside the web container:
   `docker compose exec web python manage.py provision_stripe_webhooks --url https://<your API domain>/api/stripe/webhook --sync --dry-run`
   It lists the event types that each endpoint (platform and Connect) gains. It changes nothing.
3. Run the same command without `--dry-run`. It updates the existing endpoints only: it creates no endpoint and does not change the signing secrets.

Running the command again is harmless.

Alternatively, set `FEATURE_POST_DEPLOY_TASKS=True` before the rollout and run `docker compose exec web python manage.py run_post_deploy` after it (first with `--dry-run`). It runs the same sync once per instance and records the run (`manage.py post_deploy_status`).
These two events now also settle every ticket and membership refund: a pending refund that succeeds later, or a refund that fails later.

**Tags that differ only by case.** Migrations `common` 0024 and 0025 merge these tags and add a case-insensitive unique index. During the deploy, an old instance can create a tag that differs only by case after 0024 has run. Then 0025 fails, and the rollout keeps the old container. Do not run the recovery in that container, because it does not know migration 0024. Run these two commands in a new container:
`docker compose run --rm --no-deps web python manage.py migrate common 0023`
`docker compose run --rm --no-deps web python manage.py migrate`
The second command runs the merge again and installs the index. The old container still runs during these commands, so it can create another case variant in the same short window. If the second command fails again for that reason, run both commands again. Then finish the rollout with `docker rollout -t 120 web`, or with `docker compose up -d web` if the instance does not use docker-rollout. Do not run the deploy script again: the image is already pulled, so it rolls out nothing. A deploy that fails on this migration because of a lock conflict (deadlock) rolls back completely, and the next rollout tries it again. Until the rollout finishes, an old instance can answer 500 when a user adds a new case variant of an existing tag.

### Added
- Operators can register one-time post-deploy tasks. `manage.py run_post_deploy` runs each pending task once per instance, and `manage.py post_deploy_status` lists them. This is off by default behind `FEATURE_POST_DEPLOY_TASKS`. The first task syncs the Stripe webhook event types.

### Changed
- Only the organization owner can blacklist a staff member. A blacklist entry (`POST /organization-admin/{slug}/blacklist`) that matches a current staff member of the organization, by account, email, phone or Telegram, gets 403 for other staff. Entries for other people work as before.
- A blacklisted person cannot be made staff. `POST /organization-admin/{slug}/staff/{user_id}` answers 400 for a person who is on the organization's blacklist.

### Fixed
- File uploads: the upload scan handles files that change or are removed while a scan waits more reliably. A file that the scan flags is removed from every place that shows it, with its derived images.
- Event images: a duplicated or recurring event now also gets the thumbnails of the template's logo and cover art. Replacing or removing the image of one event, or deleting an event, series or organization, no longer removes files that another row still names. A file is removed after the change is saved, and only when no event, series, organization, account, OAuth app or questionnaire file names it. A new or removed logo or cover art in the Django admin (events and series) replaces the derived images.
- Profile pictures: a full account deletion now removes the picture and its derived images from storage. A new or removed picture in the Django admin replaces the derived images. Derived images are no longer kept for a picture that changed while they were made. Two images with the same file name and a different extension no longer share derived images, and a regeneration keeps the derived images that another row still names.
- Django admin: an admin password change (or "disable password sign-in") now ends every session of the account, like a password reset. The user change form saves only the fields, groups and permissions that the admin changed on the page. A value that changed in the database after the page was opened is kept.
- Confirming or reverting an offline payment (`POST /event-admin/{event_id}/tickets/{ticket_id}/confirm-payment` and `.../unconfirm-payment`) answers 409 when the ticket changes while the request runs, for example by a cancellation. A ticket that is already in another status still gets 404, as before.
- A payment that completes after its ticket was cancelled is refunded automatically (the platform fee is kept, as for every refund), and no payment confirmation is sent. Refund rows can have the new source `late_payment`.
- A refund that is processed before its sale's attendee invoice exists now gets its credit note when the invoice is generated, if the invoice (or the skipped invoice record) shows the refunded payment. A skipped invoice gets a skipped credit-note record, and a draft invoice is deleted, as for a refund that comes after the draft. Before, the invoice showed the full amount and no credit note was issued.
- Deleting an account gives back the ticket-tier and series-pass places of its unfinished (pending) checkouts. Issued tickets and passes keep their places.
- When one change frees places in several events, each event now starts its waitlist run, also when the start of the run for one of the events fails.
- Check-in (`POST /event-admin/{event_id}/tickets/{code}/check-in`) reads the ticket status again under a lock before it checks the ticket in. A ticket that is cancelled or checked in by another request while the scan runs now gets the same 400 error as before, and its status stays as the other request set it.
- Deleting an account expires the open Stripe checkout sessions of its unfinished (pending) checkouts, so they can no longer be paid.
- A ticket or series-pass checkout that completes at Stripe after its payment records were removed (for example, with a deleted account) is refunded in full automatically (the platform fee is kept, as for every refund). A repeated Stripe notification does not refund the checkout again. When Stripe cannot complete such a refund, also later, staff get an alert to refund by hand.
- An upload no longer fails when its malware scan cannot be queued, and a new task (every 15 minutes) queues the scan again for files that are still not scanned. A CSV, a Word, Excel or PowerPoint file and an M4A file keep their `.csv`, `.docx`, `.xlsx`, `.pptx` or `.m4a` extension in questionnaire and resource uploads. Before, they were stored as `.txt`, `.zip` or `.mp4`.
- A refund now counts as returned money only when Stripe says it succeeded, for ticket and membership refunds. A pending refund stays pending: the payment is not marked as refunded, the buyer gets no "refunded" email and no credit note is issued until Stripe reports that the refund succeeded. A pending full refund of a membership payment no longer cancels the subscription before the refund succeeds.
- A refund that Stripe fails or cancels, also after Revel recorded it as succeeded, is now marked failed, and the payment shows as not refunded again unless another refund of it succeeded. The staff with `manage_tickets` and the organization owner get a `refund_failed` notification. The log has the ERROR event `ticket_refund_failed` or `membership_refund_failed`. When the buyer already got a "ticket refunded" email, the buyer gets a `ticket_refund_failed` email. Revel does not reverse an issued credit note: staff correct it by hand. A membership subscription that a refund cancelled stays cancelled.
- An active member of an organization who has no live subscription can no longer start a free membership plan, or apply without a plan for another tier. Before, this changed the member's tier. The request is refused with the `already_member` error code (`/apply` answers 409, no application is created, and staff cannot approve such an application). A paid plan, online or offline, at any tier, including the member's own, is still allowed; at the member's own tier it skips the admission checks (invite-only organization, questionnaire, manual approval). Owners and staff with a member row are refused the same way. The join-eligibility answer follows the same rule.
- Eventbrite webhook intake accepts at most `INTEGRATIONS_WEBHOOK_INTAKE_LIMIT_PER_HOUR` deliveries (default 2000) for each connection in each hour. More deliveries are logged and answered without an audit row or a task (a publish or unpublish notification in them is lost). While the shared rate budget is low, only one delivery for each connection waits for it; the 15-minute reconcile restores the other counts.
- A credit note covers only refunds on payments that the attendee invoice (or the skipped invoice record) shows, also when a refund notification from Stripe is repeated. An attendee invoice whose lines carry no `payment_id`, for example one generated before those IDs existed, does not limit credit notes to its payments. A draft attendee invoice is deleted only for a refund on a payment that the draft shows. A draft attendee invoice that the organizer issues while a refund is processed is kept and gets a credit note, and `DELETE /organization-admin/{slug}/attendee-invoices/{invoice_id}` answers 409 for it.
- Deleting an account that still holds tickets or series passes erases the account in place instead of deleting it:
  - Retention: issued tickets (active or checked in) for upcoming events or for events that ended less than 120 days ago are no longer deleted with the account. Every active series pass is kept too.
  - Erasure: the account loses its personal data and can no longer sign in. The kept tickets and passes stay valid, with their payments and refunds. Every other ticket of the account (for example a cancelled ticket, or a ticket for an event that ended 120 days ago or more) is deleted with its payments, as before.
  - Kept data: organizers keep the holder email and the holder name that they already saw on the kept tickets and passes, and payments of kept tickets keep their billing details for the same period.
  - API: staff views show the holder as erased (`StaffViewUserSchema.erased`), and the series-pass holder list gains `erased`, `holder_name` and `holder_email`.
  - Email: cancellation, refund and refund-failure emails go to the kept holder email, and no email is sent to the placeholder address of an erased account.
  - Deletion failure: if a self-service deletion fails for good, the account is active again, and an admin deletion that fails leaves it inactive. A self-service deletion that cannot be queued, or whose background run is lost, stays pending, and a new task (every 15 minutes) queues it again when it is older than 24 hours. A queued self-service run checks the account again before each step: when the account is active again or a newer run exists, it skips the steps that are still to come. Admin and ban runs are not checked this way.
  - Data export: a new daily task deletes data-export files that no export record names and that are older than 7 days (a file can lose its record when the export worker stops before it finishes). Each export file now has its own name, so a download link to an earlier export never opens a later one.
  - Pending deletion: an emailed link or a social login does not reactivate an account while its deletion is pending. A checkout for the account is refused, and a queued data export is skipped.
  - Admin: superusers can fully delete an erased account, and the admin change form and password change refuse an edit of an erased account.
- Deleting an event, a ticket tier or an event series ends the unfinished (pending) checkouts that the delete removes: their open Stripe Checkout sessions are expired, so they can no longer be paid. Deleting a ticket tier or an event series also gives back the discount code uses of those checkouts, as deleting an event already did.
- A cancelled event no longer stops the sale of a series pass that covers it. The pass price drops by one pro-rata discount step for each cancelled event, as for an event that has started, and the buyer gets no ticket for it. If the organizer un-cancels the event, pass holders without a ticket for it get one. A draft event still stops the sale.
- When a verified email links a person to member-register entries, the person now gets one notification per organization where the link gives an active membership (new type `member_record_linked`; in-app, email and Telegram, per their preferences). It replaces `membership_granted` on this path and links to the organization page. Links that touch only ended or temporary entries send nothing to the person.
- Tags are now matched regardless of letter case when they are added, removed and used as a filter (`?tags=`). The `?tags=` filter also ignores a leading `#` and surrounding spaces. Existing tags that differ only by case (for example `Fun` and `fun`) are merged into the most used one (ties: the oldest), with their assignments, and the database no longer accepts two tags that differ only by case.
- A failure in one step after a ticket change (attendee visibility, ticket notifications, waitlist update) no longer stops the steps after it, for example the start of the waitlist run. The hourly offer expiry starts the next batch for each event, also when the start fails for one event. Each offer in a waitlist batch gets its notification, also when the notification for another offer fails.
- A member-register invitation email that fails to send is retried with backoff. When all retries fail, staff can resend the invitation at once instead of waiting for the one-hour interval.

## [3.0.0] - 2026-11-20

### ⚠️ Upgrade notes: action required after you deploy

**Every instance, including self-hosted ones, must run one command after upgrading to this release.** If you skip it, some guest tickets bought during the upgrade keep a wrong `unconfirmed_guest` value.

1. Upgrade as usual (`./deploy.sh update`, or your own rolling deploy). Migration `events` 0152 flags the existing tickets automatically.
2. Write down the **cutoff**: the time, in UTC, when the last container that ran the previous version stopped. With `./deploy.sh update` this is when the old `web` container was replaced; in a rolling deploy it is when the rollout finished.
3. Preview the change, inside the web container:
   `docker compose exec web python manage.py backfill_unconfirmed_guest --before <cutoff, ISO 8601 with offset, e.g. 2026-11-21T09:30:00+00:00> --dry-run`
   It prints a count only. With `./deploy.sh update` the count is normally 0, because the old and new `web` containers never run at the same time.
4. Run the same command without `--dry-run`.

Always use that same cutoff. Running the command again with it is harmless; running it with a later time, for example "now", can flag tickets whose guest did confirm by email. If you reach this release in a multi-version upgrade, the cutoff is when the last container older than this release stopped.

Superuser accounts get a verified email address during the upgrade (migration `accounts` 0038), and new superusers get one when they are created, so operators can keep signing in. No action is needed.

Optional: finish the upgrade, including stopping the old Celery containers, before 05:00 UTC. If the upgrade finishes later that day, the subscriptions that end three days later get one extra renewal reminder.

### Added
- **Calendar-aligned membership plans**: a plan can now bill on calendar boundaries (the 1st of each month, or the 1st of a chosen month each year, at 00:00 UTC) instead of a fixed duration after the member joins.
  - New plan fields `period_alignment`, `calendar_start_month` and `first_period_pricing`; alignment and start month are set at creation and cannot be changed, and the billing period of a calendar plan is locked.
  - The first, partial period is either prorated by the time remaining (rounded to the currency's smallest unit, so whole units for yen) or charged in full; plan responses show the first period's end and price as if a member joined now.
  - Online (Stripe) calendar plans anchor Checkout and revival on the next boundary, so a member joining mid-period pays a prorated first charge and the full price on each boundary.
    - Online plans can only prorate the first period (no trials, no one-off line items), and renewal reminders and price-migration notices quote the full price rather than the prorated first charge.
    - A first period that Stripe could not charge, or that would be under an hour long at the session's latest possible completion time (its expiry), is free: billing starts at the boundary and the quoted first-period price is zero.
    - The next full charge is stated before payment, on the Stripe Checkout page and in the revival notice.
    - Renewal reminders now also reach periods that end sooner than three days out, such as a short first period, once per period.
  - An online subscription can only change plan within its own calendar: rolling to rolling, or calendar to calendar with the same period and start month. Any other switch is refused with a message to cancel and subscribe to the other plan.
  - Plan responses gain `period_alignment`, `calendar_start_month` and `first_period_pricing`, plus the first period's end and price on the staff and public plan views; the plan shown on a member's own subscription omits the join-now values.
  - Membership request responses show the requested plan's alignment and start month.
- Staff now invite an existing account to become a member instead of adding it directly. `POST /organization-admin/{slug}/member-invitations` (`user_id`, `tier_id`) sends the account a personal invitation link (new `membership_invitation_received` notification). The account becomes a member at that tier only by accepting it through the usual `/organizations/claim-invitation/{token}`. Only accounts with a verified email can be invited. The invitation is valid for 14 days, nobody else can accept it, and inviting the same account again renews it (the account is notified again at most once a day). Staff list pending invitations with `GET …/member-invitations` and withdraw a pending one with `DELETE …/member-invitations/{id}`; an invitation stops being pending once it is accepted, expires, or the account becomes a member another way. Pending invitations are not listed with the organization's shareable invitation links. The account lookup returns `pending_invitation_id`.

### Changed
- Member register invitations to one address can be resent once per hour. Eventbrite webhook deliveries now wait while the shared rate budget is low. Small consistency fixes in the Telegram bot and event links.
- After five wrong two-factor codes in a row, verification is paused for 15 minutes for that account. The pause covers sign-in (`POST /auth/token/pair/otp`) and turning 2FA on or off (`POST /otp/verify`, `POST /otp/disable`), and all three share one counter. While paused even a correct code is refused, with `429`, code `totp_locked` and a `Retry-After` header (seconds). A correct code before the fifth wrong one resets the counter. The account owner gets one email when the pause starts. The password step (`POST /auth/token/pair`) is unchanged.
- A ticket counts as a connection to the organization when its holder acted for it: an active or checked-in ticket, or a pending one (for example an offline payment awaiting confirmation) from an account's own checkout. A ticket from a paid guest checkout, which never confirmed its email, confers nothing, and is now recorded as such on the ticket (`unconfirmed_guest`); it keeps conferring nothing if the guest later registers. Tickets issued before this change to a guest account that has not registered since are marked the same way when they have a payment record. A guest's confirmed ticket (free, offline, at the door, or a zero-total cart confirmed by email) counts, active or pending, and day-membership records from unconfirmed guest tickets no longer count.
- Organization resource files are now limited to documents, images, audio, video and archives up to 25 MB and are scanned like other uploads. Uploaded files are stored under a random name with an extension taken from the detected file type; a resource uploaded without a name takes the original file name as its name.
- Series pass purchases follow the same per-event rules and capacity as ticket purchases for every upcoming covered event (owners and staff are exempt from the event rules). A pass that cannot be granted for every covered event is refused as a whole. When a pending pass is backfilled or a pass is extended to new events, the holder is added only to the events where the rules and the capacity allow it.
- Signing in with a password now requires a verified email address. Until the address is verified, a correct password is answered with a 403 and the code `email_not_verified` (also at the 2FA step), and existing sessions of such accounts can no longer be refreshed. Third-party app tokens (OAuth) and the Telegram bot are refused for them too. The frontend shows a message and offers to resend the verification email.
- Signing up again with an unverified address sends a new verification link. After the address is verified, an account that was signed up for more than once starts fresh: the owner sets a password and sets up 2FA and Telegram again. A password reset on an account with an unverified email verifies the address, and 2FA and Telegram must be set up again. The verification email has a link to delete an account that the recipient did not create.
- Referral invitations are enrolled once the invitee's email address is verified.
- Adding a staff member (`POST /organization-admin/{slug}/staff/{user_id}`) and creating a subscription for someone (`POST /organization-admin/{slug}/subscriptions`) now require the account to already have a connection to the organization: a membership in any status, a membership application, a member-register entry, a staff role, or ownership. Otherwise the answer is a 400 with `code: "invitation_required"`.
- Creating an RSVP on someone's behalf (`POST /event-admin/{event_id}/rsvps`), a box-office sale to an account (`POST /event-admin/{event_id}/seating/sell` with `user_id`) and writing a private note about someone now require the account to be known to the organization through its own acts: the connections above, or their own ticket, RSVP, series pass, waitlist entry, invitation request or questionnaire submission. Box-office tickets, RSVPs recorded by staff and event invitations do not count. Otherwise the answer is a 400 with `code: "invitation_required"` (404 for notes, as before).
- A box-office sale by `email` attaches the ticket to a registered account only when that account's email is verified. An address that belongs to a registered account whose email is not verified is refused with a 400 and `code: "guest_account_exists"`; unknown addresses still get a guest account. The ticket name defaults to the name typed at the sale, else the account's own name if it is known to the organization, else the email.
- **Staff views of people with no connection to the organization**: admin views of tickets (list, detail, check-in, box-office sale, reseat), RSVPs and event invitations return the holder as `user` with a `known` flag.
  - "No connection" means the person is not the organization's owner, staff or a member, and has not acted toward it themselves.
  - For such a person, `user` carries only the email and the name staff typed; phone, names, pronouns, bio and picture are `null`.
  - The attendee export and staff notifications about their tickets use the ticket name and email.
  - The staff view of the attendee list, the dietary summary and the pronoun distribution leave them out.
  - A day membership from a box-office ticket records the ticket name in the member register, and the default invitation message greets them by email.
  - Adding a staff member and creating a subscription do not count a day membership from a box-office ticket, or a register entry linked by a staff merge, as a connection.
  - Ticket, RSVP and invitation searches do not match the account's own names; email, ticket name and invitation message still match.
  - Frontend: run `pnpm generate:api` and handle the nullable fields.
- The default invitation message of a claimed invitation link greets the account by name only when it is known to the organization (it is the owner, staff or a member, or it has acted toward the organization itself), else by email. In the known-holder check (masking and staff actions on an account, not staff add or subscription create), a day membership counts as a connection only while its ticket is attending.
- Removing a blacklist entry that is not linked to an account now also restores access (banned rows become cancelled) for the members it matched, unless another entry still covers them. A ban also revokes the person's upcoming day memberships. Register note flags and reads follow the same rule: a known holder's account note wins, otherwise the entry's own note shows. A check-in response no longer masks a holder whose own pending ticket the check-in made attending.
- Blacklist entries made for an account that has no other connection to the organization keep only the email and the names staff typed, and `user_display_name` shows only those names. Blacklisting someone who isn't a member no longer creates a membership row (an existing member is still marked banned). Their upcoming day memberships are revoked and new ones are not granted, and they no longer receive new-event notifications as followers. Active, checked-in and pending tickets count as a connection unless a guest bought them without confirming their email (see the guest-provenance entry). Creating an RSVP on someone's behalf or a box-office sale by `user_id` for a deactivated account is now a 404. Merging a note-bearing register entry into an account that has no other connection to the organization leaves the note on the merged entry.

### Fixed
- The password-reset links in the two-factor pause email and the email-change notice now open the frontend's password-reset page.
- Claiming an event invitation link as someone who is already invited now applies the waivers and ticket tiers the link grants (a waiver is never turned off). A claim that grants something counts toward the link's use limit; a claim that grants nothing changes nothing and returns the event with status 200. When a link is expired, or is used up and the claim would grant something, `POST /events/claim-invitation/{token}` returns 400 and names the reason.
- Zero-total guest checkouts on an online tier are confirmed by email, like free guest checkouts. The API response keeps its shape (`message` set, no tickets, `requires_payment` false).
- Simultaneous cancellations, refunds and payment confirmations of the same ticket no longer fail.
- Discount code uses of checkouts that are cancelled or expire are given back.
  - Only unfinished checkouts give their use back; a confirmed ticket that is cancelled or refunded later keeps it.
- **Billing period of a plan with members can no longer change**: changing a subscription plan's period (for example monthly to yearly) is now refused with a 400 while the plan has pending, active, paused or past-due subscriptions, or members with a downgrade scheduled into it.
  - Archive the plan and create a new one instead, as for currency changes.
  - A period-count edit on a lifetime plan is still allowed, since it changes nothing.
  - "Migrate subscribers" now refuses to move an online subscriber to a price with a different billing period and reports them as failed.
- **Plan currency and period guard now applies on every save path**: changing a plan's currency or billing period while it has live subscribers is refused in the admin and on history revert as well as through the API. Plan edits and new subscriptions on the same plan stay consistent. Shell edits of a plan must run inside `transaction.atomic()`.
  - Subscription admin no longer lets staff change the plan or organization of an existing subscription.

### Removed
- **Breaking:** `POST /organization-admin/{slug}/members/{user_id}` is removed; use the member invitation route. The frontend must regenerate its API client.

## [2.38.2] - 2026-11-17

### Changed
- City index cleanup (one `geo` migration): dropped two redundant indexes on `geo_city`, and the `population` index now matches the default largest-first ordering, so unfiltered city pages no longer sort the whole table.
- Nearest-city resolution during platform event imports now uses the spatial index instead of scanning every city.

### Fixed
- The Stripe session-total-mismatch metric (`revel_stripe_session_total_mismatch_total`) is now exported at 0 for every `call_site` from startup; previously the series only appeared on its first breach, so the critical alert could never fire for it.

## [2.38.1] - 2026-11-17

### Fixed
- **Structured billing address counts for online sales**: an organization that filled in only the structured billing address (street, postal code, city, country) could not create online ticket tiers or subscription plans, because the check still required the old free-text address. Either address now satisfies it. The monthly platform-fee invoice and the revenue/VAT report print the structured address when the free-text one is empty, instead of leaving it blank.
- **Documentation brought up to date**: the developer, operator and self-hosting docs were checked against the code shipped since v2.20.0. Wrong or outdated pages were corrected, new pages cover authentication and sessions and the member register, the self-hosting guide now lists the missing environment variables (Turnstile, key rotation, token lifetimes, admin alerts, Stripe, proxies), and every ADR is in the docs navigation.
- `.env.example` no longer lists `APPLE_TEAM_IDENTIFIER`, which nothing reads.

## [2.38.0] - 2026-11-17

### Added
- **Offline-paid memberships**: plans paid by bank transfer or cash can now be joined in the app. Must deploy together with the matching frontend release.
  - With membership approval off, people join directly after any questionnaire. With approval on, they apply and staff approve.
  - Either way they become a member with the new status `awaiting_payment` and a pending subscription. The status grants no member benefits (no event access, members-only visibility, discounts, member card, check-in or permissions).
  - The first recorded payment activates them at the plan's tier.
  - Joins that stay unpaid for 30 days are cancelled by a new daily task (`events.expire_unpaid_offline_subscriptions`, 04:45 UTC). The person is told their request lapsed.
- **Payment instructions**: plans have an optional Markdown `payment_instructions` field, and organizations have a default `membership_payment_instructions` that plans fall back to. They are shown only to the person while their subscription awaits payment (and to members on offline plans, so they know how to renew), never on public plan cards.
- New notifications:
  - `MEMBERSHIP_PAYMENT_REQUESTED` tells the person how to pay. It is always sent immediately and can't be turned off.
  - `MEMBERSHIP_OFFLINE_JOINED` alerts staff with subscription permissions when someone joins an offline plan without an application.
- API additions:
  - `payment_instructions` and `payment_due_by` on the member's subscription.
  - `payment_due_by` on the admin subscription list.
  - `plan` and `subscription_status` on membership applications.
  - `plan` on admin membership requests.
  - A `payment_method` filter on the admin subscription list.
  - A machine-readable 409 body (`detail`, `reason_code`, `next_step`) on `POST /me/organizations/{slug}/apply`.
- Members can withdraw an unpaid offline request themselves by cancelling the subscription, and can join again later.

### Changed
- `POST /me/organizations/{slug}/apply` returns 200 with the existing application while an offline payment is awaited, instead of creating a new request.
- Approving a paid online membership application now notifies the applicant.
- Membership request notifications to staff now include the tier and plan.
- Payment instructions in emails render as Markdown.
- The questionnaire result email for membership questionnaires links back to the membership page.
- Offline renewal reminders include the payment instructions.
- Cancelling an unpaid request sends a "request cancelled" notice instead of "access ends", and banned people are never invited to rejoin.
- Staff can no longer pause or manually activate a member who is awaiting their first payment; recording the payment activates them. Cancelling or banning still works and closes the unpaid request.
- Voiding a member's only payment moves them back to awaiting payment.
- A never-paid offline subscription can't be paused.
- In-app and Telegram notification texts are now fully translated in all supported languages. The translation tooling now extracts `.md` notification templates.

### Fixed
- Approving an application for an offline-paid plan no longer leaves the person without a membership or subscription.
- Staff-created offline subscriptions no longer make the person an active member before any payment.

## [2.37.0] - 2026-11-16

### Added
- **Daily admin recap**: every day at 09:00 (Europe/Vienna) the platform admin gets a summary of the previous day on Pushover and the admin Discord webhook.
  - Covers registered users and guest users created, organizations created (with names), events, tickets and RSVPs created, ticket and membership payments collected, and platform fees.
  - Fees are reported net, VAT to set aside, and gross, per currency.
  - Each channel is delivered and retried independently; permanent (4xx) failures are not retried. Messages are capped at 1024 characters.
  - Scheduled through a `django_celery_beat` row (`events.tasks.send_daily_admin_recap`), so it can be disabled from the admin.
- **Platform revenue on the admin dashboard**: a "Platform revenue" section with Today, This week, This month and MRR cards.
  - Each card shows platform fees net, VAT to set aside and gross, per currency. Payments without a VAT breakdown are counted as net and flagged.
  - A fee counts once its payment was collected (succeeded or later refunded, since the platform fee is kept on refund).
  - MRR is the latest collected membership fee of each active or past-due subscription, normalised to 30 days.
- `SiteSettings.notify_guest_user_joined` (default off) to control admin notifications for new guest users separately from registered signups.

### Changed
- Admin "new user" notifications (`SiteSettings.notify_user_joined`) now cover registered users only, including guests who convert to a full account. Guest-user notifications are off by default and are Pushover-only.
- The VAT preview now caps each item at 50 tickets, the same limit as a checkout cart group (it previously allowed up to 1000).
- gunicorn 27 rejects requests whose `Transfer-Encoding` does not end in `chunked` (for example `identity`) with a 400.

### Removed
- The four deprecated single-tier checkout endpoints: `POST /events/{event_id}/tickets/{tier_id}/checkout`, `.../checkout/pwyc`, `.../checkout/public` and `.../checkout/pwyc/public`. They had no remaining callers. Use the cart endpoints instead: `POST /events/{event_id}/checkout` (authenticated) and `POST /events/{event_id}/checkout/public` (guest). Their payload schemas are gone from the OpenAPI document too.

### Security
- Guest RSVP (`POST /events/{event_id}/rsvp/{answer}/public`) and guest checkout (`POST /events/{event_id}/checkout/public`) now require a valid Cloudflare Turnstile token (`turnstile_token`) when bot protection is configured, closing a way to create accounts without passing the registration bot check. Requires frontend v2.38.0 or later.
- Dependency updates for published advisories: Django 5.2.19, gunicorn 27.0.1, httplib2 0.32.1 (no longer trusts the eMudhra cross-sign root) and truststore 0.10.5.

## [2.36.3] - 2026-11-15

### Changed
- Default API rate limits raised: anonymous requests from 60 to 150 per minute per IP, authenticated requests from 100 to 200 per minute per user. One page load makes several API calls and visitors on a shared IP (venue Wi-Fi, mobile carrier) share one anonymous allowance, so ordinary browsing was being refused with 429. Stricter per-endpoint limits (registration, login, exports, announcements, OAuth) are unchanged.
- TOTP enable and disable (`/otp/verify`, `/otp/disable`) have their own limit, kept at 100 per minute per user, so the higher default does not loosen it.

## [2.36.2] - 2026-11-14

### Changed
- Email-change confirmation refusals return a machine-readable error code: 400 with `code: "email_taken"` or `code: "email_change_superseded"` (`EmailChangeErrorSchema`), so clients no longer match the translated message.
- Signing in through an OIDC provider into an existing account whose email was never verified now starts that account with fresh credentials: no usable password (set one through password reset), 2FA turned off, existing sessions, app authorizations and Telegram link removed.
- Access tokens issued before a user's last credential reset (password reset, or the OIDC case above) are now refused, rather than staying valid until they expire.
- Email-change confirmation re-checks for a credential reset under the user row lock before switching the address.

### Security
- Dependency updates for published CVEs: `soupsieve` 4.1 (CVE-2026-126190, CVE-2026-126189), `tornado` 6.6.1 (CVE-2026-126347), `dnspython` 2.9.2 (CVE-2026-128089) and `opentelemetry-api` 1.45.2 (CVE-2026-126360).

## [2.36.1] - 2026-11-11

### Changed
- **Emailed link tokens return a machine-readable error code**: an invalid or expired link (email verification, password reset, email-change confirmation, account deletion, organization contact-email verification, unsubscribe and one-click unsubscribe) now returns 400 with `code: "invalid_token"` or `code: "token_expired"` (`LinkTokenErrorSchema`), so clients no longer match the translated message.

### Security
- Invalid link-token errors no longer include the token decoder's internal error text; the response says only "Invalid token." and the details stay in the server log.

## [2.36.0] - 2026-11-08

### Added
- **Member register** (#1318, #1319): each organization gets a legal register of membership periods (`MembershipRecord`), kept even when a member deletes their Revel account. The link to the account is cleared and the name snapshot stays.
  - Joins, cancellations, bans, tier changes and removals are recorded automatically, with their source and any questionnaire acceptance. A pause without a tier change keeps the member's open entry as it is, so pauses don't appear in the register. Existing memberships are backfilled on migration with `source=backfill`; their dates are approximate.
  - Organization admin API under `/organization-admin/{slug}/member-register`:
    - list with filters (kind, tier, open/closed, ended, has account, a person's own periods via `user_id`, member on a calendar day in the organization's timezone, name/email search). Organization responses include that resolved `timezone`. Entries absorbed by a merge are hidden unless `include_merged=true`; `merged_into=<entry>` lists the entries merged into one survivor;
    - each entry shows whether it is current (`is_current`) and whether it has a note (`has_note`). For entries linked to an account it also shows the membership status (`member_status`) and a subscription summary (status, plan, period end, cancel at period end);
    - add manual entries for people without an account, edit, end, and delete (owner only);
    - xlsx export, optionally of the members on a given day. Merged entries are left out unless `include_merged` is set; an export of a given day never includes them.
  - `GET /organization-admin/{slug}/members/{user_id}` returns one member's access row in any status, with the same permissions as the member list.
  - `GET /organization-admin/{slug}/users/lookup?email=` finds an account by its exact, verified email, so staff can add an existing user as a member. It's rate limited (30 per hour) and needs a logged-in session with the members permission. A match returns the account; every miss (no account, unverified email, guest or inactive account) returns the same `user_not_found`, so a miss doesn't reveal which of these applies.
  - Linking entries to accounts:
    - invitation links, sent singly or in bulk, for open standard entries; any account can claim one. Each entry reports whether it can be invited (`can_invite`, `invite_blocked_reason`), and a refused claim returns a `code` (`already_member`, `not_started`);
    - automatic linking on a verified, exact email match, with a staff alert (`STAFF_MEMBER_RECORD_AUTO_LINKED`);
    - register matches on membership applications, with approve-and-link. When an approval is refused, the 400 carries a `code` and says whether `force` can override it (`forceable`);
    - a possible-duplicates view, merge and unlink.

    Entries record how and when they were linked (`linked_via`, `linked_at`).
  - A user's own register entries are included in their data export. The account-deletion email notes that organizations keep their own membership records.
- **Private organizer notes** (#1314): staff with `manage_members` can keep one private note per member or attendee (`GET|PUT|DELETE /organization-admin/{slug}/users/{user_id}/note`). The note shows the editor's name (`updated_by_name`).
  - Register entries without an account can carry a note too (`/organization-admin/{slug}/member-register/{record_id}/note`); for an entry linked to an account, this route edits that person's note.
  - When an entry is linked to an account, its note moves to that person. If the person already has a note, the entry's text is appended under a dated separator; anything beyond the 5000-character limit is cut, with a marker. If the person's note already leaves no room, the entry's note is dropped, so copy it first if it matters.
  - Door staff (`check_in_attendees`) see the note in ticket, series-pass and member-card check-in responses and in member verification. They also see it on the single-ticket admin view (`GET /event-admin/{event_id}/tickets/{ticket_id}`), so it shows before they confirm the check-in.
  - Notes never appear on member- or attendee-facing responses, exports or notifications, and OAuth app tokens can't read them.
- **Ticket tiers not purchasable by members** (#1316): a tier can be `purchasable_by=non_members`, optionally narrowed with `excluded_membership_tiers` ("everyone except members of these tiers"). Excluded members still see the tier, but checkout refuses with the `choose_another_tier` next step. Series passes accept `non_members` too.
- Admin ticket list and detail include the day-membership record each ticket produced (`membership_record`), or `null` if it produced none
- The admin membership-tier list accepts a `kind` filter (`standard` / `temporary`)
- **Django admin organizer activity**: the admin dashboard shows the manually created events per week, grouped by organization. Organization and event admin lists are ordered by newest first and show city, created date and View-on-Revel links. Dashboard event totals no longer count series templates.
- **Day memberships granted by tickets** (#1320, #1321): a valid ticket (ACTIVE, or checked in straight from PENDING) of a tier with `grants_membership_tier` creates a temporary membership-register record for the holder. It covers the event's window and stores the admission questionnaire acceptance that satisfied the event or series gate. It is granted on every issuance path: checkout, free, offline confirm, Stripe, door check-in, box office sales and comps, and series-pass purchase/confirm/materialize/backfill (one record per pass ticket, for its own event).
  - Cancelling or unconfirming the ticket revokes the record while the event hasn't started and the person isn't checked in; a later re-confirm reopens the same record. Banning a person, or deleting an event that hasn't started, revokes upcoming day records. Changing an event's dates before it ends moves its day records.
  - Day members get no platform privileges: they count as non-members everywhere.
  - Ticket check-in and member-card scan responses include a read-only `membership` block (standard tier, or day member with `valid_until`)
- **Temporary (day-membership) tiers** (#1320): a membership tier can be created as `temporary`. Temporary tiers can't be held by members, applied for, given subscription plans, granted by organization tokens, or used for ticket-tier restrictions, poll tiers or announcement targets. A ticket tier can name one in `grants_membership_tier_id`. Such a ticket tier can't be purchasable by members only, must allow one ticket per person, and is not synced to external listing platforms.
- **Series pass quote shows the questionnaire requirement** (#1323): for signed-in buyers, the pass quote lists the series admission questionnaires still to answer and the event to answer them through, so the questionnaire step can be shown before checkout
- **Edit and void manual membership payments** (#1366): `PATCH /organization-admin/{slug}/payments/{payment_id}` corrects the amount, status, date or notes of a hand-recorded payment on an offline plan, and `POST .../payments/{payment_id}/void` (optional `notes`) voids one entered by mistake.
  - Status and date changes, and voids, apply only to the subscription's latest payment; the payment's period and the subscription's current period and status are recalculated, with no notifications sent.
  - Voided payments stay in the ledger for the audit trail but never count as revenue. Staff payment lists hide them unless `include_voided=true`; members never see them.
  - Refusals return 409 with a `code`: `payment_online`, `payment_refunded`, `payment_voided`, `payment_not_latest`, `subscription_terminal`. Payment responses include `can_edit` and `can_void`. Invalid input returns 400 without a `code`: an `occurred_at` in the future, or a change that would leave an already-lapsed billing period.
  - The membership payment status enum is now its own OpenAPI component, `MembershipPaymentStatus` (it gained `voided`).
- **Backdated first payment** (#1366): creating a subscription accepts `initial_payment_occurred_at`, so a payment made before the subscription was entered anchors its period. It is refused (400) if it lies in the future or its billing period has already ended, e.g. a monthly payment from two months ago.
- **Register filter for an exact instant** (#1365): the register list accepts `active_at` (a timezone-aware datetime), which returns only the entries covering that moment. `active_on` covers the whole calendar day. Sending both returns 400.
- **Staff can change a subscription's plan** (#1367): `POST /organization-admin/{slug}/subscriptions/{sub_id}/change-plan` (`{plan_id}`) moves an offline or free subscription onto another plan of the organization. The switch is immediate, the member's tier follows the new plan, and no notification is sent. Online subscriptions are refused (`plan_change_online`): members change those themselves. Refusals return 409 with a `code`; a plan that is sold out returns 400 without one.
- Adding someone who is already a member (`POST /organization-admin/{slug}/members/{user_id}`) returns its 400 with `code: "already_member"` (#1363), so clients can tell it apart from other errors. The message is unchanged.

### Upgrade notes
- Production and demo upgrade normally: the release's migrations (`events` 0139–0142, `polls` 0003, `common` 0020, `notifications` 0038–0039) apply in a rolling deploy.
- The unreleased `events` migrations were squashed into `0140_membershiprecord` before this release. A dev or beta database that applied the old, unsquashed chain must have reached `0147_register_entry_notes` before upgrading (otherwise columns are missing, since the regenerated `0140` counts as applied); bring it to `0147` on the previous code first, or reset it. After upgrading, `manage.py migrate events --prune` removes the stale `0142`–`0147` rows.

### Changed
- **A member's tier follows their subscription plan** (#1367): changing or clearing a member's tier while they have a live subscription now returns 409 `tier_follows_subscription`, since the subscription would revert it and keep billing the old plan. Change the plan instead. Staff member responses include `tier_locked_by_subscription` and `subscription_id`.
- **Merging register entries keeps the survivor's start date** (#1365): merging an open entry without an account no longer moves the surviving entry's `valid_from` back to the absorbed entry's start, which could make two periods overlap. The absorbed entry keeps its own dates and stays visible as merged.
- **External listings only carry public tiers** (#1332): tiers that aren't `public` are no longer listed on external platforms such as Eventbrite, because the platform can't enforce member, invitee or non-member rules.
  - Organizers see why a tier wasn't listed: `tier_purchase_restricted`, `tier_grants_membership` for day-membership tiers, or `tier_members_only`.
  - A tier that was already listed and becomes restricted is removed from the platform if nothing sold there; otherwise it is hidden.
- **Series-pass tier links follow purchase rules** (#1332): a pass can no longer link a tier whose purchase rule is stricter than the pass's own. Examples: a public pass linking a members-only or non-members tier, or a tier restricted to membership tiers. This is checked when a link is created, when it moves to another tier or pass, and when the pass's rule changes. Existing links are left as they are. Making an already linked tier's own rule stricter is not checked yet (#1341).
- **Series passes can cover questionnaire-gated events** (#1320): passes can be created on, or extended to, series and events with admission questionnaires. A pass purchase now also requires the admission questionnaires of each upcoming covered event (an event's `per_event` questionnaire needs a submission for that event). The quote lists them all, and so does the checkout's 400 eligibility response (`questionnaire_events`, giving the event to answer each one through). Existing pass holders still receive tickets for events added later, without answering those events' questionnaires
- **Fewer queries when buying a series pass** (#1327): the series questionnaire check no longer loads the full event eligibility data
- **Membership access checks share one set of predicates**: visibility and eligibility rules for membership status now live in one module, and a guard test fails when new code writes an inline membership status filter
- **Fewer queries in event eligibility checks**: one fewer database query per eligibility check
- **Attendance now consistently means an ACTIVE or checked-in ticket**: checked-in attendees stay on the attendee list (including the staff view), in the dietary summary and in event-update notifications, and keep attendee-only visibility
  - PENDING ticket holders (e.g. an unconfirmed bank transfer) no longer appear on attendee lists or see attendee-only info (address, cancellation reason, attendee-only resources and polls) until their ticket is active; they still see their event and receive its updates

### Fixed
- **Transactional emails now arrive in the recipient's language** (#1372). Background workers had no language set, so these emails went out in English even though their templates are translated:
  - account emails: verification, password reset, email change (including the message to the new address) and deletion;
  - verification reminders and the deactivation notice;
  - data-export emails, the referral payout statement and the malware notice;
  - the notification digest, whose group headers are now translated too;
  - event-update notifications, which were built in the editor's language;
  - pending event invitations.
- **Translations** (#1370):
  - "Voided" no longer shares its German, French and Italian label with "Cancelled".
  - The ticket purchase-rule labels in the "can be purchased by" message are now translated.
  - All five languages use gender-inclusive wording, with no typographic gender marks, which screen readers read badly.
  - Portuguese strings are consistently European Portuguese.
  - The German, French and Italian email sign-off has its line break back.
- Plain-text email parts no longer show HTML entities in names (for example `Rock &amp; Roll` or `O&#x27;Brien`). This covers notification, account, invoice and digest emails; HTML parts still escape.
- **Series pass purchase enforces admission questionnaires** (#1321): buying a series pass now requires completing the series' admission questionnaires. This affects series where an admission questionnaire was attached after the pass was created (the coverage gate already blocked the rest). Buyers answer once for the whole pass, regardless of `per_event`, and an event invitation does not waive it. Members exempt from a questionnaire stay exempt.
- **Paused members see members-only tiers consistently**: the eligible-tiers listing now shows members-only-visible ticket tiers to paused members, matching checkout. A paused member can buy such a tier only if it is purchasable by non-members (e.g. public); they still cannot buy member-only or membership-tier-restricted tiers
- **Dashboard "member" filters skip inactive memberships**: the organization, event and series filters no longer list organizations, events or series where the membership is cancelled or banned
- **Series-pass tickets now update attendee counts right away**: free series-pass purchases, tickets granted when an online pass activates, and tickets added to existing holders when an event joins the series now refresh the event's attendee count, "full" status and attendee visibility immediately, instead of waiting for an unrelated ticket or RSVP change

### Security
- A voided membership payment can no longer be refunded (#1368). Refunding one now returns 409 `payment_voided`. Before, the voided row became REFUNDED and showed up in the revenue report as money that was never collected.
- **Server-side logout**: new `POST /api/auth/logout` (`{refresh}`). It revokes the presented refresh token and every token rotated from the same login, so an older copy can't sign the session back in. Other devices stay signed in.
- **Revocation now reaches refreshed sessions**: refresh tokens issued by rotation are recorded, so a password reset, email change, global ban or tenant-domain revoke now ends sessions that had already refreshed (before, these sessions escaped revocation)
- **Refresh-token reuse grace** (`REFRESH_TOKEN_REUSE_GRACE_SECONDS`, default 30, 0 = strict): a refresh token presented again within the grace window after its own rotation gets one fresh pair, so reloading a page during a token refresh no longer signs the user out.
  - It applies only to tokens blacklisted by rotation, and only while the login's session is still alive. After a logout, reset, ban or revoke, nothing can be revived.
  - A second reuse within the window is rejected. If the cache is unavailable, the grace is refused and the old token can't be reused.
- `oauthlib` upgraded to 4.0.1 (CVE-2026-49272), used by the OAuth provider and Google sign-in

## [2.35.0] - 2026-11-05

### Added
- **arm64 images**: `ghcr.io/letsrevel/revel` is now published as a multi-arch image (`linux/amd64` + `linux/arm64`), built natively on both architectures; `docker pull` picks the host's platform automatically
- Admin "Send System Announcement" form gains an **Organization owners only** option that sends the announcement only to users who own at least one organization (guest-account owners also need "Include guest users")

### Fixed
- **Membership questionnaire retakes**: an empty "can retake after" now means "no cooldown" for membership questionnaires, the same as for event questionnaires, so `max_attempts` alone limits retakes
  - Previously a rejected applicant could never retake a membership questionnaire that had no cooldown set, even after the organizers raised `max_attempts`
  - The `membership_questionnaire_failed` reason code stays in the API schema but is no longer returned
  - A data migration sets `max_attempts` to 1 on existing membership questionnaires that had no cooldown and unlimited attempts, so they stay one-shot; raise `max_attempts` to allow retakes
  - Re-applying with a newer questionnaire submission now replaces the one recorded on a pending application

## [2.34.0] - 2026-11-04

### Added
- **Pending membership states on members-only events**: when the user has no membership but is already waiting on the organizers, event eligibility shows a waiting state instead of `become_member`.
  - `wait_for_membership_approval` (reason `membership_application_pending`): a pending membership application is awaiting staff approval
  - `wait_for_membership_questionnaire_evaluation` (reason `membership_questionnaire_pending_review`): the membership questionnaire for the applied-to (or would-be) tier is awaiting review
  - Both states follow the organization's membership-eligibility verdict, so the event page always agrees with the membership page. Applications that still need a questionnaire submission, rejected applications, and questionnaires no tier uses still get `become_member`
  - The Telegram bot shows a non-actionable "pending" status button for both states

## [2.33.0] - 2026-11-02

### Changed
- **RSVP-only events sell nothing**: events created with `requires_ticket` false can no longer get ticket tiers or sell tickets through any path
  - Ticket tier creation, every checkout (single-tier, pay-what-you-can, multi-tier, guest) and box-office door sales and comps return 400 with "This event is RSVP-only and does not sell tickets."
  - Duplicating an RSVP-only event, or generating an occurrence of an RSVP-only recurring series, no longer copies ticket tiers
  - In the Django admin, tiers cannot be added to an RSVP-only event, including when creating the event, and `requires_ticket` is read-only once the event exists
  - Tiers that already exist on RSVP-only events stay in place but can no longer be sold
- Tiers of RSVP-only events no longer appear in `tiers_charging_vat` and no longer block declaring a small-business VAT scheme, since they can never charge VAT
- The box-office sell endpoint (`POST /event-admin/{event_id}/seating/sell`) now documents its 400 response in the OpenAPI schema

### Fixed
- `requires_ticket` can no longer be changed after creation through a recurring series: editing the series template used to accept it and copy it to the generated occurrences

### Removed
- `event_requires_ticket` on `tiers_charging_vat` items (added in 2.31.0); RSVP-only events no longer appear in that list
- `requires_ticket` from the series template edit payload; sending it now returns 422

## [2.32.0] - 2026-11-01

### Added
- The VAT-ID endpoints (`PUT /organization-admin/{slug}/vat-id` and `PUT /me/billing/vat-id`) now include a machine-readable `code` in their 503 responses while VIES is unavailable, so clients no longer have to guess from the message what happened:
  - `vies_unavailable_saved_pending`: the VAT ID was saved unvalidated and a background revalidation is queued (organizations)
  - `vies_unavailable_saved_unvalidated`: the VAT ID was saved unvalidated and no retry is queued; retry later (personal billing profiles)
  - `vies_unavailable_not_saved`: the change was refused and nothing was saved
  - Status code and message text are unchanged.

## [2.31.0] - 2026-10-31

### Added
- Each `tiers_charging_vat` item on organization billing info now includes `event_requires_ticket`. It is `false` for tiers of RSVP-only events: those tiers can still be sold through the API and still block declaring a small-business VAT scheme, so a client can tell the organizer to turn ticketing on for that event before editing the tier.

## [2.30.0] - 2026-10-31

### Added
- Organization billing info (`GET`/`PATCH /organization-admin/{slug}/billing-info`) now includes `tiers_charging_vat`: the ticket tiers of events that have not ended and are not cancelled whose own VAT rate is above 0%, with event and tier ids and names and the rate, ordered by event start. These are the tiers that block declaring a small-business VAT scheme, so the frontend can link straight to each one. The list is empty once a scheme is declared, because tier rates are then ignored.

## [2.29.0] - 2026-10-31

### Added
- **Key rotation support**: `SECRET_KEY` and `SALT_KEY` can now be rotated as routine maintenance, without logging users out or invalidating outstanding links
  - New optional settings `SECRET_KEY_FALLBACKS` and `SALT_KEY_FALLBACKS` (comma-separated): tokens, signed URLs and encrypted fields are accepted under any listed key, and new ones use the primary key
  - New optional `UNSUBSCRIBE_SIGNING_KEYS` gives unsubscribe links their own long-lived key list, independent of `SECRET_KEY`
  - New `rotate_encrypted_fields` management command (`--dry-run`, `--verify`, `--batch-size`) re-encrypts stored encrypted fields under the current primary key
  - New system checks: a warning when `SECRET_KEY` fallbacks are set but unsubscribe links still depend on `SECRET_KEY`, and when `SALT_KEY` contains a comma
  - The rotation procedure is documented in `docs/engineering-notes.md`

### Fixed
- A user whose notification preferences were missing now gets the standard defaults (in-app and email channels, plus the guest-specific defaults for guest accounts) when the preferences are recreated from the preferences API, unsubscribe links, announcement mutes, notification delivery or the Telegram `/unsubscribe` command; previously the recreated row had no delivery channels.

## [2.28.4] - 2026-10-31

### Security
- `pyasn1` updated to 0.6.5 (transitive dependency), fixing four published advisories.

## [2.28.3] - 2026-10-31

### Fixed
- Invitation messages: only the documented `{user_name}`, `{event_name}`, `{organization_name}` and `{event_date}` placeholders are substituted; other brace syntax in a custom message is no longer interpreted.

## [2.28.2] - 2026-10-31

### Changed
- Inline `series_pass_links` on event create/edit now require the `edit_event_series` permission (and the `org:tickets` scope for app tokens), matching the dedicated series tier-links endpoint. Payloads without links are unaffected.
- Cancelling an event with `refund_tickets=true`, and its refund preview, now require the `manage_tickets` permission.
- Platform invoices fall back to the organization's contact email only when it is verified; otherwise they go to the owner (and billing email) only.
- Guest checkout and guest RSVP refuse an existing guest account that has been deactivated.
- Request-size limits on endpoints that drive server work:
  - venue sector shapes ≤ 500 vertices and ≤ 10,000 seats per sector or bulk seat request
  - VAT preview ≤ 20 items and ≤ 1,000 tickets in total
  - new recurrence rules may start at most 366 days in the past, and occurrence generation never backfills further than that
  - questionnaire submissions ≤ 1,000 answers
  - organization membership grace/revival windows ≤ 3,650 days
- Markdown rendered for emails, Telegram and external listings is capped at 50,000 characters (truncation is marked), and very wide tables are rendered as plain text.

### Fixed
- Per-user ticket limits and per-user discount-code limits now count checked-in tickets.
- Organization staff tokens: owners are the only ones who can see staff-granting invitation links, and newly created links default to single use and 24 hours as documented.
- Attendee-list privacy no longer counts cancelled or banned memberships as membership, and membership changes rebuild the affected visibility.
- Potluck items can no longer be claimed with a cancelled ticket (releasing an already-claimed item still works).
- Notifications, ticket PDFs, calendar files and wallet passes now respect each recipient's address visibility, and cancellation reasons are only sent to people entitled to see them.
- Changing a VAT ID at checkout or in the admin resets its validation state, and VAT IDs are normalized the same way for validation and country detection.
- Organization contact-email verification only applies to the address the link was sent for, and editing the contact email in the admin no longer fails for organizations with a contact method set (a verification email is sent instead).
- Invoice, credit-note and payout-statement PDFs no longer overwrite concurrent changes to the same record.
- Revenue report spreadsheets neutralize formula-like cell values.
- Telegram messages escape user- and organizer-provided names; `/connect` only replies in private chats.
- Social media links are validated with the same URL parser used to store them.
- TIFF uploads have XMP/IPTC metadata removed along with EXIF.

### Security
- Hardened account-action and one-time token validation.
- Admin actions with side effects now require change permission, history reverts require change permission, and financial snapshot fields are read-only in the ticket inline.
- Credentials are redacted from exception logs and traces; the Silk profiler, when enabled, is restricted to superusers.

## [2.28.1] - 2026-10-30

### Added
- `provision_stripe_webhooks --sync` updates the existing platform and Connect webhook endpoints at `--url`, so their subscribed events match the lists the code handles. It adds missing event types and removes stale ones, and leaves signing secrets and the API version unchanged. Run it with `--dry-run` first to see the diff.
  - Endpoints are identified by the description set when they were created, or by whether `account.updated` is subscribed. `--platform-id` / `--connect-id` pin them explicitly.
  - Disabled endpoints are ignored. It refuses to run on duplicates, missing endpoints, or wildcard endpoints.

### Deployment notes
- **Deploy v2.28.1 directly.** It contains everything in v2.28.0, and v2.28.0's deployment notes apply in full, except the Stripe webhook step.
- **Stripe webhooks:** instead of editing the endpoints by hand, run `python manage.py provision_stripe_webhooks --url "$BASE_URL/api/stripe/webhook" --sync --dry-run`. Check that the only change on each endpoint is `+ charge.dispute.created/updated/closed`, then run the same command without `--dry-run`. This can run before or after the deploy.

## [2.28.0] - 2026-10-30

### Added
- **EN 16931 e-invoicing for attendee invoices**: attendee invoices and credit notes now carry the data structured e-invoicing needs.
  - Structured postal addresses (line 1/2, postal code, city, subdivision, country) for organizations, user billing profiles, checkout and the invoice snapshot. Stripe Connect pre-fills them, and a one-off `backfill_org_billing_addresses` command covers existing organizations.
  - A VAT category per line (standard, reverse charge, exempt, out of scope), an exemption reason on ticket tiers and organizations, supply date or period, and the payment means (card last 4 digits for card payments).
  - EN 16931 totals per VAT group. The charged gross is preserved exactly, with any cent difference recorded as `rounding_amount` (BT-114).
- **ZUGFeRD / Factur-X**: issued attendee invoices and credit notes that meet EN 16931 are stored as Factur-X EN 16931 PDFs (PDF/A-3 with the CII XML embedded). Every other document keeps the plain PDF. The site-wide switch is `SiteSettings.einvoice_facturx_enabled`, on by default. Any e-invoicing failure falls back to the plain PDF and never blocks issuing or sending. Generated documents are validated against the official CEN EN 16931 rules in CI.
- **Small-business organizers**: organizers using the German Kleinunternehmer scheme (§ 19 UStG) or the Austrian one (§ 6 Abs. 1 Z 27 UStG) can enable attendee invoicing.
  - Every line is VAT-exempt and carries the statutory note. Their invoices show no VAT rate, amount or total.
  - German Kleinunternehmer need a VIES-validated USt-IdNr., so Revel's platform fee is reverse-charged to them. Austrian ones are identified by their Steuernummer.
  - Sales outside the organizer's own country (a physical event abroad, a cross-border virtual sale) are recorded as skipped fiscal documents instead of being invoiced.
  - Tickets and wallet passes show the tax number when the organizer has no VAT ID.
- Card disputes (`charge.dispute.*`) are recorded per payment and listed in the admin. Organizer staff with `manage_tickets` are notified when a dispute opens (amount, reason, evidence deadline, Stripe Dashboard link) and when it closes.
- Admin action "Convert guest to full account", and a `reset_converted_guest_prefs` command that restores the regular notification defaults of already-converted guests.

### Changed
- Attendee invoice and credit-note PDFs state that they were issued by the platform operator in the name and on behalf of the organizer. Factur-X carries the same statement as an invoice note. The issuer name is taken from `SiteSettings.platform_business_name` and snapshotted on each document.
- Credit notes now reverse the invoice's own lines, including rates edited on a draft. Partial refunds are prorated so that all credit notes add up to the invoiced line to the cent.
- Draft invoice lines carry a server-issued `line_id`. A line editor must echo it so the line keeps its link to the payment and ticket tier. Lines without it count as hand-added.
- Exemption reasons on draft lines are resolved from each line's ticket tier on every edit, so corrected reasons replace stale ones.
- Revenue reports split zero-rated sales into "0%" and "0% (reverse charge)". Previously every 0% sale was labelled reverse charge. Cached reports regenerate.
- French organizers' attendee invoices and credit notes to domestic business buyers with a French VAT ID are recorded as skipped fiscal documents (France's e-invoicing reform), as already happens for Belgium and Poland.

### Fixed
- Converting a guest account (password reset, OIDC login, admin) now resets the guest's disabled notification defaults and runs referral enrollment on every path.
- Invoices, platform-fee invoices, announcements and blacklist entries can be saved again after their user, event or organization was deleted. Previously, for example, an invoice of a deleted user could no longer be re-rendered.

### Security
- `tornado` updated to 6.6 (via `flower`), fixing three published advisories.

### Deployment notes
- **Before deploying**
  - Set `SiteSettings.platform_business_name` to the legal business name. Every new attendee invoice and credit note snapshots it in its "issued … on behalf of" line, and a blank value prints "Revel".
  - Add `charge.dispute.created`, `charge.dispute.updated` and `charge.dispute.closed` to the **existing** Stripe webhook endpoints (platform and Connect), following `docs/runbooks/stripe-webhook-endpoints.md`. `provision_stripe_webhooks` only creates endpoints, and until they're updated, dispute events never arrive.
- **Migrations** (all applied by the rollout):
  - `accounts 0036_billing_address_fields`, `common 0019_sitesettings_einvoice_facturx_enabled`, `events 0137_en16931_invoicing`, `notifications 0036`, `notifications 0037` (a no-op).
  - Every new NOT NULL column has a database default, so old web and celery containers keep inserting during the rolling deploy.
  - The unreleased migrations were squashed before this release. A local or dev database that applied the old migration names needs its records rewritten (see PR #1264). Production and demo are not affected.
- **After deploying, in order**
  - `python manage.py backfill_org_billing_addresses --dry-run`, review the output, then run it without `--dry-run`.
  - `python manage.py reset_converted_guest_prefs` (dry-run, counts only), review the counts, then `python manage.py reset_converted_guest_prefs --apply`.
- **Expect**
  - **One-off load:** every cached ticket PDF and wallet pass regenerates on first access (the content hash changed), and cached revenue reports regenerate (report format v5).
  - **Factur-X is on by default.** `SiteSettings.einvoice_facturx_enabled` turns it off without a deploy.
  - **Deploy order:** deploy the backend before the frontend release that contains the address and exemption-reason forms.

## [2.27.0] - 2026-10-28

### Added
- Stripe Connect onboarding can send the owner back to the event they were editing: `return_to` on `POST /api/organization-admin/{slug}/stripe/connect` accepts `event` with an `event_id`, returning to that event's editor on the ticketing tab. The event must belong to the organization (another org's event or an unknown id is a 404), and `event_id` is rejected with any other `return_to`.

## [2.26.0] - 2026-10-27

### Added
- Stripe Connect onboarding can send the owner back to the new admin welcome page: `POST /api/organization-admin/{slug}/stripe/connect` accepts an optional `return_to` (`settings` by default, or `welcome`). Only these two values are accepted, so the field can't be used as an open redirect.

### Changed
- The unused `OrganizationFollow.notify_announcements` database column is dropped; the per-organization announcement mute on notification preferences has been the source of truth since it moved there. The API's `notify_announcements` field is unchanged. The migration deletes the column's data and can't be reversed.

## [2.25.2] - 2026-10-26

### Added
- `enable_free_tier_cancellation <event_id> [--dry-run]` management command that lets ticket holders self-cancel the free tickets of an event, by enabling `allow_user_cancellation` on its free tiers (applies to tickets already issued)

## [2.25.1] - 2026-10-25

### Fixed
- Guest RSVP and guest ticket confirmation emails are now sent in the language the guest used on the site, instead of always in English. The language is stored when the guest record is first created and is never overwritten by later anonymous requests
- Dates inside notifications (event start and end, waitlist offer expiry and time remaining) now follow the recipient's language and local conventions, still in the event's timezone, e.g. „Montag, 26. Oktober 2026, 13:20 CET" instead of "Monday, October 26, 2026 at 1:20 PM CET". Already-stored notifications are re-rendered correctly too
- Apple Wallet passes (tickets, series passes, membership cards) are now generated in the holder's language, with translated labels and localised dates; English passes are unchanged. Cached passes are regenerated for holders whose language isn't the default
- The refund sentence in "event cancelled" notifications is now translated into the recipient's language

## [2.25.0] - 2026-10-24

### Added
- Customer support email in site settings (`SiteSettings.support_email`, edited under "Public Links" in the Django admin), exposed on `GET /version` as `support_email` (`null` when blank) so the frontend can show one configurable support address. Migration: `common` 0018
- `capped_by_event` on the event-admin ticket-tier listing, true when the event's capacity rather than the tier's own stock is what limits `total_available`

### Changed
- A ticket tier's `total_available` now reports the smaller of the tier's remaining stock and the event's remaining capacity, on both the public and the event-admin tier listings, so a 40-ticket tier on an event capped at 30 shows 30. An unlimited tier on a capped event reports the event's remaining spots instead of `null`

### Fixed
- Changing a membership questionnaire to another type while it is an organization's default membership questionnaire or assigned to a membership tier is now rejected with a 400 that names the reference to remove; previously it went through and every later save of that organization or tier failed

## [2.24.0] - 2026-10-24

### Added
- **Custom domains for organizations (white-label)**: an organization can serve its Revel pages on its own domain (e.g. `events.example.org`), provisioned through Cloudflare for SaaS. The feature is off unless an operator configures it and a platform admin enables it per organization.
  - `custom_domain_enabled` per-organization switch (superuser-only, in the Django admin) that also acts as a kill switch: turning it off stops the domain from resolving at once and signs out the sessions issued on it; turning it back on does not revive them
  - Owner-only org-admin endpoints `GET/POST/DELETE /organization-admin/{slug}/custom-domain` and `POST …/custom-domain/refresh` ("Check now") return the DNS records to add, the live status (pending, active, failed) and problems found
  - Ownership must be proven with a per-hostname `_cf-custom-hostname` TXT record before a domain becomes active, so a leftover CNAME of a removed domain cannot be claimed by another organization
  - DNS pre-flight hints for the usual mistakes (missing or wrong CNAME, A records instead of a CNAME, records at a doubled name, CAA records blocking the certificate authority, root domains), plus the detected DNS host as `dns_provider` with a link to its help page and, for Cloudflare, straight to the domain's DNS records page
  - Organization owners are emailed when their domain goes live or fails; platform staff are alerted when an active domain develops a problem
  - Public `GET /organizations/by-domain/{hostname}` (used by the frontend to serve a custom domain) and `GET /organizations/{id}/custom-domain`; `custom_domain` is exposed on organization payloads
  - `GET /api/tls/ask?domain=` answers a reverse proxy's on-demand TLS check (200 only for an active custom domain), for self-hosted Caddy setups
  - A 15-minute sweep syncs domains with Cloudflare, fails pending domains that have not proven ownership within 7 days, releases failed domains after 7 more days so their hostname can be claimed again, and keeps the Turnstile widget's hostname list in step with the active domains
  - New optional settings: `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ZONE_ID`, `CLOUDFLARE_ACCOUNT_ID`, `CUSTOM_DOMAIN_CNAME_TARGET`, `CUSTOM_DOMAIN_URL_TEMPLATE`, `CUSTOM_DOMAIN_LIMIT` (default 9), `TURNSTILE_WIDGET_HOSTNAME_LIMIT` (default 10) and `PLATFORM_APEX_DOMAINS` (only for platforms under a multi-part public suffix such as `co.uk`)
  - Migrations: `events` 0133 (custom domains) and 0135 (registers the 15-minute sync task), `notifications` 0035 (owner alerts). Setup, DNS and reverse-proxy instructions are in `docs/guides/white-label/operators.md` and `docs/self-hosting/`
- Optional `organization` filter on the "my" endpoints (dashboard events and calendar, tickets, RSVPs, invitations, series passes, memberships, subscriptions, applications, followed organizations and series), so a custom-domain site can show only its own organization
- Guest seat holds work across sites: the hold token is also returned in the response body and accepted in an `X-Guest-Hold` header, for frontends on a different domain than the API
- Wallet passes (Apple and Google) and ticket, series-pass and membership PDFs use the organization's brand colors

### Changed
- Links in attendee emails (tickets, payments, invitations, event updates and reminders, waitlist offers, announcements, membership mail) point at the organization's custom domain once it is active; account-security and unsubscribe links always stay on the platform and only carry a hint to return to the custom domain afterwards
- Attendee transactional email from an organization with an active custom domain is sent as "Organization via Revel"
- Payment success and cancel return URLs stay on the platform address; the frontend forwards the buyer back to the custom domain

### Fixed
- Potluck notification buttons ("View Potluck List", "Claim Item") linked to an empty URL; they now open the event, on the organization's custom domain when it has one
- Quarantining an infected upload no longer overwrites other changes made to the same record while the file was being scanned

## [2.23.0] - 2026-10-24

### Added
- **Organization branding**: organizations can set a primary and an optional accent brand color, from which Revel derives a readable light and dark `brand_theme`
  - `PUT /organization-admin/{slug}/branding` sets or clears both colors (full replace, requires the `edit_organization` permission); invalid hex values or unknown keys return 422
  - `GET /organization-admin/{slug}/brand-theme-preview?primary=&accent=` returns the derived theme for unsaved colors, for live previews
  - `branding` and `brand_theme` are exposed on organization responses, including the organization nested in event details; `brand_theme` is `null` until a primary color is set
  - The derived theme keeps each color's hue and adjusts its lightness until the primary reaches 4.5:1 and the accent 3:1 contrast against the page background, cards and the public-page wash, with a black or white foreground
- Organization-related emails show the organization's logo in the footer signature when it has one.

### Security
- Brotli, used for WOFF2 font handling when rendering PDFs, is upgraded to 1.2.1 to patch a critical decoder flaw that could allow remote code execution; the rebuilt runtime image also picks up Debian's patched system Brotli library. The `filelock` and `virtualenv` development tools are upgraded for newly published vulnerabilities.

## [2.22.2] - 2026-10-21

### Security
- Outbound HTTPS no longer trusts the eMudhra root whose intermediate CA keys were compromised in October 2026. `certifi` is bumped to 2026.10.19, and Stripe calls now verify against certifi rather than stripe-python's own bundle, which still contained the root.
- Pillow, which processes uploaded images, thumbnails and wallet pass images, is upgraded to 13.0.0 to patch newly published vulnerabilities; the bundled `uv` tool moves to 0.13.4 for the same reason.

## [2.22.1] - 2026-10-16

> **Deploy note:** this release removes the temporary `staff_alert` rollout shim from 2.22.0. Before deploying, confirm `SELECT count(*) FROM notifications_notification WHERE context ? 'staff_alert';` returns 0.

### Fixed
- Mail-client "Unsubscribe" buttons now reach Revel instead of the email provider. Every email carries Revel's own `List-Unsubscribe` header. Before this, the provider added its own header, and one click blocked the address from all email, mandatory receipts included.
  - Optional notifications get a one-click unsubscribe that turns off only that notification type
  - Receipts, account and legal emails link to the notification preferences page and switch nothing off
- One-click unsubscribe links from mandatory notifications no longer store an opt-out that could never take effect
- The "let's revel" wordmark in emails now uses a typographic apostrophe instead of an opening quote

## [2.22.0] - 2026-10-13

> **Deploy note:** notifications migrations `0032`–`0034` re-type existing staff-alert rows and copy staff members' current `ticket_*` / `series_pass_*` preferences onto the new staff types, so nobody's opt-outs change. Once the rollout has fully drained, run `SELECT count(*) FROM notifications_notification WHERE context ? 'staff_alert';` (expect 0) before removing the temporary rollout shim.

### Added
- **Dedicated staff notification types**: org owners and staff now receive `staff_ticket_created`, `staff_ticket_cancelled`, `staff_ticket_refunded`, `staff_series_pass_purchased` and `staff_series_pass_cancelled` instead of reusing the buyer's types
  - Staff alerts have their own copy addressed to staff (who bought, cancelled or was refunded) and are controlled by their own per-type preferences
  - Staff ticket alerts are sent immediately; staff series-pass alerts can be bundled into the email digest
  - Only staff with the `manage_tickets` permission receive them

### Changed
- `ticket_created`, `ticket_cancelled`, `ticket_refunded` and `series_pass_*` notifications now go only to the ticket or pass holder, and the ticket ones are always delivered as receipts
- RSVP staff alerts now respect each staff member's per-type notification preferences

### Fixed
- Organizers who switched off notifications no longer receive staff ticket alerts through the email digest
- Series pass purchased, extended and cancelled notifications now render properly on Telegram instead of falling back to the plain in-app text

## [2.21.1] - 2026-10-12

### Fixed
- Organization staff and owners who switched off notification channels were still emailed on every ticket sale, confirmation, cancellation and refund; these staff alerts now follow their notification preferences again, while buyers' own tickets and receipts stay mandatory.

### Security
- Upgraded `multidict` and `werkzeug` to versions that patch published vulnerabilities, along with a general dependency refresh.

## [2.21.0] - 2026-10-05

### Added
- **Bot check on registration (Cloudflare Turnstile)**: when `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY` are both set, `POST /api/account/register` requires a valid `turnstile_token` and answers 400 "Bot verification failed. Please try again." otherwise; the check runs before any account lookup, so the duplicate-email resend path is gated too
  - `GET /api/version` exposes `turnstile_site_key` (null when disabled) for the frontend widget
  - Registration stays open if Cloudflare's siteverify is unreachable or erroring; a wrong secret or a 4xx is rejected and logged as `turnstile_misconfigured` at error level
  - Off by default; a half-configured key pair stays off and warns at startup

## [2.20.0] - 2026-10-02

> **Deploy note:** the EU compliance layer must ship together with the updated Terms of Service
> (publish it with `manage.py update_legal`). Migrations `0127` (ticket-number backfill, deliberately
> irreversible) and `0128` (switches attendee invoicing to `NONE` for organizations in HR, PT, SI,
> GR, RO and HU) are data migrations. The new `events.notify_skipped_fiscal_documents` beat task
> ships **enabled** (daily, 07:00 UTC). The privacy policy must disclose organization acquisition
> attribution before the frontend starts sending tags.

### Added

- **EU fiscal compliance (layer 1)**: per-country policies that block only the feature a
  country's law makes non-compliant, only for the sales that law reaches, and only from the date
  it applies; refusals return 422 and name the country in the user's language
  - Online card payment is refused for paid tiers and series passes at events held in Italy;
    offline, bank-transfer and at-the-door sales keep working
  - Attendee invoices (and the matching credit notes) are no longer issued for organizers
    established in HR, PT and RO, for organizers established in or events held in SI, GR and HU,
    for Basque organizers (TicketBAI), and for Spanish organizers from 2027-01-01 (Verifactu);
    in BE and PL only invoices to business buyers are skipped (Belgian VAT IDs in BE, any VAT ID
    in PL)
  - Every ticket PDF and Apple/Google pass carries the organizer's legal name and VAT ID, a
    gap-free per-organization ticket number (`SERIES-000123`), the issue time, the price or
    "Free", and a "not a tax invoice or receipt" notice; priced tickets for events in Italy add a
    reservation notice. Ticket emails now carry the same notice
  - `compliance` capabilities on the organization admin/billing responses and on the event detail,
    including a `region` for Spanish subdivisions; `compliance_lines` on `UserTicketSchema`; and
    `compliance.online_payment` on the series-pass quote, so the UI can disable a blocked option
    up front
  - Non-blocking organizer notices (`notices`) where the duty is the organizer's own: AT and DK
    cash-register rules, the PL fiscal cash register for disco/dance/circus admission, real-time
    invoicing systems in HR, SI, GR and HU, and a heads-up before the 2027 Spanish block
    (a Navarre-specific variant for NaTicket)
- **Skipped fiscal documents**: every invoice or credit note a country policy skipped is recorded
  so the organizer can issue it from their own system
  - Owner-only list with filters and search
    (`GET /organization-admin/{slug}/skipped-fiscal-documents`) and a resolve action that stores
    the organizer's external reference
  - `invoice_skipped` flag and filter on the admin ticket list
  - A "Documents to issue yourself" sheet in the revenue report, which also gains trailing
    `ticket_number` and `stripe_payment_intent_id` columns on the Transactions sheet
  - Daily `FISCAL_DOCUMENT_SKIPPED` digest to organization staff with `manage_tickets` (email,
    in-app, Telegram), following digest settings and the per-type opt-out
- **Organization acquisition attribution**: `POST /organizations/` accepts optional `utm_*` tags,
  stored on the organization with no cookies and nothing on the visitor's device; the admin gains
  a sortable Source column and an acquisition-source filter
- `manage.py update_legal` (dry-run diff, SHA-256 of the stored text) and
  `manage.py send_system_announcement` (dry run, `--to-email` previews, `--confirm` for a full
  broadcast) for publishing legal documents and announcements from the command line

### Changed

- System-announcement plain-text emails render links as `label (url)`, separate paragraphs and
  decode entities; Telegram announcements are no longer double-escaped
- Ticket, invoice and revenue-report PDFs use the designer's official logo files (fixes a wrong
  apostrophe in the "let's" wordmark)

### Fixed

- System announcements could skip a recipient or notify one twice, because batches were sliced
  from an unordered queryset
- The revenue report's `buyer_country` column was always empty
- A ticket tier advertised attendee invoicing (and the checkout showed the billing form) for an
  event held in a country that blocks it
- Corrected EU compliance copy in fr/es/pt/it, including sentences that came out ungrammatical
  for some country names

## [2.19.0] - 2026-10-01

> **Deploy note:** the new `events.send_org_nudges` beat task ships **disabled**. Set
> `ORG_NUDGE_REPLY_TO` (and optionally `ORG_NUDGE_SIGNATURE`), deploy, review the dry run from
> `python manage.py org_nudges`, then enable "Send org setup nudges" under Django admin → Periodic
> tasks.

### Added

- **Setup nudges for stalled organizations**: owners get gentle reminders about a private
  profile, forgotten drafts, no events or a dormant organization, plus a one-time personal check-in
  - Capped and spaced: at most one nudge per organization every 14 days and a hard cap per
    trigger, enforced by a never-pruned `OrganizationNudge` log (read-only in admin under
    Organizations → Setup Nudges; deleting a row re-arms that trigger)
  - New `org_setup_nudge` notification type that respects silence-all, per-type disable and
    digest settings, with one-click List-Unsubscribe and an optional Reply-To
    (`ORG_NUDGE_REPLY_TO`)
  - `manage.py org_nudges` previews the plan by default; `--org <slug>` and `--send` are available
  - Localized in en/de/it/fr/es/pt

### Security

- Bumped the transitive dependency `tornado` to 6.5.10 (GHSA-chx6-46f5-w4vp, GHSA-c2m8-h5v5-343r,
  GHSA-3hv7-mjh2-fv65). It reaches the project through `flower`
- Bumped the dev-only transitive dependency `virtualenv` to 21.14.2 (PYSEC-2026-4011 to
  PYSEC-2026-4014). It reaches the project through `pre-commit` and is not part of the image

## [2.18.1] - 2026-09-30

### Security

- Bumped the transitive dependency `urllib3` to 2.8.0 (CVE-2026-97687, CVE-2026-97689). It reaches
  the project through `requests`, `stripe` and `django-oauth-toolkit`

## [2.18.0] - 2026-09-30

> **Deploy note:** leave `ORG_EMAIL_DOMAIN` unset until the sending domain passes DKIM and DMARC at
> your SMTP provider. Unset, organization mail falls back to the domain of `DEFAULT_FROM_EMAIL`, so
> this release is safe to deploy first. Ship the frontend unsubscribe page update (invitation
> opt-out tokens) before or with it.
>
> **Production must set `BASE_URL`** (and `FRONTEND_BASE_URL`) explicitly. With `DEBUG` off, a
> missing or localhost `BASE_URL` now fails Django's system checks, which stops `migrate` at startup.

### Added

- **Organization mail comes from the organization.** Announcements, invitations, event updates,
  reminders and new-event mail go out as `"<Org> via Revel" <org-slug@ORG_EMAIL_DOMAIN>`, with the
  organization's contact address as Reply-To once it is verified. The new optional
  `ORG_EMAIL_DOMAIN` setting puts this mail on its own sending domain; unset, it uses the domain of
  `DEFAULT_FROM_EMAIL`. Slugs that match role mailboxes (`abuse`, `postmaster`, `support`, …) send
  from the platform address instead
- **One-click unsubscribe** (RFC 8058) on organization mail and digests, so mail apps can show
  their unsubscribe button. Unsubscribing from an announcement mutes that organization; from other
  organization mail, stops email for that kind of mail; from a digest, stops email altogether
- **Mute one organization's announcements** without touching anything else, via
  `PUT`/`DELETE /api/notification-preferences/muted-organizations/{organization_id}`. Preferences now
  return `muted_organization_ids`, and the GDPR export lists muted organizations
- **People without an account can opt out of invitations**: invitation emails to them carry a
  visible "Stop these emails" link and one-click unsubscribe, and later invitations to that address
  are no longer sent
- **Bounce and complaint suppression**: an optional Brevo webhook (`POST /api/email-events/brevo`,
  enabled by `EMAIL_WEBHOOK_SECRET`) records hard bounces, spam complaints, blocked and invalid
  addresses, and Revel stops emailing them. Admins can review and clear entries under **Email
  Suppressions**, and filter complaints per organization

- **Daily cap on invitations to people without an account**: an organization can invite at most
  `PENDING_INVITATION_DAILY_CAP` (default 200, `0` = unlimited) new addresses per UTC day; bigger
  requests are rejected whole with a clear message. A single invite request takes at most 500 emails
- **Users see when their address is suppressed**: notification preferences return
  `email_suppression` (reason and since) when Revel has stopped emailing their address, and the
  GDPR export includes it
- **Deployment checks**: `manage.py check` flags a missing or non-public `BASE_URL` (error), a
  non-HTTPS `BASE_URL`, a localhost `FRONTEND_BASE_URL`, and a self-hosted instance sending as
  `letsrevel.io` (warnings)

### Changed

- **Receipts and account notices can no longer be switched off.** Payment, ticket and subscription
  receipts, ban notices and platform notices (Terms of Service, privacy) are always emailed and never
  held for the digest, even with "silence all" or email turned off. Platform notices are never used
  for promotional content
- The follow setting "notify me about announcements" now controls the per-organization mute, and
  existing opt-outs were carried over
- Unsubscribe links in emails stay valid for about ten years (`UNSUBSCRIBE_TOKEN_LIFETIME_DAYS`,
  default `3650`, was 30), and stop working when the account's email address changes
- Attendee invoice emails use the deployment's own domain instead of a hard-coded `letsrevel.io`

- Notification admin pages use the Unfold admin like the rest of the back office; notification
  preferences show and edit a user's muted organizations
- Emails carry a `Message-ID` on their sending domain instead of the server's hostname
- `BASE_URL` defaults to `http://localhost:8000` for development (was the demo host)

### Fixed

- Unsubscribing no longer silences receipts and ticket mail, and re-enabling a channel afterwards
  works again. Preferences pinned by the old unsubscribe page are reset to their defaults
- Digests now respect "silence all", the email switch and per-type opt-outs; before, they kept
  arriving
- "Notify me about announcements" on a follow did nothing; turning it off now actually stops that
  organization's announcements
- Attendee invoice replies go only to the organization's **verified** contact address. The BCC copy
  still goes to the billing address; an organization without a billing address now gets the copy
  only once its contact email is verified (before, it went to the unverified address). Set a billing
  address or verify the contact email to keep receiving invoice copies

### Security

- Password-reset, verification, unsubscribe, signed-media and OAuth callback parameters (`token`,
  `sig`, `code`, `state`, access tokens), invitation-link tokens and the integrations webhook
  secret are redacted from tracing spans before export
- `pyjwt` upgraded to 2.15.1 (minimum now 2.14.0) and `oauthlib` to 4.0.0 to pick up published
  security fixes

## [2.17.0] - 2026-09-29

### Added

- **OAuth 2.1 / OpenID Connect provider**: third-party apps and MCP hosts can act on a user's behalf
  with scoped, revocable tokens. A developer portal to register apps (in **Settings → Developer apps**),
  a **Connected apps** screen that lists every app with live access and removes it in one click, dynamic
  client registration so an MCP host can register itself, and "Sign in with Revel" via `id_token` and
  `/o/userinfo`. An app can only ever do what the consenting user can already do, and only what its
  consent screen named. Available on deployments that configure an OIDC signing key — `/version` reports
  `features.oauth_provider`
- Password registration accepts an optional `return_url` (a relative path such as `/oauth/authorize?...`). The verification email link carries it as `returnUrl`, so users who register from an OAuth consent page, event invite or gated tier land back there after verifying. Absolute and protocol-relative URLs are rejected with a 422.
- `POST /api/accounts/verify-resend` accepts the same optional `return_url`, so a re-sent verification email keeps the user's destination (e.g. an OAuth consent page) instead of dropping it. Omitting it leaves the resend unchanged.
- **Per-tier check-in windows**: organizers can restrict when each ticket tier can be checked in (e.g. Saturday-only and Sunday-only tickets for one event) via `check_in_opens_offset` / `check_in_closes_offset` on `TicketTier`. The offsets are measured from the event start in the event's local time, so recurring, duplicated and rescheduled events keep correct windows. Each unset offset falls back to the event's check-in window. The public tier schema exposes the resolved `effective_check_in_opens_at` / `effective_check_in_closes_at`, and a closed tier window rejects check-in with a message that names the tier.

### Changed

- **Changing your email address now disconnects every connected app.** Rotating the address that
  identifies your account invalidates every live session, and a third-party app token is a live session;
  reconnect the apps you still want afterwards
- **Resetting your password now signs you out everywhere and disconnects every connected app.** Reset
  is the account-recovery path, so anyone who briefly had the account — through a session or an app they
  authorized — loses access; the app must ask for consent again before it can reconnect. It also voids any
  pending email-change link issued before the reset, since that link goes to the address the requester chose
- **A global ban now also disarms the OAuth applications the banned user owns**, deactivating them and
  revoking their tokens — so every user of such an app loses access, not just the banned owner.
  Deliberate: a ban that leaves the banned party operating a client against other people's data has not
  ended their access. Reversible by reactivating the app

### Fixed

- Fixed-amount discount codes scoped to ticket tiers can now be created. They take their currency from the selected tiers instead of failing with `422 Currency is required`. Tiers in mixed currencies, or an explicit currency that doesn't match the tiers, are rejected with a 400.

### Security

- Bans and hard blacklists now hide an organization and its events, ticket tiers, polls and resources from the affected user in every case. Before, access through membership, staff, invitation, RSVP or event-token still let them in. Two exceptions remain: a ticket holder can still open the event their ticket (including a cancelled one) belongs to, and an organization's owner always sees their own organization.

## [2.16.0] - 2026-09-27

### Added
- Buyers keep their invoices after a full refund. `GET /dashboard/invoices` now lists `cancelled` (fully credited) invoices alongside issued ones and nests each invoice's `credit_notes`. Cancelled invoices remain downloadable, and the new `GET /dashboard/credit-notes/{credit_note_id}/download` downloads credit notes.
- Tickets record how they were issued: `sale_source` (`checkout`, `box_office_sale`, `box_office_comp`, `series_pass`) is exposed on the organizer ticket schema, so a box-office comp is no longer shown as an "At the Door" sale. Tickets issued before this release have no recorded source.
- The organizer refund preview (`GET /event-admin/{event_id}/tickets/{ticket_id}/refund-context`) reports the collected and refundable amount for confirmed offline and at-the-door tickets, enabling recorded manual refunds from the cancel dialog.

### Changed
- An offline ticket cancelled with a recorded refund of 0.00 is now treated as a kept sale and no longer counts toward the revenue report's refunded tickets.

### Fixed
- Cancelling a paid offline or at-the-door ticket without a refund (by the organizer, by the attendee, or through event cancellation) no longer drops the sale from revenue and VAT reports.

## [2.15.1] - 2026-09-25

### Fixed
- Referral program emails (application received, invite, enrolled, rejected) now send; a trailing newline in their subject templates made every one fail with `BadHeaderError`.
- The self-billing agreement can now be accepted from the referral payout page: `POST`/`PUT /me/billing` accept `self_billing_agreed` instead of silently dropping it, and omitting it on `PUT` (e.g. from the checkout billing form) leaves an existing agreement untouched.
- Telegram `/unsubscribe` no longer crashes and actually disables Telegram notifications for linked users.
- The city migration no longer crashes when `geo/data` is bind-mounted without a CSV; the bundled `worldcities.mini.csv` now ships from `geo/fixtures/`.
- `make setup`/`restart`/`nuke-db` wait for Postgres and Redis to be healthy instead of a fixed sleep.
- Seed data: event names no longer carry a season or year, descriptions no longer hard-wrap mid-sentence, and events start on the hour in their city's timezone.

### Security
- Bumped `soupsieve` to 2.9.2 (CVE-2026-85999, CVE-2026-86000); Revel only uses hard-coded selectors and was not exposed.

## [2.15.0] - 2026-09-17

### Added

- Referral program applications: public `POST /referral/apply` (rate limited, gated by the new
  "Referral applications enabled" site setting exposed as `features.referral_applications` in `/version`),
  admin approve / reject / permanently-reject with optional note, and an admin "Invite by email" page
  that enrolls existing accounts immediately or enrolls new accounts at signup by email match.
- Per-referrer revenue share override on referral codes.
- Referral lifecycle emails: application received, invitation, enrolment and rejection (the rejection mail carries the admin's note).
- Admins get a Pushover push for every new referral application.
- GDPR data exports now include the user's own referral-program applications.

### Changed

- Referral codes are case-insensitive and keep the case they were typed in.

## [2.14.0] - 2026-09-12

### Added

- Admin: the Organizations changelist gained filters — Stripe connected, has events, VAT status, visibility and a created-date range — plus a sortable **Payments** column counting succeeded ticket sales, so a long organization list can be narrowed and ranked by processing volume
- Admin: the dashboard's Organizations card now shows how many organizations have completed Stripe onboarding, and the Events card how many events have at least one online-payment tier

## [2.13.0] - 2026-09-12

### Added

- **Machine-readable error codes on guest checkout**: the two guest-specific 400s now carry a `code` next to the translated `detail` — `guest_account_exists` when the email already belongs to a real account, `guest_cart_too_large` when the cart is bigger than a guest checkout can carry — so a client can branch on the refusal instead of matching message text. Declared on all four guest routes (RSVP, single-tier, pay-what-you-can and multi-tier)
- Wallet pass routes now declare their `503` with a code: a transient generation failure returns `wallet_pass_unavailable`, while "wallet passes are not configured on this deployment" stays code-less, so a client can tell "retry in a moment" from "this will never work here"
- Self-hosters: `CACHE_REDIS_DB` (default `2`) gives the Django cache its own Redis logical database. Celery keeps `0` and the Telegram bot's conversation state `1`, so clearing the cache can no longer take the other two with it — `.env.example` documents the assignment
- Self-hosters: `AIOGRAM_FSM_TTL_SECONDS` (default `86400`) expires Telegram conversation state, which previously accumulated in Redis with no TTL. Deploy this before switching Redis to a `volatile-lru` eviction policy, so the keys carry a TTL first

### Changed

- **Error responses are now declared across the whole API**: `401` and `403` on every authenticated operation (1 and 15 operations before, 467 and 468 now) and `422` on every operation that parses parameters (4 → 463), plus a new `RequestValidationError` schema for the `{"detail": [...]}` body request validation actually returns. Schema only — no runtime behaviour changed — but generated clients can finally narrow these bodies instead of guessing, so regenerate the frontend client
- 76 more user-facing error messages are translated rather than always answering in English, and the build now fails when a new untranslated one is added
- The message on a join request (`EventInvitationRequestCreateSchema`) and on a membership request (`OrganizationMembershipRequestCreateSchema`) is capped at 500 characters. It was unbounded and backed by an index Postgres could not use, which has been dropped
- Seven more staff notification types honour each staff member's notification preferences instead of always fanning out
- Questionnaire retake and staleness rules are now explicit: a retake is allowed at exactly `retry_on`, and a `max_submission_age` of zero means an approval never goes stale
- The Telegram bot no longer answers unknown commands with "administrators only" — they fall through silently — and `/start` clears the stale keyboard left over from earlier versions. The privacy policy and terms it serves now come from the Site Settings singleton instead of settings that were never populated
- The polls list and the city autocomplete dropped a needless `DISTINCT`. Neither query can return a duplicate row, and de-duplicating forced Postgres to sort the entire wide select list — including the city `location` geography column — before applying the limit

### Fixed

- Checkout no longer stalls for up to 10 seconds on a cold VAT-number lookup. The live VIES call on the payment path is bounded to 2 seconds and still falls back to "no zero-rating" on a timeout; the VAT preview and the "validate my VAT" settings flows keep the 10-second budget, where waiting for an authoritative answer is worth it
- Automatic evaluation of a free-text question that carries no per-question LLM guidelines crashed instead of evaluating
- An admission questionnaire whose approval had gone stale could not be resubmitted. The membership path had the stale-approval branch and the admission path did not, so an applicant was left holding an approval the organizer no longer honoured with no way to reapply
- Creating or updating a multiple-choice option, on both polls and questionnaires, returned a body without the new option's `id`, so clients had to re-fetch to learn what they had just created
- `GET /api/cities/{city_id}` looked the city up by its external dataset id while the list endpoint returns primary keys, so the detail route answered 404 for essentially every id a client could hold
- Notification emails use the brand colour instead of a leftover Material-blue `#2196F3`
- Two RSVPs arriving at once for the same user and event could surface as a 500 instead of a plain upsert: the unique-constraint violation reached the caller as a `ValidationError` from the model's `full_clean()`, which Django's `update_or_create` does not recover from

### Removed

- The `STRIPE_PUBLISHABLE_KEY`, `TELEGRAM_SUPERUSER_IDS` and `TELEGRAM_STAFF_IDS` settings — nothing in the backend read any of them. Self-hosters can drop all three from their environment
- The Telegram bot's `/preferences` command, which had no working surface behind it

## [2.12.1] - 2026-09-09

### Fixed

- A members-only or private organization no longer disappears from every valid member's view as soon as any one member cancels or is banned. The visibility query excluded organizations that had *any* cancelled or banned membership rather than the viewer's own membership status
- The Eventbrite integration admin pages (platform connections, event and tier links, webhook deliveries, import jobs) now appear in the admin sidebar under a new **Integrations** group. They were registered but missing from the curated navigation, so operators could only reach them by typing the URL or using the sidebar search

### Security

- Upgraded `weasyprint` to 70.0 for CVE-2026-55073 (server-side request forgery in PDF rendering)

## [2.12.0] - 2026-09-09

### Added

- **Purchase attribution**: the `utm_source` / `utm_medium` / `utm_campaign` / `utm_content` tags the embed already puts in the page URL are now read at checkout and stamped on the ticket, so an organizer can tell which newsletter, post or partner embed a sale came from. Nothing is stored on the visitor's device — no cookie, no local storage, no referrer — the tags exist only while they are in the URL, and a malformed value is dropped rather than blocking the purchase
  - Every checkout body (single-tier, pay-what-you-can, multi-tier, guest and series pass) accepts an optional `attribution` object; values are trimmed, capped at 100 characters and restricted to `[A-Za-z0-9._:-]`
  - Tickets minted from a series pass, including activation backfill and series-extension tickets, inherit the tags the pass was bought with; guest tickets confirmed by email keep them through the confirmation link
  - Organizer surfaces: `attribution` on the admin ticket list with `utm_source` / `utm_campaign` filters, four UTM columns at the end of the attendee export, and a per-event breakdown (`GET /event-admin/{event_id}/tickets/attribution`) counting non-cancelled tickets per tag combination with an all-`null` row for direct sales
  - Org-wide breakdown (`GET /organization-admin/{slug}/tickets/attribution`, requires `manage_tickets`) sums the same rows across every event, with optional `since` and repeatable `event_ids` filters
  - `make e2e-seed` now produces attributed tickets: the random seeder draws from a five-entry campaign catalogue and the sold-out fixture event carries a fixed newsletter / instagram / embed / direct sequence for stable e2e assertions

### Changed

- **Series-pass checkout body** (`POST /series-passes/{pass_id}/checkout`) now takes a wrapper `{"billing_info": {...}, "attribution": {...}}` instead of the bare billing object. Both keys are optional and an empty body still works, but a stale client posting the old shape gets a 422 rather than silently losing its billing details — regenerate the frontend client before deploying

### Fixed

- Resuming a paused online ticket tier now requires Stripe Connect (and billing info when platform fees apply), the same gate as creating one. Previously a `sales_paused: false` update skipped the check, so an organizer could put a paid tier live that every buyer would then fail to check out — the exact dead end the Eventbrite import's pause-on-import guard exists to prevent

## [2.11.0] - 2026-09-08

### Added

- **Eventbrite listing sync**: an organization can connect its Eventbrite account from the integrations panel and list the same event on both platforms without retyping it. Revel stays the source of truth — every push sends the event's full state, and remote edits are never pulled back
- Pushing a public event creates it on Eventbrite as a **draft** (with its venue, description, summary and eligible ticket tiers); publishing is a separate, explicit action, and later pushes mirror Revel's status
- **Import from Eventbrite**: browse the connected account's events and import one as a Revel draft, linked to the remote listing from then on
- **Import jobs**: each queued import is an `ImportJob` the picker polls (`GET .../integrations/{provider}/import-jobs?ids=`) — database only, no platform calls while waiting — and a failed import reports its `IntegrationErrorCode` and the provider's message instead of timing out silently
- **Opt-in auto-sync**: once a listing exists, edits to the event or its tiers are pushed automatically. Enable it per connection or override it per event; it never publishes and never pushes an event that was not pushed by hand first
- **Per-platform sold counts**: each tier reports how many tickets sold on each connected platform, refreshed from the platform's own webhooks and reconciled on a schedule, so an organizer sees one number per tier without opening two dashboards
- **Pause or resume a tier's sales on Eventbrite from Revel**, per tier or for the whole event — the kill switch for a tier that sold out in Revel
- A Revel-side **"sales paused"** switch on ticket tiers: stop selling one tier without deleting it or changing its dates, and it stays paused on connected platforms too
- Self-hosters: set `INTEGRATIONS_EVENTBRITE_CLIENT_ID` and `INTEGRATIONS_EVENTBRITE_CLIENT_SECRET` to offer the provider (both empty → it is hidden), and register `{BASE_URL}/api/integrations/eventbrite/callback` as the Eventbrite app's OAuth redirect URI. Eventbrite's WAF rejects loopback redirect URIs, so local testing needs a non-loopback hostname for the API

## [2.10.0] - 2026-09-07

### Added

- `GET /api/version` now returns `demo_booking_url`, a public "book a demo" link configured on the Common Settings singleton in the admin (new *Public Links* section). It is `null` until set, so clients can show the call-to-action only when a booking page exists

### Fixed

- Deleting an event that has tickets or RSVPs no longer returns HTTP 500 after the delete has already committed. The ticket and RSVP post-delete hooks defer work to after commit (waitlist spot check, RSVP-cancelled staff notification) or to Celery (attendee visibility rebuild, waitlist offer processing), and each looked the event up again once the cascade had removed it. Every such lookup, including the attendee rebuild's second fetch after it releases its row lock, now treats a missing event as "nothing to do"
- Every rate limit now keeps its own counter. All specialised throttles shared one cache bucket per user/IP with the 100/min defaults, so long-window limits were judged against the last minute of unrelated traffic: organizers who had made ~25 admin calls in a minute got a 429 on `POST /organization-admin/{slug}/announcements/{id}/send`, any request in the previous 60 s blocked an export, and the daily caps on registration and GDPR data exports were never enforced. Rates are unchanged; as a side effect, GET and write traffic each get their full 100/min budget instead of one shared one

### Security

- Authenticated account and OTP routes are now rate limited per user. Their controllers set an anonymous-only throttle at class level, which yields no key for logged-in requests and replaced the API default, so profile, language, deletion-request and TOTP enable/disable endpoints were unlimited and TOTP verification was open to brute force with a stolen access token. Both controllers now inherit the default per-IP + per-user limits

## [2.9.0] - 2026-09-06

### Added

- `bootstrap_demo_video` (`make demo-video`) now gives every demo organization a logo and every demo event 16:9 cover art, so the scenarios the product videos are recorded against no longer render bare cards and placeholder heroes. The images are bundled CC0 / public-domain photographs, credited in `src/events/management/commands/demo_video_helpers/assets/IMAGE_CREDITS.md`; a re-run relinks the cached files instead of re-uploading them

## [2.8.1] - 2026-09-06

### Fixed

- Public event and organization listings no longer return a 500 when the IP2Location database file is missing from the deployment. Both endpoints sort by distance from the visitor's IP by default, and the geo lookup raised instead of degrading, so a deployment that had never run the database downloader — or whose bind mount left a directory in place of the `.BIN` — served an error page with no events at all. A missing or unusable database now simply disables nearest-first sorting (logged as a warning) and the listing falls back to its normal ordering; the database is picked up automatically once it appears

## [2.8.0] - 2026-09-06

### Added

- **`bootstrap_demo_video` seed command** (`make demo-video`): pre-seeds the five scenarios the product demo videos are recorded against — a questionnaire-gated workshop with pending applications, members-only vs. at-the-door ticket tiers, an open potluck board, a questionnaire-insights event with ten submissions, and an event exercising the members-only / questionnaire / invitation eligibility gates. Idempotent and strictly additive (it never touches the `bootstrap_events` fixtures), it computes event dates relative to now and prints the presenter's cheat sheet of org slugs, event paths and credentials

## [2.7.0] - 2026-09-05

### Added

- Accounts created through an OpenID Connect sign-in now get the provider's profile picture (Google's at 400px), fetched in the background and run through the same validation, EXIF stripping, malware scan and thumbnailing as an upload

## [2.6.0] - 2026-09-04

### Added

- Sign in with any OpenID Connect provider (Google, Keycloak, Authentik, …) configured via `OIDC_PROVIDERS`; linked identities can be listed and unlinked from account settings
- Guest checkout and RSVP can claim an event invitation link directly (via `X-Event-Token` or `?et=`), so link holders no longer need an account to buy from the tiers the link unlocks
- `GET /events/{id}/tickets/tiers` for an anonymous viewer holding a granting invitation link now lists the private tiers it unlocks and reports `can_purchase` accordingly

### Changed

- **Breaking (`.env`):** `FEATURE_GOOGLE_SSO` is removed; configure `OIDC_PROVIDERS=google` with `OIDC_GOOGLE_*` instead. The `/version` payload replaces `features.google_sso` with `sso_providers`
- Accounts created through an identity provider can now also set a password, reset it, and change their email

### Fixed

- Guest checkout on a tier restricted by `purchasable_by` (or a membership tier) is now rejected up front with a 403 instead of sending a confirmation email whose link then failed with 403
- A guest invitation link to a private tier no longer 404s at checkout; the four guest endpoints now declare their 403 response

### Removed

- `POST /api/auth/google/login` (superseded by the generic OIDC flow)

## [2.5.1] - 2026-09-02

### Security

- A globally banned email or domain could regain a full, active account by RSVPing to a public event as a guest and then running the password reset flow. Guest-user creation and the password-reset request/redeem paths now enforce the ban, and a rejected guest RSVP no longer leaves a lingering user row behind
- Attacker-controlled questionnaire and event names were rendered unescaped in the questionnaire evaluation/submission admin pages (stored XSS reachable by any organizer against an operator viewing the record); those fields are now escaped
- A file already flagged by the malware scanner could be re-uploaded and kept live, because the second scan collided on the quarantine record and rolled the whole quarantine back. Re-uploads of known-malicious content are now quarantined reliably
- An infected questionnaire-file upload stayed live with its audit stuck at `pending` and no alert, because the quarantine step failed on the file field. Malicious questionnaire uploads are now removed and the operator alert fires
- A public series pass could grant tickets to invitation-only or members-only events, because the coverage gate checked event discoverability (`visibility`) instead of admission type (`event_type`). It now gates on `event_type`
- Cancelled and banned organization members kept read access to `MEMBERS_ONLY` resources; membership is now filtered by status so lapsed and banned members lose access
- Concurrent checkouts by a single buyer could exceed `max_tickets_per_user`; the per-user cap is now counted under the row lock so it holds under concurrency
- Attendee and questionnaire Excel exports embedded attendee-supplied text (guest names, free-text answers) as live spreadsheet formulas (CSV/formula injection); such cells are now neutralized before writing
- A multiple-choice question with several correct options could inflate an automatically-scored questionnaire past its true score and auto-approve admission; each question now contributes at most its own weight and the total is capped at 100%
- Staff holding only `edit_event` could cancel or reopen an event through the edit endpoint, bypassing the `manage_event` gate and its refund/waitlist safeguards. Event status transitions now go exclusively through the `manage_event`-gated endpoint
- A sub-megabyte image with huge pixel dimensions could exhaust worker memory during EXIF stripping; image dimensions are now bounded and the EXIF strip no longer buffers the raster multiple times
- The manual recurring-events generation endpoint honored a client-supplied `until` far past the 52-week generation ceiling; the override is now clamped to that ceiling

## [2.5.0] - 2026-09-01

### Added

- **Per-rate VAT breakdown on attendee invoices**: every attendee-invoice response now carries `has_mixed_vat_rates` and `vat_breakdown` — one net/VAT/gross bucket per VAT rate, summed from the invoice's line items. Since multi-tier carts can mix rates, the invoice's scalar `vat_rate` only ever named the first line's; the invoice PDF and the Django admin no longer present it as the whole document's rate, showing the per-rate buckets instead when the rates differ
- `event_remaining` on `GET /events/{event_id}/my-status`: the event-wide per-user ticket budget shared across all tiers (null when the event sets no cap), present on both response shapes so a first-time buyer gets it too. Multi-tier cart steppers can now cap themselves against the event budget instead of assembling a cart that is rejected at submit

### Changed

- Attendee-invoice totals are now derived rather than stated: `PATCH /organizations/{slug}/attendee-invoices/{invoice_id}` no longer accepts `total_gross`, `total_net`, `total_vat`, `vat_rate` or `discount_amount_total`, recomputing them from `line_items` on every edit that touches the lines. The request schema also rejects unknown fields with a 422 instead of dropping them, so a client still sending a derived total is told rather than getting a 200 that silently ignored it
- Editing a draft invoice with an explicit `null` on a column that cannot be null now returns a 422 naming that field, instead of a generic validation error

### Fixed

- A draft attendee invoice can no longer be issued with header totals that contradict its own line items. `{"total_gross": "1000.00"}` alone used to leave an invoice claiming EUR 1000 over line items summing to EUR 111 — a contradiction visible in a single response now that `vat_breakdown` is exposed — and issuing it turned that into a delivered PDF. Totals are now derived from the lines, and the DRAFT → ISSUED transition is refused for any row whose totals drifted (e.g. one written by a raw database update), so it cannot become a legal document
- Invoice PDFs no longer subtract the discount twice: `total_gross` is already net of the discount, so the discount is now rendered as an informational note beneath the total rather than as an arithmetic row that left the totals column not footing

### Security

- Bumped the transitive dependency `pip` to 26.2.1, resolving PYSEC-2026-3721 / CVE-2026-13346 (mishandled doubly-encoded package URLs from an index allowing writes outside the target directory). It reaches the project via `pip-audit` → `pip-api`

## [2.4.0] - 2026-08-18

### Added

- **Multi-tier checkout**: buyers can now purchase any mix of ticket tiers — including seated and general-admission tiers together — in a single cart, paid through one Stripe session, instead of checking out each tier separately. `POST /events/{event_id}/checkout` (authenticated) and `POST /events/{event_id}/checkout/public` (guest) accept a cart of tier/quantity groups, with per-group pay-what-you-can amounts and a single cart-level discount code applied across every eligible tier
- Public seating-chart metadata now includes per-seat rotation (`seatRotations`), so buyer-facing seat maps render rotated seats exactly as the organizer drew them

### Fixed

- **`max_tickets_per_user` on an event is now enforced across all of its tiers, not per tier**: on events with multiple ticket tiers, a per-tier limit used to override the event-wide limit, so a buyer could purchase up to the per-tier cap *again* on every tier and exceed the event's intended maximum. Both limits now apply independently (whichever is stricter wins). Because the event-level field defaults to `1`, applying this rule as-is would have shrunk existing events that relied on a per-tier override down to a single ticket; a data migration therefore preserves every existing event's effective allowances exactly — each event's cap is materialized onto the tiers that were inheriting it, and the event cap itself is reset to unlimited on events that have tiers. Only newly created events get the new default of one ticket per buyer in total
- Ticket tier sale windows (`sales_start_at` / `sales_end_at`) are now enforced server-side on every purchase, closing a gap where a direct API call to the per-tier checkout endpoint could buy a ticket outside its sale window. Guest checkout enforces the window up front, at cart submission — a closed tier is rejected immediately instead of sending a confirmation email whose link can no longer succeed
- The seat-hold ceiling follows the layered ticket caps: an event-level `max_tickets_per_user` bounds holds directly as before, and when it is unset the sum of the seated tiers' per-user caps applies, so buyers can hold exactly as many seats as they are allowed to buy (events with any uncapped seated tier keep the default ceiling of 10)
- A cart that exceeds a discount code's per-user usage limit is rejected with an error rather than silently applying the discount to fewer tickets than requested, matching the single-tier behavior
- Cart uniformity (single currency, single payment method) is re-verified on the row-locked tiers during checkout, so an organizer edit landing mid-checkout can no longer produce a cart priced under stale assumptions

### Deprecated

- The four per-tier checkout endpoints (`POST /events/{event_id}/tickets/{tier_id}/checkout`, `.../checkout/public`, `.../checkout/pwyc`, `.../checkout/pwyc/public`) are deprecated in favor of the new cart endpoints above; they remain functional for now (since removed, see Unreleased)

### Security

- Bumped the transitive dependency `sqlparse` to 0.6.0, resolving four published CVEs flagged by pip-audit (CVE-2026-71491, CVE-2026-59894, CVE-2026-59893, CVE-2026-54284)

## [2.3.2] - 2026-08-12

### Fixed

- Email headers and CTA buttons now use the brand's vertical purple → crimson gradient (was the superseded diagonal look)
- Destructive-action email buttons (account deletion, ticket cancelled, membership removed/rejected, …) now use the deep crimson `#E4251B`, restoring WCAG AA contrast behind white copy
- Invoice, credit-note, payout, and VAT-report PDFs now use the brand Ink color instead of an off-brand near-black

## [2.3.1] - 2026-08-12

### Changed

- Membership card PDF redesigned onto the ticket PDF's design system: rounded card on lavender paper, cover banner with gradient fallback, member identity row (logo, name, tier, member-since), enlarged centered QR sticker with scan instruction, and the standard legal/"Powered by revel." footer
- Apple and Google Wallet passes (tickets, series passes, and membership cards) now carry a "Powered by Revel" attribution — an Apple back field and a Google links entry pointing at https://letsrevel.io

## [2.3.0] - 2026-08-11

### Added

- **Membership wallet cards**: organization members can add their membership to Apple Wallet or Google Wallet, or download it as a PDF, mirroring the existing ticket wallet experience
  - `GET /me/organizations/{slug}/membership/wallet/apple`, `.../wallet/google`, and `.../membership/pdf`; `apple_pass_available` / `google_pass_available` flags exposed on `GET /me/memberships`
- **Member verification at the door**: staff with `check_in_attendees` can scan a membership card to verify a member's status (active/paused/cancelled/banned) via `GET .../members/verify/{code}` — side-effect-free, so it works even when the member has no ticket
- **Membership cards at event check-in**: the existing ticket check-in endpoint now also accepts a membership-card scan — if the member holds exactly one non-cancelled ticket for the event it is checked in automatically, otherwise staff get a report of the member's tickets so they can scan the right one

### Changed

- **API performance**: dashboard ticket/RSVP/invitation lists and organizer ticket/tier lists are dramatically faster (a redundant `DISTINCT` was costing ~600ms of query planning per request), the OpenAPI schema is now built once per process instead of on every `/api/openapi.json` hit, and `my-permissions` is served from a short-lived cache invalidated immediately when memberships or staff permissions change; Django admin Event pages no longer render every seat/tier/user in inline dropdowns. New `REDIS_SOCKET_CONNECT_TIMEOUT` / `REDIS_SOCKET_TIMEOUT` settings (default 1s) keep a hung Redis from blocking requests
- Wallet passes rebranded to the official brand identity: Apple Wallet passes (tickets and series passes) get a vertical Hearty Purple → Light Crimson gradient background, Google Wallet cards the solid Hearty Purple `#8C3CDD`

### Fixed

- Google Wallet save links no longer break when an organization's logo or event cover art is replaced after the link was issued — passes now embed stable image URLs (`GET /api/organizations/{id}/logo`, `GET /api/events/{id}/cover-art`) that always serve the current image, falling back to a neutral placeholder

## [2.2.0] - 2026-08-11

### Added
- **Google Wallet passes**: Android users get a first-class "add to wallet" experience alongside the existing Apple Wallet pass (PDF remains the universal fallback)
  - `GET /tickets/{ticket_id}/wallet/google` and `GET /series-passes/me/{held_pass_id}/wallet/google` redirect to a signed Google Wallet save link; `google_pass_available` on ticket schemas mirrors the Apple flag
  - Ticket and payment-confirmation emails now show the official Apple/Google "Add to Wallet" badges (localized in all 5 languages), backed by a signed, auth-free Apple pkpass link that works straight from the email client
- **Organizer refunds**: organizers with `manage_tickets` can refund online (Stripe) tickets from the API — full or partial — instead of being redirected to the Stripe Dashboard
  - `POST .../tickets/{id}/refund` (money only), ticket cancel extended to online tiers with an optional `refund_amount`, plus refund-context and event-wide cancellation-refund-preview endpoints
  - Cancelling an event can opt into `refund_tickets` — a background sweep refunds every online ticket and sends staff a summary when it completes; un-cancelling is blocked once refunds start
  - Partial refunds produce amount-aware credit notes with pro-rata VAT, and revenue reports book each refund in the period it succeeded
- **Per-event place of supply**: `Event.is_virtual` and `Event.vat_country_code` override, with the effective VAT country resolved venue city → event city → organization; `vat_country_mismatch` on the event detail warns organizers when local registration or OSS may be needed. Virtual events get their own VAT treatment: EU B2B with validated VAT ID → reverse charge, non-EU → no EU VAT, EU B2C → organizer's rate as interim treatment (flagged on VAT previews and invoices)
- Platform-fee VAT context (`platform_fee_vat_rate`, `platform_fee_reverse_charge`) on the organization admin detail, unblocking the frontend's per-tier net-payout preview
- `timezone` on `MinimalEventSchema`, so dashboard ticket/RSVP lists can render event-local times
- `report_mischarged_attendee_vat` management command — CSV of historical invoices affected by the previous attendee-VAT treatment, for review with a tax adviser

### Changed
- **Admission VAT is now charged where the event takes place**: buyers of physical-event tickets always pay the full gross price at the organizer's rate — EU B2B reverse charge and non-EU zero-rating no longer apply to admission (and a self-declared non-EU billing country no longer buys a discount). VIES validation still runs so a verified buyer VAT ID prints on B2B invoices; historical invoices re-render exactly as issued
- **Stripe Dashboard refunds no longer cancel tickets**: refund and cancel are now orthogonal — a refund issued from the Stripe Dashboard is recorded but leaves the ticket active, and the organizer cancels explicitly. User self-cancel and series-pass flows are unaffected
- Ticket PDFs redesigned for the 2026 rebrand: boarding-pass layout with a tear-off stub carrying the QR, the seat in display type (`Seat C8` / `Row C · Balcony`), and the short ticket ID; brand palette and typography; always a single A4 page
- Apple Wallet passes rebranded to the crimson-pop brand theme
- `GET /api/me/billing` returns `200` with `null` instead of `404` when no billing profile exists

### Fixed
- Pending-ticket notifications no longer show the "Payment Instructions" heading twice when the organizer's instructions start with their own heading (email, in-app, and Telegram)
- Cancellation emails no longer attach a still-scannable Apple Wallet pass for the cancelled ticket; wallet passes and save links are only offered while a ticket is active or pending
- Plain-text ticket-update emails no longer render a broken template tag in place of the tier name

## [2.1.1] - 2026-08-07

### Changed
- Production and development dependencies refreshed across the board (`aiogram`, `django-ninja-extra`, `django-simple-history`, `django-unfold`, the OpenTelemetry stack, `pillow-heif`, `prometheus-client`, `uvicorn`, and the test toolchain). `requests` is now declared explicitly instead of relying on a transitive pull. `stripe` is pinned `<15` and `django-ninja-jwt` `<5.4.5` until their breaking changes are handled in dedicated migrations
- Seeded organizations now get deterministic placeholder logos, so seeded and demo instances render with real imagery instead of blank avatars

### Security
- `h2` floor raised to 4.4.1 (CVE-2026-71554), patching the HTTP/2 client stack used for outbound requests

## [2.1.0] - 2026-08-03

### Added
- **Optional ticket holder names**: `Event.require_ticket_names` flag (default `True` — existing behavior unchanged). When disabled, logged-in buyers check out with zero extra input and anonymous guests need only an email; a nameless cart on a name-requiring event is rejected at request time, before any payment or confirmation email
  - Ticket holder rename endpoints — `PATCH /dashboard/tickets/{id}/guest-name` (ticket owner) and `PATCH /event-admin/{event_id}/tickets/{id}/guest-name` (`manage_tickets`); refused with 409 once the ticket is checked in or cancelled, and clearing the name is only allowed when the event doesn't require names. Renames regenerate the cached PDF and Apple Wallet pass
  - Organizer ticket-list search now matches the holder name (`guest_name`)
- Public `GET /api/organizations/{uuid}` — retrieve an organization by UUID with the same visibility rules and payload as the slug route
- `scrub_stripe_products` management command (`--dry-run` supported) — renames existing Stripe plan Products to generic labels and sweeps connected accounts' catalogs of previously materialized `Ticket: …` / `Season pass: …` Products

### Changed
- **Stripe data minimization**: no organizer-authored content is sent to Stripe in any outbound payload, for all organizers uniformly. Checkout line items use constant `Ticket` / `Season pass` labels (no event, tier, or holder names), membership Products are named `Membership`, and Stripe customers are created without the member's display name (email kept for receipts). Checkout return URLs now carry UUIDs instead of slugs — requires the frontend UUID-route resolver to be deployed first
- Guest RSVP is now email-only — first/last name are no longer required for anonymous RSVPs
- Ticket PDFs hide the guest-name row when the holder name is blank (purchaser identity still shown)

### Fixed
- Registered buyers with blank name fields no longer get their email address stamped on the ticket as holder name (in PDFs, Stripe descriptions, invoices, and staff search) — the name fallback no longer falls through to the email-shaped `username`

### Security
- Dependency floors raised for freshly published CVEs: `aiohttp` ≥ 3.14.3 (CVE-2026-59881, CVE-2026-69243, CVE-2026-69244) and `cryptography` ≥ 50.0.0 (CVE-2026-69247)

## [2.0.0] - 2026-07-31

### Added
- **Enterprise Venue & Seating (Phase 1)**: reserved seating for ticketed venues — pick-your-seat and best-available, with box-office control
  - `PriceCategory` (venue-scoped seat pools) lets a tier price each seat by its painted category — the standard theatre model, via a `category_prices` map. An empty map means one flat `tier.price` for the whole sector; the buyer's zone travels as a `price_category_id` request parameter. On `user_choice` tiers the map must cover every painted category (a clickable-but-unpriced seat is refused at checkout); on `best_available` tiers the keys define which zones the tier may sell from.
  - `SeatHold` — TTL cart holds with takeover-upsert acquisition, so a seat is never double-sold and an abandoned cart releases itself; holds report a `conflict_reason` distinguishing "sold out" from "unavailable"
  - `EventSeatOverride` — per-event box-office hold/kill of individual seats with a reason, without touching the venue layout
  - `VenueSector.kind` plus seat `row_label`/`row_order`/`adjacency_index`, so rows sort and seat neighbours are known (adjacency drives best-available grouping)
  - Public seat-chart, availability, and hold endpoints; organization-admin `PriceCategory` CRUD (deletion refused while any tier prices against the category) and seat overrides under `manage_tickets`
  - Seat-painting operations report which tiers they repriced and which they left unsellable; `?preview=true` returns the identical report without writing
  - Verified under load (hold storms, best-available herds, 40-way same-second purchase races): no double-sold seat, no deadlock, async checkout p95 1.13 s contended / ~100 ms uncontended
- **Membership Subscriptions**: recurring paid memberships, offline or via Stripe Connect
  - Full lifecycle — subscribe, cancel (immediate or at period end), pause, resume, change plan (via Stripe Subscription Schedules), and revive a lapsed membership; price grandfathering with an optional staff force-migrate
  - `MembershipSubscriptionPlan.max_subscriptions` caps concurrent subscriptions (counted live, slots reclaimed on cancel/expiry) and `sales_status` (OPEN/PAUSED) stops member self-service without archiving the plan; the public plan schema exposes `sales_status` and a computed `sold_out`
  - Dunning notifications on failed and 3DS-blocked renewals, refund-triggered auto-cancel, renewal reminders, a nightly Stripe reconcile, per-organization metrics (MRR normalized to monthly), and full audit history
- **Membership Eligibility Pipeline**: a 10-gate eligibility stack for joining an organization, mirroring the event pipeline, on both the free and the paid path
  - Application state machine on `OrganizationMembershipRequest` (PENDING/APPROVED/REJECTED/CANCELLED/COMPLETED) with `GET /me/organizations/{slug}/join-eligibility`, `/apply`, and `/me/applications` list/get/cancel; the legacy `/membership-requests` surface is preserved
  - `/apply` accepts a `plan_id` (tier derived from the plan) and `/subscribe` runs the full gate stack, so a tier can be paid *and* gated by questionnaire or staff approval — previously an unshippable combination. Stripe activation settles the originating application to COMPLETED at the same moment the member goes ACTIVE.
  - Approved-but-unpaid applications older than 30 days are cancelled by a daily sweep
- **Free and lifetime membership plans**: `PeriodUnit.LIFETIME` (non-renewing — never lapses, never reminded, counted as zero recurring revenue) and `SubscriptionPaymentMethod.FREE` (self-serve, no Stripe). Subscribing to a FREE plan activates the membership in one transaction and returns `checkout_url: null`. Plan shape is validated on create and update: FREE ⇒ price 0 and LIFETIME; ONLINE ⇒ price > 0 and never LIFETIME.
- `GET /api/organizations/{slug}/membership-tiers` — public membership-tier listing with resolved `requires_approval` and `questionnaire_id`, nested active plans, and `is_free`. Previously only *plans* were public, so a gated tier with no plan was invisible to prospective members.
- **Granular event visibility settings**: `Event.visibility_settings` — a validated, typed JSON object letting organizers hide the attendee count (`show_attendee_count`), the capacity (`show_capacity`), and the guest list (`show_attendee_list`). Defaults reproduce previous behaviour exactly.
- Spanish (`es`) and European Portuguese (`pt`) locales — the API now serves six languages, each catalog fully translated
- `organization_slug` filter on the public event list, so discovery can be scoped to an organization by slug instead of UUID
- `OrganizationQuestionnaire` responses now carry `tiers` and `is_organization_default`, so the admin can see which membership tiers a questionnaire actually gates (it previously reported "Not assigned" for every one)
- Admin action to requeue a `FAILED` referral payout — a failed transfer was previously a dead end with the referrer's money stranded
- `make seed` ships three fully laid-out showcase venues (theatre, comedy club, music hall) with materialized seats, tiers in every seat-assignment mode, and sold tickets

### Changed
- **Breaking** (`Event`): `address_visibility` and `public_pronoun_distribution` are no longer top-level fields on `EventBaseSchema`, `EventEditSchema`, `EventCreateSchema`, or `TemplateEditSchema`. Both live inside the nested `visibility_settings` object, the latter renamed to `show_pronoun_distribution`. Values and defaults are unchanged. Note the asymmetry for old clients: `TemplateEditSchema` forbids extra fields and returns 422, while `EventEditSchema` silently ignores them. Requires a coordinated frontend update.
- **Breaking** (error responses): the declared 400 schemas across 49 endpoints now match what those endpoints actually return. 39 declarations were wrong — 26 endpoints declared `ResponseMessage` while producing `{detail}` or an eligibility body, and 16 declared only `ValidationErrorResponse`. Endpoints that can return more than one shape now declare a union (e.g. `EventUserEligibility | ErrorDetail`), rendered as `anyOf` in OpenAPI. No runtime behaviour changed — only the declarations — but generated clients will see new error types.
- **Breaking** (ticket tiers): the `RANDOM` seat-assignment mode is removed; existing rows are migrated to `BEST_AVAILABLE`. Clients sending `random` will be rejected.
- `GET /events/{id}/pronoun-distribution` no longer returns 403 to non-privileged callers — it returns 200 with an empty distribution and null totals, matching every other visibility gate. Hiding attendee counts also hides the pronoun distribution, since per-pronoun counts sum back to the head count.
- Stripe Checkout return URLs for memberships now land on `/org/{slug}/membership` instead of the organization landing page, removing a redirect hop immediately after payment
- Beta Docker images can be published from a pull request by applying a label, with only one open PR able to claim the beta tag at a time

### Fixed
- Attendee-visibility rebuilds are serialized per event with an advisory lock. Concurrent checkouts on the same event deadlocked in Postgres (observed five times under a 30-user load test), leaving stale visibility flags behind; any ticket rush could trigger it.
- Deleting an account no longer fails for anyone involved in a referral. A user who held a referral code, referred someone, or merely signed up with a code could not be deleted: the endpoint returned 200 and burned the token while the background task died on a `ProtectedError`. The inactive-account sweep also isolates failures per user instead of aborting the whole run.
- `GET /api/account/referral/stripe/verify` no longer returns a 500 when the stored Stripe account is inaccessible or has been deleted
- `GET /api/telegram/botname` no longer leaks an HTTP session on every cache miss (the source of the recurring "Unclosed client session" errors in production logs)
- `make seed` no longer sweeps tickets it did not create. Seeding a database that already held bootstrap fixtures rolled random payment statuses over every ticket, cancelling some and silently un-sold-out the sold-out demo event.

### Removed
- `Event.address_visibility` and `Event.public_pronoun_distribution` columns (see the breaking note above)
- `TicketTier` `RANDOM` seat-assignment mode

### Security
- **GDPR export hardening**: the personal-data export is now built from an explicit allowlist rather than auto-discovery, so every relation carries a deliberate include/exclude decision. Unmapped relations are denied by default, and a guard test keeps it that way as new models are added. Exports are now scoped more tightly to the requesting user's own data.
- `pymdown-extensions` bumped to 11.0.1 (CVE-2026-61632)
- `pyasn1` bumped to 0.6.4 (CVE-2026-59885 / CVE-2026-59886)

## [1.72.1] - 2026-07-17

### Added
- **Admin panel overhaul** (staff-facing): richer list views, filters, and field coverage across all apps
  - Missing enum filters added (event status/visibility, ticket-tier price type/visibility/payment method, payment refund status, poll result timing, notification read/unread); unbounded dropdown filters replaced with autocomplete filters
  - Payment refund lifecycle (`refund_status`, refund amount, Stripe refund id, failure reason) now visible read-only; ticket money/audit fields organized into read-only fieldsets; ticket-tier lists show price, availability, and sales configuration
  - `Legal` and `SiteSettings` now use singleton admin pages with a browsable, revertable change history
  - Telegram `AccountOTP` (secret hidden) and `EmailVerificationReminderTracking` registered read-only for support triage
  - User page gains read-only referral-code and global-ban inlines; notifications show per-channel delivery status inline; file-upload questions manageable from the questionnaire page
  - User list: organization owners marked with 👑 plus an owner filter, name-first columns, `mailto:` email links

### Changed
- Admin changelists no longer issue per-row queries (~30 admins optimized with `select_related`/annotations); high-volume tables paginate at 50 rows without full-table counts

### Fixed
- Payment admin change page no longer returns a 500 (`expires_at` was rendered as editable despite being a non-editable field)

### Security
- Admin participation summaries now escape organizer-controlled event/organization names (admin-only stored XSS)
- Organization ownership transfer in the admin restricted to superusers; payment base amounts (`amount`, `currency`, `platform_fee`) made read-only

## [1.72.0] - 2026-07-16

### Added
- **RSVP Notes**: organizers can opt in per event (`accept_rsvp_notes`, off by default) to accepting a short plain-text note (≤500 chars) with RSVPs — e.g. dietary info or "arriving late"
  - `POST /events/{id}/rsvp/{answer}` accepts an optional `{note}` body; each submission overrides the stored note (omitted/empty clears it), and the note is returned in the RSVP response, `GET /my-status`, and the user's RSVP list
  - Guest RSVPs carry the note through the confirmation email; if the organizer disables notes before the guest confirms, the note is dropped without failing the confirmation
  - Staff `RSVP_CONFIRMATION`/`RSVP_UPDATED` notifications include the note, and note-only changes now trigger `RSVP_UPDATED` (previously only status changes did)
  - Event-admin RSVP create/update accept `note` regardless of the flag, for offline/phone RSVPs
  - `accept_rsvp_notes` propagates from a series template to future unmodified occurrences

## [1.71.2] - 2026-07-16

### Added
- Demo bootstrap data now ships with cover art: `bootstrap_events` attaches bundled, metadata-stripped images to both demo organizations and 11 events, generating thumbnails (150×150 and 1200×630 social) synchronously so demo data is complete without a Celery worker. Files are stored under deterministic `cover-art/bootstrap/` paths, so repeated bootstraps (e.g. the nightly demo reset) reuse the existing files instead of re-uploading.

### Fixed
- Saving a model with an already-stored image (e.g. editing an organization or event with a logo/cover) no longer writes a re-encoded duplicate of the image to storage on every save — EXIF stripping now runs only for fresh uploads.

## [1.71.1] - 2026-07-15

### Security
- Upgraded anyio 4.9.0 → 4.14.2 (transitive via `httpx`/`openai`) to patch `GHSA-82r6-8w77-94w6` (TLS certificate spoofing via IDNA 2003 host-name matching) and `GHSA-5p39-cfhj-2xmp` (process-pool workers blocking indefinitely on undrained stderr).

## [1.71.0] - 2026-07-14

### Changed
- Online checkout is now a two-step flow that no longer serializes concurrent buyers of the same ticket tier: the checkout call **reserves** (creates the PENDING tickets/`Payment` rows and returns `reservation_id` + `requires_payment: true`), and the client then POSTs `/reservations/{id}/checkout-session` to obtain the Stripe URL. The ticket-tier/series-pass lock is released before the ~2.5s Stripe call, unblocking same-tier purchases during an on-sale rush. Applies to batch tickets (authenticated and guest, fixed-price and pay-what-you-want) and series passes; session creation is idempotent per reservation, and abandoned reservations are reclaimed by the existing expired-payment cleanup.

### Fixed
- Clearing an optional buyer field (e.g. VAT ID), the currency, or the discount-code text on a draft invoice via `PATCH /organization-admin/{slug}/attendee-invoices/{invoice_id}` no longer fails with a 500 — a `null` value is now coerced to an empty string, so organizers can save the edit instead of seeing "Failed to update invoice".

### Security
- Upgraded httplib2 0.22.0 → 0.32.0 (transitive via `django-google-sso`) to patch `PYSEC-2026-3444`.

## [1.70.0] - 2026-07-13

### Added
- Membership tiers now carry a persistable display order: a new `PATCH /organization-admin/{slug}/membership-tiers/reorder` endpoint sets the order, `display_order` is exposed on the tier schema, and newly created tiers append at the bottom — enabling drag-to-reorder in the org-admin UI. Existing tiers are backfilled in their current alphabetical order on deploy.
- Organization subscription-policy fields `membership_grace_period_days` and `membership_refund_policy` are now exposed on the org-admin detail and edit schemas, so the org-admin UI can display and edit them. Changing them requires the `manage_subscriptions` permission (consistent with the rest of the subscription management surface); staff with only `edit_organization` cannot alter subscription policy.
- The public organization schema (`OrganizationRetrieveSchema`) now includes `membership_refund_policy`, so prospective and active subscribers can read the refund policy before requesting or paying for a membership (the grace period stays admin-internal).
- Public organization-token preview (`GET /organizations/tokens/{token_id}`) now includes the inviting organization's `organization_name`, `organization_slug`, `organization_logo_url`, and the granted `membership_tier_name`, so the pre-claim join page can show which organization (and tier) is inviting.
- Public event-token preview (`GET /events/tokens/{token_id}`) now includes `event_name`, `event_slug`, `organization_slug`, `event_start`, and `event_cover_url`, so the pre-claim join page can render the event instead of "Join undefined".

### Changed
- Any organization staff member can now list members (`GET /organization-admin/{slug}/members`); this previously required the `manage_members` permission, so staff who could already create RSVPs on behalf of a user had no way to look them up.
- Public token previews (`GET /events/tokens/{token_id}` and `GET /organizations/tokens/{token_id}`) now return **410 Gone** with a machine-readable `reason` (`expired` or `used_up`) plus minimal display fields for tokens that exist but are no longer servable, instead of a generic 404 — so the join pages can distinguish an expired invitation from a used-up one. A 404 is now returned only for genuinely unknown token ids.

### Fixed
- Search results no longer contain duplicates when the search term matches on a multiplying relation (e.g. tags): an event with 3 matching tags used to appear 3× in events, event-series, organization, dashboard, and questionnaire listings.
- Membership request approval and rejection notifications are no longer silently dropped — approved and rejected applicants now receive their in-app/email notification (the notification context previously failed schema validation).
- Organization staff granted the relevant permissions can now use org-admin routes that previously denied every non-owner staff member regardless of their grants: deleting organization resources (requires `edit_organization`) and managing discount codes (requires `manage_tickets`). Revenue & VAT report endpoints are now explicitly owner-only.
- Attendees can now change or withdraw their RSVP on a full event: a `yes → no`/`maybe`, a `maybe → no`, or a new decline are no longer rejected with `event_is_full` — capacity is only enforced on seat-claiming (a new `yes`) writes. Freeing a seat this way triggers waitlist processing for the next person in line.
- `PUT /organization-admin/{slug}` now echoes the full admin representation (the same schema as `GET`), so a successful edit returns every updated field — including the subscription-policy and billing/VAT fields it previously omitted — instead of forcing a follow-up `GET`.

### Security
- Upgraded Django 5.2.15 → 5.2.16 to patch three known vulnerabilities (`PYSEC-2026-2090`, `PYSEC-2026-2091`, `PYSEC-2026-2092`).
- Upgraded click 8.2.1 → 8.4.2 to patch `PYSEC-2026-2132`.

## [1.69.0] - 2026-07-09

### Changed
- Runtime upgraded to Python 3.14 (from 3.13); Docker images, CI, and local setup now target 3.14.

### Fixed
- `reset_events` management command now deletes held series passes before tearing down the organization, so the reset no longer fails on lingering pass holds.

## [1.68.0] - 2026-07-09

### Added
- **Series Passes (season tickets)**: organizers can sell a single pass covering every event in an event series, with pro-rata pricing — `price − passed_events × pro_rata_discount` (clamped at 0), purchasable while at least 2 covered events remain.
  - `SeriesPass` product on an event series (price, pro-rata discount, online/offline/free payment methods, visibility, sales window, optional holder cap), linked to one existing ticket tier per covered event; pass purchases consume that tier's capacity.
  - Purchase materializes a per-event ticket for every future covered event, all-or-nothing under capacity locks; online passes use a single Stripe checkout with the price split penny-exact across events, honoring each tier's VAT rate.
  - Public API: `/series-passes/*` (list, quote, checkout, my-passes, PDF and Apple Wallet downloads). Admin API: `/event-series-admin/{series_id}/passes/*` (CRUD, tier links, holders, offline confirmation, cancellation).
  - Organizers can extend a pass to later-added events (endpoint or inline `series_pass_links` on event create/update); active holders get the new event's ticket free of charge.
  - Cancelling a covered event refunds each holder's share of that event; cancelling a whole pass refunds all remaining events and releases capacity. Holders cannot self-cancel individual pass tickets.
  - Pass-level PDF and Apple Wallet pass with the covered-events list; new `series_pass_purchased` / `series_pass_extended` notifications (de/fr/it), replacing per-ticket emails for pass purchases.
  - Attendee/ticket listings can filter by origin (`?source=pass|direct`) and ticket schemas expose the originating `series_pass`.

### Changed
- **Breaking**: check-in endpoint path renamed from `POST /event-admin/{event_id}/tickets/{ticket_id}/check-in` to `.../tickets/{code}/check-in` — the parameter is now a string code accepting either a plain ticket UUID or a `series:<uuid>` series-pass QR payload.

### Fixed
- Duplicating an event (and materializing recurring-series occurrences) now shifts `waitlist_cutoff_date` along with the other date fields instead of copying the template's absolute timestamp — copies no longer start with an already-closed waitlist or fail validation when duplicated to an earlier date.

## [1.67.1] - 2026-07-07

### Fixed
- IP-based geolocation no longer returns garbage results or logs parser warnings under concurrent requests: each worker thread now gets its own IP2Location database handle instead of sharing one non-thread-safe file cursor.
- Admins are no longer pinged on Discord when a guest account is created — the new-user notification now fires only for real user signups.

## [1.67.0] - 2026-07-01

### Added
- Branded HTML emails for messages that were previously plain-text only: guest RSVP and ticket confirmations, attendee invoice / credit-note / platform-fee / referral-payout delivery emails, and the scheduled revenue report.

### Changed
- **Let's Revel rebrand**: every outbound email and generated PDF document (invoices, credit notes, payout statements, tickets, revenue/VAT report) restyled to the new Let's Revel brand — purple→crimson gradient with the logo header on emails, and the Nata Sans typeface embedded in PDFs. Tickets keep the organizer's own colors, adding only a subtle "Powered by let's revel." footer.
- Email sender display name is now `Let's Revel <revel@letsrevel.io>` (address unchanged).

### Fixed
- The GDPR data-export "failed" notifications (to the user and to admins) now render as proper branded HTML instead of an unstyled, envelope-less fragment.

## [1.66.1] - 2026-06-29

### Fixed
- Recurring events now honor the recurrence rule's timezone, generating DST-correct occurrences; a data migration re-anchors existing non-UTC series so their times no longer drift across daylight-saving boundaries.
- The dashboard RSVP list can now be filtered by multiple statuses at once.
- Telegram: banned users are blocked from interacting with the bot, and the bot's `/unsubscribe` now actually stops notifications instead of leaving per-type settings still delivering.
- Financial documents are no longer silently lost: payout statements and attendee invoices record when their email was sent, surface delivery errors in the admin, retry undelivered emails via a sweep, and mark documents with no possible recipient as terminally undeliverable instead of re-sending forever.
- A failure sending one referrer's payout statement or email no longer aborts the rest of the payout batch.

### Security
- Bumped `python-engineio` and `python-socketio` to clear newly disclosed CVEs.

## [1.66.0] - 2026-06-23

### Added
- **`bootstrap_admin` management command**: an interactive first-run command for self-hosted instances that creates the initial superuser — with its `username` pinned to the email, matching accounts created through the public API — and the first organization (proposing an editable slug), then prints the admin-panel and frontend URLs derived from settings (`BASE_URL`/`ADMIN_URL`/`FRONTEND_BASE_URL`). Preferred over the stock `createsuperuser`, which lets username and email diverge.

## [1.65.0] - 2026-06-22

### Added
- `is_open_ended` flag on events: organizers can mark an event as having no fixed end. `end` is still set (defaulting to start + 24h) and used internally for ICS generation, Wallet expiry, and the "upcoming"/"event ended" gates; the flag is a display signal for the frontend (e.g. render "Ongoing", hide the end time). Settable on events and on recurring-series templates, where it propagates to existing occurrences.

### Security
- `revenue_report_cadence` is now owner-only on organization updates. It was writable via `PUT /organization-admin/{slug}` under the staff-grantable `edit_organization` permission; a non-owner attempting to change the cadence now gets a `403` (no-op submissions of the current value still pass).

## [1.64.1] - 2026-06-22

### Added
- French (`fr`) is now an accepted value for the user's preferred language in the profile and language-update endpoints, matching the languages already configured for the site.

## [1.64.0] - 2026-06-21

### Added
- **Revenue & VAT reporting**: a full financial-reporting suite for organizers, all driven by one tax-precise engine so every view reconciles.
  - Downloadable **revenue & VAT report** (org-admin `POST /organization-admin/{slug}/revenue-report`, poll via `GET /organization-admin/{slug}/revenue-reports/{id}`): a ZIP bundling an XLSX (Summary + Transactions) and a PDF (per-VAT-rate table, refunds, net taxable turnover). Aggregates online (Stripe) and offline/at-the-door payments per currency and per VAT rate; refunds attributed to the period they occurred. Cached and reused unless `?refresh=true`.
  - **Scheduled delivery**: per-org `revenue_report_cadence` (`NONE`/`QUARTERLY`/`MONTHLY`) emails the just-closed period's report ZIP to the org `billing_email` and owner; computed in the org's timezone, skips empty periods.
  - **Live org financials** endpoint `GET /organization-admin/{slug}/revenue`: per-event revenue, sortable (`sort=revenue|event_start`), period-filtered (`year` + optional `month`/`quarter`), with currency switching (`available_currencies`, `?currency=`).
  - Per-event revenue endpoint now reports VAT detail and tracks both online and offline ticket refunds.
- **Self-hosting support**: the backend now boots and runs on a self-hosted box without ClamAV, Telegram, or the full geo dataset, with feature flags to tailor a deployment.
  - `FEATURE_MALWARE_SCAN` (default on) — when off, uploads skip the ClamAV scan and are marked clean.
  - `FEATURE_TELEGRAM` (default on) — when off, Telegram delivery is dropped and the linking endpoints 404.
  - `FEATURE_ORGANIZATION_CREATION` (default on) — when off, `POST /organizations/` returns 403 for non-staff (single-org instances); staff/superusers bypass.
  - Cities-CSV fallback to a bundled `worldcities.mini.csv` so a fresh container no longer crash-loops on the city-load migration.
  - `provision_stripe_webhooks --format json` for machine-readable webhook setup, and a new self-hosting documentation section.
- **Feature flags in `GET /version`**: the anonymous version endpoint now returns a `features` object (`organization_creation`, `telegram`, `google_sso`, `llm_evaluation`) so clients can hide gated UI instead of letting users hit a 403/404.
- **Event schedule / timeline**: organizers can author an ordered list of display-only sessions (title, markdown description, relative start offset, optional duration/location, `is_required` badge) via `PUT /event-admin/{event_id}/schedule`; exposed on the event detail and copied verbatim on event duplication/recurrence.
- **Scheduled announcements**: send an announcement at a future absolute time or relative to event start/end (auto-shifts when the event moves); adds a `SCHEDULED` status plus `/schedule` and `/unschedule` endpoints, delivered by a background sweep.
- **Resend announcements to new sign-ups**: an event announcement can be re-delivered to attendees who join after the first send, until the event ends, without double-notifying.
- **Immediate transactional emails**: payment- and ticket-related notifications (`PAYMENT_CONFIRMATION`, `TICKET_CREATED`, `TICKET_CANCELLED`, `TICKET_REFUNDED`) now bypass the digest and deliver immediately on the user's enabled channels.
- Event `timezone` (resolved IANA string, UTC fallback) exposed on the event list and detail schemas, and an `audience` descriptor on the public announcement schema.
- Admin moderation: staff can now delete offensive food items, and offensive food-item names are blocked at creation across all languages (new `moderation` app).
- Admin ticket list is now sortable, and shows the discount code applied to each ticket.
- Questionnaire submissions now expose `requires_evaluation`.

### Changed
- Email digest overhauled: grouped by human-readable type label, each item carrying a body, timestamp, and a "View details" link, restyled to match the transactional emails.
- Observability flag renamed `ENABLE_OBSERVABILITY` → `FEATURE_OBSERVABILITY`; the old env var still works as a deprecated alias for one release.
- **Breaking** (per-event revenue endpoint `GET /event-admin/{event_id}/revenue`): now returns `EventFinancialsSchema` — `refunded` renamed to `refunds`, `paid_ticket_count` removed (derive from `sold_count - refunded_count`, and `sold_count` now also counts later-refunded/cancelled sales), and VAT detail (`net_taxable`, `vat`, `rate_buckets`) added. Requires a coordinated frontend update.

### Fixed
- Event times in notifications and emails are now always rendered in the event's own timezone.
- New ticket tiers now appear at the bottom of the list instead of the top.
- Questionnaire/poll shuffling is now stable per viewer across page reloads (still varies between users) instead of re-randomizing on every load.
- Creating a discount code with a duplicate code now returns a clear 409 instead of an opaque 500.
- Discount codes that have never been used are hard-deleted; used codes are deactivated to preserve history.
- Reduced redundant 4xx log noise while ensuring 500 tracebacks are captured.

### Removed
- The on-check-in notification (`TICKET_CHECKED_IN`) is no longer sent — the holder is already at the event.

## [1.63.1] - 2026-06-13

### Fixed
- `SiteSettings`/`Legal` singletons (django-solo) are now cached, eliminating a per-request N+1 (one request was issuing 160+ identical `SiteSettings` queries) that made status-update and bulk-notification flows slow.

### Security
- Bumped `tornado` to 6.5.7 to clear CVE-2026-49854.

## [1.63.0] - 2026-06-11

### Added
- **Stripe webhook hardening**: multiple signing secrets (`STRIPE_WEBHOOK_SECRETS`, CSV) so secrets can be rotated without downtime; a `StripeWebhookEvent` log providing DB-level idempotency against redeliveries; explicit event dispatch; and a daily pruning job. Invalid signatures now fail closed with a 403 instead of a 500.
- Stripe API version pinned (`STRIPE_API_VERSION`) for predictable behaviour, with a `charge.refunded` compatibility fix.
- `provision_stripe_webhooks` management command to set up Stripe webhooks.
- The platform host's own Stripe account can be bound to a single organization (superuser admin actions), enabling the host to sell tickets directly.

### Fixed
- Duplicate Stripe webhook deliveries now correctly replay idempotent task dispatches instead of being silently dropped.
- Organization admin now exposes the social-media fields from `SocialMediaMixin`.

## [1.62.7] - 2026-06-10

### Fixed
- `get_cached_user_location` no longer caches the volatile IP-derived location fallback; only the stable city-preference lookup is cached. Previously, a volatile IP (VPN, mobile, hotel) could pin "Nearest First" event sorting to the wrong city for up to one hour.

## [1.62.6] - 2026-06-10

### Fixed
- `download_ip2location` now correctly extracts the `.BIN` database from the ZIP archive delivered by ip2location.com; the file was previously saved as raw ZIP bytes, causing every IP lookup to raise `struct.error` (silently swallowed), so "Nearest First" event sorting never worked in production.

## [1.62.5] - 2026-06-10

### Fixed
- `loki_logs.py` `--status-code` and `--user-id` flags now use structured metadata label filters, matching the single-render JSON format introduced in 1.62.4; they previously line-grepped the old double-rendered blob and returned no results.
- `user_id` is now bound to the structlog context on successful JWT authentication (`I18nJWTAuth`, `OptionalAuth`), so all log lines emitted during an authenticated API request — including `request_finished` and unhandled-exception logs — are attributable to the user and filterable in Loki via `--user-id`.

## [1.62.4] - 2026-06-10

### Fixed
- Client IP is now resolved from `X-Real-IP` (set by Caddy from the Cloudflare-resolved visitor IP) across request logging, geolocation middleware, and impersonation audit; the previous `X-Forwarded-For`-first derivation was incorrect for this reverse-proxy stack.
- Structlog JSON was double-rendered: the outer wrapper's `event` field contained the real log as an escaped JSON string, so `status_code` and `user_id` were never filterable in Loki. Logs are now single-render JSON.

## [1.62.3] - 2026-06-10

### Added
- `scripts/loki_logs.py` — operator CLI for querying production logs from Loki via Grafana's datasource-proxy API; supports filtering by service, log level, status code, user ID, request/trace ID, and grep patterns without exposing Loki publicly.

### Fixed
- Celery worker logs are now single-line structlog JSON (`CELERY_WORKER_HIJACK_ROOT_LOGGER = False`); previously Celery's text banner wrapped each log line, breaking JSON parsing and mislabelling stream levels in Loki.
- `generate_thumbnails` management command no longer enqueues thumbnail tasks for non-image uploads (audio, video, documents), eliminating a persistent flood of `ThumbnailGenerationError` failures in the Celery results backend.

### Security
- `GET /api/questionnaires/{id}` had no permission check, allowing any authenticated user to read the full admission answer key (`is_correct`, weights, `min_score`, `reviewer_notes`, `llm_guidelines`) for any public or unlisted organization's questionnaire. Now requires org admin permission, matching sibling routes.
- `GET /api/questionnaires/` was similarly unscoped; results are now limited to organizations the caller administers.
- Multiple-choice admission-gate bypass: selecting every option for a single-answer question scored full marks and auto-approved `AUTOMATIC` gates, because `allow_multiple_answers=False` was enforced only in `clean()` which `bulk_create` skips. Submissions now reject more than one option on single-answer questions at the service layer.
- DRAFT poll detail endpoint no longer leaks unpublished questions and options to any user knowing the UUID when visibility was `PUBLIC` or `UNLISTED`; hidden from non-staff until the poll is published.

## [1.62.2] - 2026-06-09

### Fixed
- Event-series notification links pointed at the admin route (`/org/{slug}/series/{slug}`) instead of the public page (`/events/{slug}/series/{slug}`), producing dead links in the "series followed" (staff) and "series events generated" (follower) notifications. They now resolve to the correct public series URL.

## [1.62.1] - 2026-06-08

### Added
- Referral admin now supports full create / edit / delete, so staff can manually record a referral win when the referred user never used the referrer's link. `referrer` stays auto-derived from the referral code; double-referrals and referrals that already have payouts remain protected.

### Security
- Patched dependency CVEs: Django `5.2.14` → `5.2.15` (stays on the 5.2 LTS line), PyJWT `2.12.1` → `2.13.0`, and pip `26.1.1` → `26.1.2`.

## [1.62.0] - 2026-06-02

### Added
- **Event Cancellation Reason**: organizers can attach an optional reason when cancelling an event
  - Accepted on `POST /actions/update-status/{status}` (up to 1000 chars) only when transitioning to `cancelled`; automatically cleared when un-cancelling so a stale reason can't resurface on a later re-cancel
  - Included in the `EVENT_CANCELLED` notification (in-app / email / Telegram) and returned on event list + detail responses
  - Readable only by attendees — ticket holders, confirmed `YES` RSVPs, and event staff/owners; merely-invited or anonymous users receive `null`

### Changed
- German (`de`) translations refreshed — standardized colon gendering and harmonized terminology

### Fixed
- Event-cancellation notifications were never delivered: a missing `refund_available` context key caused the validator to silently reject every `EVENT_CANCELLED` notification (in-app / email / Telegram). They now send correctly, including refund availability.

## [1.61.0] - 2026-05-28

### Added
- **Questionnaire & Poll Duplication**: organizers can deep-copy a questionnaire or a poll as a starting point instead of rebuilding every question by hand
  - `POST /api/questionnaires/{org_questionnaire_id}/duplicate` clones an organization questionnaire — all sections, questions, options, and their intra-questionnaire dependencies — into a new **DRAFT** questionnaire in the same organization; pass `copy_associations: true` to also link the copy to the template's events and event series (unattached by default). Requires `create_questionnaire` on the organization
  - `POST /api/polls/{poll_id}/duplicate` clones a poll and its wrapped questionnaire into a new **DRAFT** poll, copying visibility, result timing, anonymity, vote-change policy, and membership-tier restrictions while resetting the lifecycle (status and open/close timestamps). `staff_anonymous`/`public_anonymous` — normally immutable after creation — may be overridden on the copy. Requires `manage_polls` on the organization
  - Votes, submissions, answers, evaluations, and uploaded files are never copied

### Security
- Organization-admin resource reads (`GET /organization-admin/{slug}/resources` and the by-id endpoint) now require organization staff; previously any authenticated user could read another organization's private/staff-only resources and their signed file URLs
- Questionnaire submissions now reject multiple-choice options that don't belong to the question they're paired with, closing an admission-gate bypass that let crafted option IDs inflate the evaluation score into an auto-approval
- Anonymous rate limiting now trusts only the proxy-supplied client IP (`NUM_PROXIES`, default `1`), so a forged `X-Forwarded-For` header can no longer evade login, registration, and other anonymous throttles
- Hard-blacklisted users can no longer reclaim a staff-granting organization invitation token to regain access after being banned
- Quarantined (malware-flagged) uploads are now stored behind the protected, signed-URL media path instead of being publicly downloadable from `/media/`; staff download them via a signed link in the admin
- Event-update notifications no longer disclose a changed venue address (old or new value) to recipients not permitted to see the event's address
- The Telegram "Join Waitlist" action now applies the same event-visibility scoping and full eligibility check as the web API, so users can no longer waitlist (and reserve capacity on) events they aren't eligible for or can't see

## [1.60.0] - 2026-05-26

### Added
- **Event Bookmarks**: users can privately bookmark events to find them again later, without signing up or affecting eligibility
  - New `POST`/`DELETE /api/events/{event_id}/bookmark` endpoints — bookmarking returns `201` for a new bookmark or `200` if it already existed; unbookmarking is idempotent and works even for events you can no longer see
  - New `is_bookmarked` field on event list and detail responses
  - New `bookmarked` facet on `GET /api/dashboard/events`; bookmarked **unlisted** events surface here even though they stay hidden from discovery listings
  - Searchable **Bookmarks** section in the admin

### Fixed
- Concurrent identical "get-or-create" requests (e.g. rapidly clicking bookmark, or racing tag / food-item / billing-profile creation) no longer risk a 500: the shared race-protection helper now also recovers from the `ValidationError` that `full_clean()` raises when a competing row was committed first, not just `IntegrityError`

## [1.59.0] - 2026-05-25

### Added
- **Polls**: a new `polls/` app wrapping the questionnaire pipeline with poll-specific concerns (audience, lifecycle, anonymity, result visibility). A `Poll` is 1:1 with a `Questionnaire` and votes are stored as `QuestionnaireSubmission` rows
  - New `/api/polls/` endpoint group: list, detail, results, create, patch, open, close, reopen, delete, vote, withdraw
  - New `manage_polls` permission (JSONField-backed, no migration)
  - `polls.close_polls_due` Celery beat task auto-closes due polls every minute (row-locked to serialize close-vs-vote races)
- **Top Organizations by Traction**: admin-dashboard leaderboard of the 10 organizations that reached the most distinct users in the last 12 months (an RSVP of yes/maybe **or** an active/checked-in/pending ticket counts; a user is counted once per organization), shown as a horizontal bar chart plus a ranked table linking to each organization's admin page

### Changed
- Several API errors now return more accurate HTTP statuses: cancelling an already-cancelled ticket returns **409** (was 400), missing billing info returns **422** (was 400), and file-validation errors return **422** (was 400)
- Contact-form notifications delivered over **Telegram** no longer include the message subject or preview (Telegram chats are not end-to-end encrypted); recipients are prompted to open Revel for the full message. Email and in-app notifications are unchanged

### Fixed
- Celery tasks dispatched while handling an HTTP request are now deferred to `transaction.on_commit`, eliminating intermittent `DoesNotExist` errors when a worker picked up a task before the request's transaction had committed
- The nightly `expire_subscriptions_past_grace` task no longer crashes with `InvalidCursorName` under PgBouncer transaction pooling; server-side cursors are disabled when running behind PgBouncer

## [1.58.0] - 2026-05-21

### Added
- **Advanced Waitlist Management**: configurable, batched, time-limited waitlist offers, opt-in per event via `Event.waitlist_time_window`. When capacity opens, a batch of waitlisted users (FIFO or lottery) is offered spots with an expiry deadline, and those spots are reserved during the window so non-waitlist users can't take them
  - New `Event` fields: `waitlist_time_window`, `waitlist_batch_size`, `waitlist_cutoff_date`, `waitlist_cutoff_window`, `waitlist_lottery_mode`
  - New `WaitlistOffer` model with a partial-unique constraint on `(event, user)` for pending offers, plus admin offer-management endpoints
- `EventUserEligibility.reason_code` — stable machine-readable `ReasonCode` enum mirroring the human-readable `reason` string; clients should switch on `reason_code` instead of matching localized prose
- `WaitlistOfferSchema.user` serializes as a nested `MinimalRevelUserSchema` (id, name, email, …) instead of a bare UUID, so admin UIs can render organizers' offers without a follow-up lookup

### Changed
- Admin manual-create and reactivate waitlist-offer endpoints accept a payload-provided `expires_at` even when `event.waitlist_time_window` is not configured globally. Previously both endpoints unconditionally returned 400 in that case; they now only 400 when neither the event nor the payload defines an expiry. The endpoints still default to `now + event.waitlist_time_window` when the global window is set and the payload omits `expires_at`.

### Fixed
- Waitlist processing no longer cascades into auto-reoffering a user whose offer was just revoked. The processor now excludes users with REVOKED offers in addition to PENDING; admin revoke is a soft-skip until the offer is reactivated or a manual offer is issued. EXPIRED users stay eligible (normal batch-timeout lifecycle).

## [1.57.0] - 2026-05-19

### Added
- **Reserved slug tokens**: `Organization` creation is rejected when the name slugifies to a reserved token — a hardcoded set of platform-critical entries (`admin`, `api`, `www`, `revel`, …) unioned with a DB-managed `ReservedSlugToken` soft list (seeded with abuse patterns like `demo`, `test`, `foo`) editable from the Django admin. Enforced in `create_organization`; messages localized in EN/IT/DE

## [1.56.0] - 2026-05-18

### Added
- **Self-Served Email Change**: Authenticated users can change their email via a JWT-confirmation flow
  - `POST /account/email-change-request` requires the current password and sends a single-use confirmation link to the new address (proof of control)
  - `POST /account/email-change-confirm` swaps `email` + `username`, blacklists every outstanding JWT for the user (email is an identity primitive), and returns a fresh token pair so the confirming device stays signed in
  - Both old and new addresses receive completion emails; the old address also receives an in-flight notice with a masked rendering of the new address
  - Google-SSO accounts and same-email or already-taken targets are rejected with clear 400s; globally-banned targets silent-no-op (mirrors verification flow)

## [1.55.0] - 2026-05-18

### Added
- `is_recurring: bool` on `EventSeriesInListSchema` and `EventSeriesRetrieveSchema`, resolved via a single subquery annotation (no N+1)

### Fixed
- Event/organization invitation tokens created with `duration=0` ("Never expires" in the frontend) now correctly persist `expires_at=None` instead of `timezone.now() + timedelta(0)` (effectively expiring immediately)
- Unhandled exceptions in the API, the Django admin, and middleware now emit full tracebacks to Loki — previously several layers were silently dropping `exc_info`, leaving production 500s un-debuggable

### Changed
- `cleanup_email_logs` Celery task is now scheduled daily at 04:30 UTC

## [1.54.0] - 2026-05-15

### Added
- `GET /organization-admin/{slug}/plans` — list every membership-subscription plan across an organization in one request, with optional `is_active` filter
- `tier_name` resolved on `PlanSchema` so admin UIs can render the plan-to-tier link without a client-side join

## [1.53.0] - 2026-05-15

### Added
- **Membership Subscriptions — Phase 1 (OFFLINE)**: Staff-managed recurring memberships with full lifecycle
  - `MembershipSubscriptionPlan`, `MembershipSubscription`, and `MembershipPayment` models with denormalized organization, partial-unique constraint on non-terminal status per `(user, org)`, and `dateutil.relativedelta` period arithmetic (handles month-end edges)
  - New `manage_subscriptions` permission (owner ✓, staff ✓ default, member ✗)
  - Staff endpoints: plan CRUD per tier, subscription create/list/get + lifecycle (cancel/pause/resume), record payment, record-only refund
  - Member endpoints: `GET /me/membership-subscriptions`, `GET /me/organizations/{org_id}/subscription`
  - `post_save` signal syncs `OrganizationMember.status + tier` from the subscription; never creates members, leaves `BANNED` alone
  - Daily Celery beat task `events.expire_subscriptions_past_grace` transitions `ACTIVE → PAST_DUE → EXPIRED` past `Organization.membership_grace_period_days` (default 7)
  - New `Organization.membership_grace_period_days` and `Organization.membership_refund_policy` fields
- `GET /organization-admin/{slug}/subscriptions/{sub_id}/payments` — paginated payment history per subscription (newest first)
- `occurred_at` on `MembershipPaymentSchema` lets staff backfill OFFLINE payments with the real payment date; anchors `period_start` / `period_end` math when set
- `GET /me/memberships` — unified, paginated endpoint that surfaces every `OrganizationMember` for the caller, inlining the most recent non-terminal subscription per org when one exists
- `organization_name`, `organization_slug`, and `organization_logo_url` resolved on `MySubscriptionSchema` so member dashboards can render a usable card without N+1 org lookups
- `GET /organization-admin/{slug}/event-series/{series_id}/template-event` — admin endpoint that returns the `EventDetailSchema` for a series' template event (the public detail route filters out templates by design)

### Security
- Bumped `urllib3` to patch a transitive vulnerability

## [1.52.3] - 2026-05-11

### Fixed
- `TicketTierUpdateSchema`, `DiscountCodeCreateSchema`, and `DiscountCodeUpdateSchema` now validate `currency` against the same supported list (`Currencies` whitelist) already enforced on create; previously clients could set unsupported currencies via update or discount endpoints, bypassing the ECB/frankfurter rate coverage

## [1.52.2] - 2026-05-10

### Security
- Bumped Django to 5.2.14

## [1.52.1] - 2026-05-08

### Added
- **Organization Contact Method**: Each org can now choose `none` / `email` / `form` for inbound contact
  - `Organization.contact_method` field; `email` and `form` require a verified `contact_email`
  - `POST /organizations/{slug}/contact` — public contact endpoint (verified-email auth, throttled). Submission is delivered as a single transactional email to the org's verified mailbox with `From: noreply@`, `Reply-To: <sender>`; staff also receive an in-platform `ORG_CONTACT_MESSAGE_RECEIVED` notification (default `IN_APP + TELEGRAM`, gated on `edit_organization`)
  - `contact_email` resolves on public org schemas only when `contact_method=email` and the address is verified; `contact_email_verified` removed from public surfaces (still visible to admins)
  - Changing `contact_email` to a new (unverified) address automatically forces `contact_method=none` so the resolver invariant holds

### Fixed
- In-app, Telegram, and email templates for `ORG_CONTACT_MESSAGE_RECEIVED` now render the full message body (sender, subject, preview, admin link); previously only the title showed because channel templates were missing

## [1.51.0] - 2026-04-28

### Changed
- Admin-panel authorization tightened: "Impersonate user" is now restricted to superusers; sensitive organization fields are read-only for non-superuser staff

## [1.50.1] - 2026-04-28

### Fixed
- `notify_organization_created` is now editable and visible in the `SiteSettings` admin (the field existed on the model but was missing from the admin `fieldsets`)

## [1.50.0] - 2026-04-25

### Added
- **Recurring Events**: First-class recurring event series with rolling-window materialization
  - `RecurrenceRule` model — frequency, interval, weekdays, monthly params, boundaries; emits RFC 5545 `RRULE` strings via `python-dateutil`
  - `EventSeries` extensions: `template_event`, `recurrence_rule`, `exdates`, `auto_publish`, `generation_window_weeks`, scheduling control
  - Each occurrence is a real materialized `Event` (independent tickets, payments, capacity) duplicated from the template, with `PROPAGATABLE_FIELDS` whitelist for safe template edits
  - 7 new admin endpoints: create recurring series, edit template with propagation, update recurrence, cancel occurrence, manual generate, pause/resume
  - Daily Celery beat task drives the rolling-window generation
  - Single digest `SERIES_EVENTS_GENERATED` notification per batch instead of one notification per generated occurrence
  - `GET /organization-admin/{slug}/event-series/{series_id}` returns the full admin `EventSeriesRecurrenceDetailSchema`
  - `GET /organization-admin/{slug}/event-series/{series_id}/drift` returns the IDs of future occurrences that no longer match the current `RRULE` (cadence-change drift), excluding manually-modified and cancelled ones
- **User-Initiated Ticket Cancellation & Refunds**: Per-tier opt-in self-service cancellation with snapshotted refund policy
  - `TicketTier.allow_user_cancellation`, `cancellation_deadline_hours`, and `refund_policy` (tiered % by hours-before-event + flat fee)
  - `refund_policy_snapshot` immutably written onto each `Ticket` at purchase time so policy changes do not retroactively affect issued tickets
  - `GET /events/tickets/{id}/cancellation-preview` — refund-policy windows + live quote for the caller's ticket
  - `POST /events/tickets/{id}/cancel` — self-service cancel for free, offline, at-the-door, and online (Stripe) tickets. Returns `409 CancellationBlockedErrorSchema` with a stable `code` when not permitted (already cancelled, checked-in, event started, past deadline, etc.)
  - Public `TicketTierSchema` now exposes `allow_user_cancellation`, `cancellation_deadline_hours`, and `refund_policy` so buyers see the cancellation terms before purchase
  - `Payment.refund_amount`, `refund_status`, `refunded_at`, `stripe_refund_id`, and `refund_failure_reason` fields
  - `Ticket.cancelled_at`, `cancelled_by`, `cancellation_source`, and `cancellation_reason` fields

### Changed
- Stripe `charge.refunded` webhook now matches refunds per-`Payment` via a 5-branch strategy (existing `stripe_refund_id`, metadata `ticket_id`, unambiguous exact amount, full-intent sweep, ambiguous → log-only) — previously cascaded across all payments sharing a `PaymentIntent`
- `TICKET_CANCELLED` notifications now branch headline copy on `cancellation_source` (user-initiated / organizer / stripe_dashboard) across in-app, Telegram, and email
- Refund notifications now report `payment.refund_amount` when set, instead of the full `payment.amount` (fixes partial-refund UX lies)

### Fixed
- Stripe Connect refunds no longer fail with 502: `_issue_stripe_refund` now passes `stripe_account=org.stripe_account_id` for direct charges
- Admin `cancel` and `mark-refunded` actions now record `cancelled_at`, `cancelled_by`, `cancellation_source=ORGANIZER`, and optional `cancellation_reason`; `mark_ticket_refunded` also populates `payment.refund_amount`, `refund_status=SUCCEEDED`, and `refunded_at`
- Admin `POST/PUT /ticket-tier` accepts a nested `refund_policy` end-to-end (previously `Decimal` leaves in the nested JSON caused `full_clean()` to raise)
- Recurring-event tier duplication previously dropped `allow_user_cancellation`, `cancellation_deadline_hours`, `refund_policy`, `seat_assignment_mode`, `max_tickets_per_user`, `vat_rate`, `display_order`, `restrict_visibility_to_linked_invitations`, and `restrict_purchase_to_linked_invitations` on every generated occurrence — `_duplicate_ticket_tiers` now introspects `_meta.concrete_fields` with an explicit exclusion list

## [1.48.1] - 2026-04-17

### Fixed
- Unbanning a user now clears the stale `BANNED` `OrganizationMember` row that the ban created. The membership transitions to `CANCELLED` (not `ACTIVE`, to avoid implicitly re-granting prior membership privileges), so the org and its events become visible again. If another blacklist entry still covers the user in the org, the `BANNED` status is preserved.

## [1.48.0] - 2026-04-15

### Added
- Discord admin-ping channel (`DISCORD_ADMIN_WEBHOOK_URL`) for new-user and new-organization events. The new-user Discord ping is PII-free (count only, skipped for guest signups); the new-organization Discord ping includes org name + owner email
- `SiteSettings.notify_organization_created` flag to gate new-organization admin pings
- New-user Pushover ping now includes the referrer's email (when present) and a running user count; new-organization Pushover ping includes owner email + running org count

### Fixed
- Event duplication now copies `address_visibility`, `requires_full_profile`, `public_pronoun_distribution`, `max_tickets_per_user`, `venue`, `location_maps_url`, and `location_maps_embed`; potluck items are duplicated as host suggestions (no assignee/created_by)
- Daily exchange-rate fetch no longer crashes: switched to `https://api.frankfurter.dev/v1` (the old URL was returning 301 and breaking the Celery task)
- `first_name`, `last_name`, and `preferred_name` whitespace is now stripped at save time (and via `StrippedString` in `ProfileUpdateSchema`)
- `EventSeries` notification suppression during recurring-event batch materialization is now thread-safe: replaced a thread-unsafe signal disconnect/reconnect with `ContextVar`-based suppression so concurrent requests no longer interfere with each other's notifications

## [1.47.0] - 2026-03-31

### Added
- **Attendee Invoicing**: Organizations can now generate invoices for ticket buyers on their behalf, with three modes: NONE (default), HYBRID (draft + manual issue), and AUTO (generate + send immediately)
- VAT preview endpoint for checkout (`POST /events/{event_id}/tickets/vat-preview`) with buyer-specific VAT calculation and VIES caching (Redis, 30-minute TTL)
- `AttendeeInvoice` and `AttendeeInvoiceCreditNote` models with per-org sequential numbering
- Buyer-facing invoice listing and download endpoints (`/dashboard/invoices`)
- Org admin endpoints for managing attendee invoices: list, detail, edit draft, issue, delete draft, download
- Credit notes auto-generated on Stripe refund webhooks; draft invoices deleted on refund

## [1.46.0] - 2026-03-25

### Added
- **UNLISTED Visibility**: Organizations and events can now be set to UNLISTED — accessible via direct link but hidden from browse/search listings

### Fixed
- Timezone formatting in event displays
- `depends_on_option` validation on questionnaire questions
- Resource org scoping to prevent cross-org resource access

### Changed
- Platform fees switched to VAT-exclusive semantics (VAT added on top of fee rather than extracted from gross)

## [1.45.1] - 2026-03-24

### Fixed
- Ticket PDF and Apple Wallet pass generation now uses optimized images, reducing file size and generation time

## [1.45.0] - 2026-03-24

### Added
- **Fine-Grained Tier Restrictions**: Ticket tiers can now restrict visibility and purchase access to users whose invitation links to that specific tier (`restrict_visibility_to_linked_invitations`, `restrict_purchase_to_linked_invitations`)
- Invitations now support a many-to-many `tiers` field for tier-linked access
- `public_pronoun_distribution` flag on events — controls whether pronoun distribution statistics are visible to non-staff attendees

## [1.44.1] - 2026-03-23

### Fixed
- Follower notifications (`NEW_EVENT_FROM_FOLLOWED_ORG`/`NEW_EVENT_FROM_FOLLOWED_SERIES`) no longer sent for non-public events

## [1.44.0] - 2026-03-23

### Added
- **Referral System — Full Launch**: Complete referral program with Stripe auto-payouts
  - `UserBillingProfile` model for referrer billing details (VAT ID, address, self-billing agreement)
  - Referrer Stripe Connect onboarding endpoints
  - Monthly payout calculation task aggregating net platform fees per referral
  - Stripe auto-transfers with self-billing invoice (Gutschrift) for B2B referrers or payout statement for B2C
  - Minimum payout threshold with automatic rollover of below-threshold amounts
  - User-facing payout listing and statement download endpoints
- Dashboard hides invitations for events the user has already accepted
- Audio file uploads now support `.m4a` format
- DiscountCode registered in Django admin panel
- Hourly periodic task to flush expired JWT tokens

### Fixed
- Referral payouts skip processing when billing profile has empty required fields

### Changed
- Events sorted newest-first in admin panel
- Fixed reverse import dependency in admin module

## [1.43.0] - 2026-03-20

### Added
- Expired or fully-used invitation tokens now return **410 Gone** with distinct messages ("expired" vs "used up") instead of 404, enabling contextual frontend guidance
- Single-answer questionnaire questions can now have multiple options marked as correct — selecting any correct option earns full points

### Fixed
- Questionnaire retake allowed immediately when `can_retake_after` is None or zero
- `check_in_starts_at` and `check_in_ends_at` exposed on `EventDetailSchema`
- Billing endpoints now return 422 (not 500) when `billing_address` or `billing_email` is null

## [1.42.3] - 2026-03-19

### Added
- **Referral System — Foundation**: `ReferralCode` and `Referral` models, admin registration, referral settings (revenue share %, min payout, payout day)

### Fixed
- `billing_name` field added to organizations for legal entity invoicing (auto-populated from VIES when available)

## [1.42.2] - 2026-03-17

### Fixed
- `max_attempts` field added to questionnaire create schema (was missing, causing validation errors)
- Questionnaire update schema refactored for consistency

## [1.42.1] - 2026-03-17

### Fixed
- `location_maps_url` max length increased from 200 to 2048 to accommodate long Google Maps URLs

## [1.42.0] - 2026-03-11

### Added
- **Full VAT Support**: Complete VAT handling for ticket sales and platform fees, with per-tier VAT rate overrides, EU B2B reverse charge, and VIES integration
- `requires_evaluation` flag on `OrganizationQuestionnaire` — allows questionnaires that collect data without gating access
- Invitation emails now use the event's custom `invitation_message` with safe string interpolation (`{user_name}`, `{event_name}`, etc.)
- Pending invitees (unregistered emails) now receive notification emails with event details

### Fixed
- `ticket_tier_id` made optional on event tokens for ticketed events (was incorrectly required)
- Maximum text answer length bumped from 500 to 1000 characters

## [1.41.2] - 2026-03-10

### Fixed
- Cancelled tickets no longer count toward the eligibility check that skips re-evaluation for existing ticket holders

## [1.41.1] - 2026-03-08

### Changed
- Event duplication now uses date as slug suffix (e.g., `my-event-2026-03-08`) instead of sequential numbers

### Fixed
- XLSX export generation fixed (incorrect column mapping)

## [1.41.0] - 2026-03-07

### Added
- **XLSX Exports**: Event attendees, ticket holders, and member lists can now be exported as `.xlsx` spreadsheets

## [1.40.0] - 2026-03-05

### Added
- Event list filtering by `requires_ticket` flag

## [1.39.0] - 2026-03-05

### Added
- **Discount Codes**: Organizations can create discount codes with percentage or fixed-amount discounts, scoped to events/series/tiers, with usage limits and validity windows
- Feature flags for LLM-based questionnaire evaluation (`FEATURE_LLM_EVALUATION`) and Google SSO (`FEATURE_GOOGLE_SSO`)

## [1.38.5] - 2026-03-03

### Security
- Tightened staff management: prevent privilege escalation via staff self-promotion
- Hardened guest user checkout flow validation

## [1.38.4] - 2026-02-28

### Security
- Additional security patches and minor cleanup

## [1.38.3] - 2026-02-26

### Fixed
- Logging hotfix for production stability

## [1.38.2] - 2026-02-26

### Changed
- Improved logging infrastructure with structured JSON output and context enrichment

### Security
- Added Bandit (Python security linter) checks to CI pipeline

## [1.38.1] - 2026-02-25

### Fixed
- Guest users now receive an email activation link (instead of automatic activation) when requesting a password reset

## [1.38.0] - 2026-02-25

### Added
- **Global Banning System**: Platform-wide bans by email, domain, or Telegram username — auto-deactivates matching users with signal-based enforcement
- Codecov.io integration for test coverage tracking

## [1.37.3] - 2026-02-23

### Security
- XSS defense-in-depth hardening across notification templates and user-generated content rendering

## [1.37.2] - 2026-02-23

### Fixed
- Better traceback logging in failed notification tasks
- Improved HTML escaping in notification content

### Changed
- Bumped transitive dependencies

## [1.37.1] - 2026-02-23

### Fixed
- Newline handling in Telegram system notifications

## [1.37.0] - 2026-02-22

### Added
- **System Announcements**: Platform administrators can broadcast announcements to all active users via a dedicated admin UI, with optional guest inclusion and batched async delivery

## [1.36.3] - 2026-02-22

### Fixed
- Dropped `.iterator()` in ticket file cache cleanup task (was causing issues with queryset evaluation)

## [1.36.0] - 2026-02-16

### Added
- **Ticket File Caching**: generated PDF and pkpass files are now persisted on the Ticket model with content-hash-based invalidation, avoiding regeneration on every download
- PDF download endpoint (`GET /tickets/{id}/pdf`) with signed-URL redirects
- Daily cleanup task for cached ticket files of past events
- MkDocs documentation site

### Changed
- Replaced OpenAI SDK with Instructor's `from_provider()` for vendor-agnostic structured LLM output in questionnaire evaluation
- Consolidated evaluator class hierarchy from 6 classes to 3 with dedicated LLM settings module

## [1.35.1] - 2026-02-15

### Fixed
- Follower notifications (`NEW_EVENT_FROM_FOLLOWED_ORG`/`NEW_EVENT_FROM_FOLLOWED_SERIES`) now receive email notifications (previously restricted to in-app only)
- `display_order` field exposed on `TicketTierSchema` with proper ordering

## [1.35.0] - 2026-02-14

### Added
- `price_paid` override support for PWYC ticket confirmation and check-in endpoints
- `ConfirmPaymentSchema` for typed optional `price_paid` payload on confirm endpoint

### Changed
- Removed dead `TicketService` class, `EventManager.create_ticket()`, and related methods (all traffic uses `BatchTicketService`)

## [1.34.4] - 2026-02-13

### Fixed
- Telegram authorization bypass edge case

## [1.34.3] - 2026-02-13

### Fixed
- Apple Wallet pass layout: venue name as field label with address as value, compact date header includes time, org name as primary field label

## [1.34.2] - 2026-02-13

### Added
- Expiry date on Apple Wallet passes

## [1.34.1] - 2026-02-13

### Fixed
- Apple Wallet pass address and price resolution
- Apple Wallet pass date display formatting

## [1.34.0] - 2026-02-13

### Added
- **Questionnaire Summary Endpoint**: `GET /{org_questionnaire_id}/summary` returning submission counts by status, score statistics (avg/min/max), and multiple-choice answer distributions with optional event/series filtering
- **Per-Event Questionnaire Scoping**: Questionnaires can now be scoped to specific events
- **Ticket Tier Ordering**: Support for ordering ticket tiers

## [1.33.0] - 2026-02-11

### Added
- Safe reboot check endpoint for zero-downtime deployments

## [1.32.0] - 2026-02-10

### Added
- **Maintenance Banner**: Configurable maintenance banner on `SiteSettings` with message, severity, `scheduled_at`, and `ends_at` fields
- Banner exposed via `GET /version` as optional `banner` object (null when inactive)
- Banner rendered on admin dashboard with severity-based styling
- Automatic hiding when `maintenance_ends_at` is in the past

## [1.31.13] - 2026-02-10

### Fixed
- Telegram delivery channel now automatically added to notification preferences when user links their Telegram account

## [1.31.12] - 2026-02-08

### Fixed
- Potluck list queryset now uses `include_past=True` to show potluck items for past events

## [1.31.11] - 2026-02-05

### Fixed
- Telegram messages longer than 4096 characters are now truncated to stay within Telegram API limits

## [1.31.10] - 2026-02-05

### Fixed
- At-the-door ticket payments now treated as RSVPs
- Telegram notification titles properly escaped to avoid formatting issues

## [1.31.9] - 2026-02-04

### Changed
- Updated dependencies and removed unused packages

## [1.31.8] - 2026-02-04

### Added
- Organization admin list view now shows event count, member count, and Stripe connection status

## [1.31.7] - 2026-02-03

### Added
- Atomic create-and-claim potluck endpoint for creating and claiming a potluck item in a single request

### Changed
- Consolidated Celery tasks into fewer modules for better organization

### Fixed
- Local ClamAV Docker image configuration

## [1.31.5] - 2026-02-01

### Added
- Improved GDPR user data export using `ProtectedFile` with automatic cleanup task

## [1.31.4] - 2026-01-30

### Fixed
- Timezone inconsistency in notification emails where event start time showed "UTC" but end time showed correct event timezone (e.g., "CET")
- `get_formatted_context_for_template()` now preserves pre-formatted datetime fields instead of overwriting them with UTC-based reformatting

### Changed
- Added `__str__` methods to 26 models missing them (common, questionnaires, events apps)
- Added `select_related()` to admin querysets for `QuarantinedFileAdmin` and `QuestionnaireEvaluationAdmin` to avoid N+1 queries

## [1.31.3] - 2026-01-27

### Added
- `video/webm` MIME type support in questionnaire file upload schema for audio questions

## [1.31.2] - 2026-01-27

### Fixed
- Event questionnaire service edge cases for submission handling
- Admin panel layout improvements in questionnaire and accounts admin

## [1.31.1] - 2026-01-26

### Changed
- Refactored Celery task error handling in `common/tasks.py` for email and Telegram tasks
- Moved file deletion logic out of announcement service into dedicated task

## [1.31.0] - 2026-01-25

### Added
- **Organization Announcements**: New `Announcement` model with targeting options:
  - Target all members, specific membership tiers, staff only, or event attendees
  - Draft and sent status workflow with `sent_at` timestamp
  - `past_visibility` flag for controlling visibility to new members
  - `recipient_count` tracking
- Announcement service with `send_announcement()` and recipient calculation
- Organization admin endpoints: `POST/GET/PUT/DELETE /announcements`
- Event-specific announcements via `event` FK on Announcement model
- Announcement notification templates for email, Telegram, and in-app

## [1.30.2] - 2026-01-23

### Fixed
- N+1 queries in `EligibilityService` by adding proper prefetch for organization members
- RSVP notification now excludes the user who performed the action (self-notification prevention)
- Added `timezone` field to `City` model via migration `0004_add_city_timezone.py`

### Changed
- Refactored benchmark commands into modular structure under `management/commands/benchmark/`
- `user_preferences_service.py`: Added location caching, improved city change handling

## [1.30.1] - 2026-01-23

### Added
- Performance testing framework with Locust in `tests/performance/`
- `bootstrap_perf_tests` management command for setting up performance test data
- `common/middleware/testing.py` with `TestingMiddleware` for performance tests
- `common/testing.py` utilities for performance test client

### Fixed
- N+1 queries in eligibility service prefetch operations

## [1.30.0] - 2026-01-22

### Added
- Silk debug skill (`.claude/skills/silk-debug/SKILL.md`) for profiling analysis
- Notification dispatcher service in `notifications/service/dispatcher.py` for bulk operations
- Expanded seeder with modular components under `management/commands/seeder/`

### Changed
- Rewrote `seed.py` command with improved data generation
- Optimized dashboard and my_status query performance

## [1.28.0] - 2026-01-21

### Added
- `POST /tickets/{id}/unconfirm` endpoint to reverse confirmed tickets back to pending
- `price_paid` field on `Ticket` model for tracking PWYC offline payment amounts
- `EventQuestionnaireSubmission` renamed from generic questionnaire submission for clarity

### Fixed
- Race condition in checkout ticket count using atomic database operations
- Capacity checking reworked with proper locking in `batch_ticket_service.py`

### Changed
- `TicketService.checkout()` now returns accurate ticket counts
- Venue capacity can now be `None` (unlimited) via migration `0044`

## [1.27.0] - 2026-01-21

### Changed
- Minor linting refactors across codebase
- `FollowService` optimizations for query efficiency

## [1.26.0] - 2026-01-20

### Added
- `GET /events/{id}/pronoun-distribution` endpoint returning attendee pronoun statistics
- `pronouns.py` service module with `get_pronoun_distribution()` function
- Admin panel version display in dashboard template
- Profile picture thumbnails in user admin

### Changed
- Split `events.py` controller into `event_public/` module with separate files:
  - `attendance.py`, `details.py`, `discovery.py`, `guest.py`, `tickets.py`

## [1.25.4] - 2026-01-19

### Fixed
- User model refresh from database after profile picture upload in `accounts/controllers/account.py`

## [1.25.3] - 2026-01-19

### Fixed
- File field refresh from database in `common/utils.py` after thumbnail generation

## [1.25.2] - 2026-01-19

### Fixed
- Questionnaire submission response schema in `questionnaires/schema.py`
- Moved submission transform logic from controller to schema layer

## [1.25.1] - 2026-01-18

### Fixed
- libmagic crash in Docker by adding `libmagic1` to Dockerfile

## [1.25.0] - 2026-01-18

### Added
- **Following System**: Users can follow organizations and event series
  - `OrganizationFollow` and `EventSeriesFollow` models in `events/models/follow.py`
  - Notification preferences per follow (`notify_new_events`, `notify_announcements`)
  - `is_archived` soft-delete flag for unfollow without losing history
  - `FollowService` with follow/unfollow/list operations
  - `GET/POST /organizations/{slug}/follow`, `GET/POST /series/{slug}/follow` endpoints
  - Notifications for new events from followed orgs/series
- **User Profile Enhancements**:
  - `bio` text field and `profile_picture` image field on `RevelUser`
  - `profile_picture_preview` and `profile_picture_thumbnail` generated derivatives
  - `PUT /account/profile-picture` endpoint for upload
- **Thumbnail Generation System**:
  - `common/thumbnails/` module with `ThumbnailService` and configuration
  - `generate_thumbnails` management command for batch processing
  - Automatic thumbnail generation on file upload via signals
- **File Upload Questions**:
  - `FileUploadQuestion` model in questionnaires
  - `QuestionnaireFile` model for storing uploaded files
  - Audio, video, document, and image file type support with MIME validation
  - File upload controller endpoints
- **Signed URLs**:
  - `common/signing.py` with URL signing for protected file access
  - `SignedURLConfig` for configurable expiry and validation
- **Event Gate**: `requires_full_profile` flag on Event model

### Changed
- Protected file fields now use `ProtectedFileField` from `common/fields.py`
- Added `docs/PROTECTED_FILES_CADDY.md` documentation

## [1.23.0] - 2026-01-15

### Added
- **Post-Event Feedback Questionnaires**:
  - `FeedbackService` in `events/service/feedback_service.py`
  - Event-linked feedback questionnaire assignments
  - Automatic feedback request notifications after event ends
- **Admin Impersonation**:
  - `ImpersonationLog` model in `accounts/models.py` for audit trail
  - `ImpersonationService` with `start_impersonation()` and `end_impersonation()`
  - Admin action to impersonate users with confirmation dialog
  - `impersonate_confirm.html` template in admin
  - JWT tokens include impersonation metadata

## [1.22.0] - 2026-01-15

### Fixed
- `depends_on_option_id` resolution in questionnaire question and section creation
- Questionnaire service now properly validates conditional dependencies
- Improved questionnaire admin interface with better option handling

## [1.21.2] - 2026-01-14

### Fixed
- Email greeting changed from `user.first_name` to `user.display_name` across all templates
- Address visibility in notification context for events
- Membership granted notification templates improved with organization link

## [1.21.1] - 2026-01-14

### Added
- Mailpit integration for local email testing (replaces MailHog)
- `compose.yaml` for local development with Mailpit
- Dashboard calendar endpoint tests in `test_dashboard_calendar.py`

### Changed
- Split `events/admin.py` into separate modules under `events/admin/`:
  - `base.py`, `blacklist.py`, `event.py`, `organization.py`, `preferences.py`, `ticket.py`, `venue.py`
- Renamed `docker-compose-dev.yml` to `docker-compose-ci.yml`

## [1.21.0] - 2026-01-14

### Changed
- Major dependency upgrades in `pyproject.toml` and `uv.lock`
- Filter improvements in `events/filters.py`

## [1.20.4] - 2026-01-14

### Changed
- **Major test file refactoring** for maintainability:
  - Split `test_event_admin_controller.py` (2813 lines) into focused test modules
  - Split `test_event_controller.py` (1522 lines) into `test_event_controller/` package
  - Split `test_organization_admin_controller.py` (2492 lines) into modules
  - Split `test_questionnaire_controller.py` (2305 lines) into modules
  - Split `test_batch_ticket_service.py`, `test_event_manager.py`, `test_stripe_service.py`
- **Bootstrap command refactoring**:
  - Split `bootstrap_events.py` (2249 lines) into `bootstrap_helpers/` modules
- **Model file splitting**:
  - Split `event.py` model into `invitation.py`, `potluck.py`, `rsvp.py`, `ticket.py`
- Added file length check to CI via `scripts/check-file-length.sh`

## [1.20.3] - 2026-01-13

### Changed
- Split `events/schema.py` (2026 lines) into `events/schema/` package with modules:
  - `blacklist.py`, `dietary.py`, `event.py`, `invitation.py`, `misc.py`, `organization.py`, etc.
- Split `stripe_service.py` into `stripe_service.py` (checkout) and `stripe_webhooks.py`
- Split `event_service.py` into focused modules including `calendar_utils.py`, `dietary.py`, `duplication.py`
- Split `event_manager.py` into `event_manager/` package with `gates.py`, `manager.py`, `service.py`

## [1.20.2] - 2026-01-13

### Fixed
- Questionnaire notification signals wrapped in `transaction.on_commit()` to prevent race conditions
- Automatic questionnaire evaluation now only triggers for `AUTO` or `HYBRID` evaluation modes

## [1.20.0] - 2026-01-13

### Added
- **Organization Blacklist System**:
  - `Blacklist` model with email and optional fuzzy name matching
  - `BlacklistService` with `add_to_blacklist()`, `remove_from_blacklist()`, `check_blacklisted()`
  - Admin endpoints: `GET/POST/DELETE /organizations/{slug}/blacklist`
  - Whitelist request workflow for blacklisted users to request access
  - Blacklist notifications (approval, rejection, creation)
  - Telegram bot callbacks for whitelist request actions

## [1.19.0] - 2026-01-12

### Added
- Location map URLs: `google_maps_url` and `apple_maps_url` fields on Event
- `address_visibility_message` field for custom address visibility text
- `GET /organizations/{slug}/members` endpoint for admins to list members
- Membership info (`member_since`, `tier`) added to RSVP and Ticket schemas

## [1.18.1] - 2026-01-11

### Fixed
- `event.start` used as fallback when `event.apply_by` is not set in eligibility checks

## [1.18.0] - 2026-01-10

### Added
- `apply_by` deadline field on Event model for invitation requests and questionnaire submissions
- Application deadlines now separate from event start time
- Eligibility gate checks `apply_by` before `start`

## [1.17.2] - 2026-01-10

### Fixed
- Questionnaire notification improvements with permission-based filtering
- Updated German (`de`) and Italian (`it`) translation files

## [1.17.1] - 2026-01-09

### Fixed
- Bootstrap data for conditional questionnaires in `bootstrap_events.py`

## [1.17.0] - 2026-01-09

### Added
- **Conditional Questions and Sections**:
  - `depends_on_option` FK on `Question` and `Section` models
  - Questions/sections only shown when specified option is selected
  - `WAIT_FOR_INVITATION_APPROVAL` step in eligibility flow for pending invitation requests

## [1.16.3] - 2026-01-07

### Fixed
- Tasks now triggered manually after batch ticket creation (signals weren't firing for bulk_create)
- `last_login` timestamp updated when JWT tokens are generated

## [1.16.1] - 2026-01-07

### Fixed
- Added `manual_payment_instructions` to ticket tier create/edit schema

## [1.16.0] - 2026-01-06

### Added
- `max_submission_age` field on Questionnaire for time-limited submissions
- Questionnaire ownership validation improvements

### Changed
- Default LLM backend changed from `OPENAI` to `SANITIZING` for safety

## [1.15.0] - 2026-01-05

### Added
- Markdown support in questionnaire `question_text` and `section_description` fields
- Improved questionnaire admin interface with markdown preview

### Changed
- Questionnaire notification templates updated with clearer formatting

## [1.14.0] - 2025-12-28

### Added
- `members_exempt` boolean flag on organization questionnaires
- `resanitize_markdown` management command for re-processing existing markdown content
- `{% markdown %}` template tag for rendering markdown in templates

### Changed
- **Security**: Replaced `bleach` with `nh3` library for HTML sanitization
- Removed deprecated `_html` suffix attributes from models (now computed dynamically)
- Refactored Makefile to use `uv` instead of pip

## [1.13.5] - 2025-12-19

### Fixed
- Email addresses now lowercased at registration in `account_service.py`

## [1.13.4] - 2025-12-16

### Fixed
- Event token creation with invitation payload properly serialized

## [1.13.3] - 2025-12-12

### Changed
- Version bump only (no code changes)

## [1.13.2] - 2025-12-12

### Added
- Batch ticket support for guest checkout flow
- Signal handlers for ticket creation improved

## [1.13.1] - 2025-12-12

### Added
- Social fields on Organization model:
  - `instagram_handle`, `twitter_handle`, `linkedin_url`, `facebook_url`, `bluesky_handle`, `website_url`

## [1.13.0] - 2025-12-12

### Added
- **Venue and Seating System**:
  - `Venue` model with organization FK, location (PostGIS Point), capacity, address
  - `VenueSector` model for logical areas (e.g., "Balcony", "Floor") with polygon shapes
  - `VenueSeat` model with label, row/number, position coordinates, accessibility flags
  - `venue`, `sector`, `seat` FKs added to `Ticket` and `TicketTier` models
  - `seat_assignment_mode` enum on TicketTier: `NONE`, `RANDOM`, `USER_CHOICE`
  - Unique constraint: one seat per event (prevents double-booking)
- **Batch Ticket Purchase**:
  - `BatchTicketService` for multi-ticket checkout with seat selection
  - `PaymentBatchSession` model for tracking batch payments
  - Guest name support via `guest_name` field on Ticket
- **Venue Admin**:
  - `VenueAdmin`, `VenueSectorAdmin`, `VenueSeatAdmin` in admin panel
  - Inline sectors and seats in venue admin
- **Seating Validation**:
  - Point-in-polygon validation for seat positions within sector shapes
  - Seat deletion blocked if active tickets exist for future events

### Changed
- Test fixtures now use `LocMemCache` instead of Redis flush for parallel test support
- `MD5PasswordHasher` used in tests for faster user creation (~100x speedup)

## [1.12.1] - 2025-12-02

### Fixed
- Email 'to' field always used (never cc/bcc) in notification dispatcher
- Admin actions added for resending verification and password reset emails

## [1.12.0] - 2025-12-01

### Added
- `PUT /account/language` endpoint for updating user language preference independently

## [1.11.0] - 2025-12-01

### Added
- `attendees_only` visibility option for event resources
- `address_visibility` field on Event: `public`, `attendees_only`, or `hidden`

## [1.10.0] - 2025-11-30

### Added
- **Apple Wallet Pass Generation**:
  - `wallet/` app with `ApplePassGenerator` class
  - `apple_pass_available` property on Ticket model (checks config)
  - `TicketWalletController` with `GET /tickets/{id}/wallet/apple` endpoint
  - pkpass attachments automatically included in ticket creation emails
  - Settings: `APPLE_WALLET_PASS_TYPE_ID`, `APPLE_WALLET_TEAM_ID`, `APPLE_WALLET_CERT_PATH`, etc.
- `TicketQuerySet` and `TicketManager` with `with_event()`, `with_tier()`, `with_user()`, `full()` methods

## [1.9.0] - 2025-11-29

### Added
- `POST /events/{id}/duplicate` endpoint for event duplication
- `PUT /events/{id}/slug` endpoint for modifying event slug
- Removed unique constraint on organization-event name combination

### Fixed
- Ambiguous `past_event` parameter behavior in dashboard filters

## [1.8.1] - 2025-11-28

### Fixed
- Metrics (`/metrics`) and healthcheck (`/health`) endpoints exempted from HTTPS redirect middleware

## [1.8.0] - 2025-11-28

### Added
- **Calendar Feed Endpoints**:
  - `GET /calendar/ics` for user's complete event calendar (iCal format)
  - `GET /events/{id}/calendar.ics` for single event calendar
  - `Event.ics()` method for generating iCal content
- **Event Cancellation**:
  - `cancelled` status on Event (separate from soft delete)
  - `DELETE /events/{id}/hard` endpoint for permanent deletion (admin only)

## [1.7.1] - 2025-11-27

### Changed
- Default Stripe commission lowered to 1.5% + 0.25 EUR (from 2% + 0.30 EUR)

## [1.7.0] - 2025-11-26

### Added
- `stripe_account_email` required field on Organization for Stripe Connect setup
- Migration to populate existing Stripe account emails from Stripe API

## [1.6.1] - 2025-11-26

### Added
- **Organization Creation Flow**:
  - Contact email verification workflow for new organizations
  - `contact_email_verified` boolean field on Organization
  - `POST /organizations/{slug}/verify-contact-email` endpoint
  - Verification email sent on organization creation

### Removed
- Unused `show_me_on_attendee_list` field from notification preferences

## [1.5.3] - 2025-11-24

### Fixed
- Verification reminders not being sent due to incorrect model field reference

## [1.5.2] - 2025-11-23

### Fixed
- Ticket HTML template improvements for better rendering
- Notification attachments for ticket creation emails

### Changed
- Potluck notification templates updated for clarity

## [1.5.1] - 2025-11-22

### Fixed
- Stripe commission configuration: platform host no longer receives commission by default

## [1.5.0] - 2025-11-22

### Added
- **Email Verification Reminder System**:
  - `VerificationReminder` model tracking sent reminders
  - `send_verification_reminders` Celery task
  - Automated reminders at 3, 7, and 13 days after registration
  - Final warning at 14 days with automatic account deactivation
  - `VERIFICATION_REMINDER_*` notification types

## [1.4.5] - 2025-11-22

### Fixed
- GDPR data export edge cases for users with complex related data

## [1.4.4] - 2025-11-22

### Fixed
- GDPR data export now properly includes all related models

## [1.4.3] - 2025-11-21

### Fixed
- Token schema fixes for event tokens in `EventTokenSchema`
- Minor event service improvements

## [1.4.2] - 2025-11-21

### Fixed
- `POTLUCK_DELETED` notification added to in-app only notifications list

## [1.4.1] - 2025-11-21

### Fixed
- Default values in notification context for missing fields
- Event open HTML template rendering fixes

## [1.4.0] - 2025-11-20

### Added
- Pushover notification on new user registration for admin alerts
- `PUSHOVER_USER_KEY` and `PUSHOVER_API_TOKEN` settings

## [1.3.0] - 2025-11-20

### Added
- **Django Unfold Admin Dashboard**:
  - Custom admin index page with statistics (users, events, organizations)
  - Dietary models admin: `FoodItemAdmin`, `DietaryRestrictionAdmin`, `DietaryPreferenceAdmin`, `UserDietaryPreferenceAdmin`
  - Inline dietary restrictions and preferences in user admin
  - Color-coded restriction severity display

### Changed
- `requires_ticket` field moved from `EventEditSchema` to `EventCreateSchema` only

## [1.2.0] - 2025-11-20

### Fixed
- Added missing `requires_ticket` field to event create schema (was commented out)

## [1.1.1] - 2025-11-20

### Fixed
- Password validation now accepts `[`, `]`, and `=` as valid special characters
- All notification templates changed from `user.first_name` to `user.display_name`
- Frontend URLs changed from `/organizations/{id}` to `/org/{slug}` in notification links

## [1.1.0] - 2025-11-20

### Added
- `UserRegistrationThrottle` (100/day) for registration and verify-resend endpoints
- `ResendVerificationEmailSchema` for accepting email in request body

### Fixed
- **Security**: `/verify-resend` endpoint no longer requires authentication (prevents user enumeration)
- `/verify-resend` always returns 200 OK regardless of whether email exists (prevents enumeration)
- GDPR data export now handles PostGIS `Point` fields with `GDPRJSONEncoder` serializing to GeoJSON
- All datetime fields in API schemas now use `AwareDatetime` instead of naive `datetime`

### Removed
- `free_for_members` and `free_for_staff` fields from Event model (deprecated, use ticket tiers)
- `/toc` and `/privacy` bot commands (replaced with direct URLs)

### Changed
- EventSeries now has default ordering by `organization__name`, `name`
- Telegram eligibility errors now show appropriate messages and waitlist keyboard

## [1.0.1] - 2025-11-20

### Fixed
- User admin panel: removed `display_name_display` from fieldsets
- GeneralUserPreferencesInline: removed deprecated notification preference fields, kept only `city`

## [1.0.0] - 2025-11-19

Initial release of the Revel Backend platform.

### Core Platform
- Django 5.2+ with Django Ninja API framework
- PostgreSQL with PostGIS for geographic features
- Celery with Redis for background task processing
- JWT authentication with refresh tokens
- Google SSO integration
- Two-factor authentication (TOTP)
- GDPR compliance (data export, account deletion)

### Organization Management
- Organization CRUD with role-based permissions (Owner, Staff, Member)
- Membership tiers with access levels
- Token-based invitations and membership requests
- Stripe Connect integration for payments
- Organization resources (documents, links, files)

### Event Management
- Event CRUD with visibility controls (Public, Members-Only, Invite-Only)
- Event series for recurring events
- Event tokens for shareable links
- Guest access without login
- Waitlist management
- Dietary summary for meal planning

### Ticketing System
- Multiple ticket tiers per event
- Pricing: Fixed, Free, Pay-What-You-Can
- Payment methods: Online (Stripe), Offline, At-door, Free
- QR code check-in

### RSVP System
- Yes/No/Maybe responses with deadlines
- Guest RSVP with email confirmation

### Invitation System
- Direct email invitations
- Pending invitations for unregistered users
- Token-based invitation links
- Invitation requests for private events

### Questionnaire System
- Dynamic questionnaires with sections and questions
- Multiple choice and free text questions
- Automatic scoring with thresholds
- LLM-powered evaluation for free text
- Manual review workflow

### Potluck Coordination
- Item management with quantities
- Claiming and status tracking

### Notifications
- Multi-channel: Email, In-app, Telegram
- Granular notification preferences
- One-click email unsubscribe

### Geolocation
- World cities database
- IP-based location detection
- Distance calculations

### Observability
- Structured JSON logging
- OpenTelemetry tracing
- Prometheus metrics
- Pyroscope profiling

### Security
- ClamAV malware scanning
- File quarantine system
- Rate limiting

### Internationalization
- English, German, Italian support

[Unreleased]: https://github.com/letsrevel/revel-backend/compare/v1.47.0...HEAD
[1.47.0]: https://github.com/letsrevel/revel-backend/compare/v1.46.0...v1.47.0
[1.46.0]: https://github.com/letsrevel/revel-backend/compare/v1.45.1...v1.46.0
[1.45.1]: https://github.com/letsrevel/revel-backend/compare/v1.45.0...v1.45.1
[1.45.0]: https://github.com/letsrevel/revel-backend/compare/v1.44.1...v1.45.0
[1.44.1]: https://github.com/letsrevel/revel-backend/compare/v1.44.0...v1.44.1
[1.44.0]: https://github.com/letsrevel/revel-backend/compare/v1.43.0...v1.44.0
[1.43.0]: https://github.com/letsrevel/revel-backend/compare/v1.42.3...v1.43.0
[1.42.3]: https://github.com/letsrevel/revel-backend/compare/v1.42.2...v1.42.3
[1.42.2]: https://github.com/letsrevel/revel-backend/compare/v1.42.1...v1.42.2
[1.42.1]: https://github.com/letsrevel/revel-backend/compare/v1.42.0...v1.42.1
[1.42.0]: https://github.com/letsrevel/revel-backend/compare/v1.41.2...v1.42.0
[1.41.2]: https://github.com/letsrevel/revel-backend/compare/v1.41.1...v1.41.2
[1.41.1]: https://github.com/letsrevel/revel-backend/compare/v1.41.0...v1.41.1
[1.41.0]: https://github.com/letsrevel/revel-backend/compare/v1.40.0...v1.41.0
[1.40.0]: https://github.com/letsrevel/revel-backend/compare/v1.39.0...v1.40.0
[1.39.0]: https://github.com/letsrevel/revel-backend/compare/v1.38.5...v1.39.0
[1.38.5]: https://github.com/letsrevel/revel-backend/compare/v1.38.4...v1.38.5
[1.38.4]: https://github.com/letsrevel/revel-backend/compare/v1.38.3...v1.38.4
[1.38.3]: https://github.com/letsrevel/revel-backend/compare/v1.38.2...v1.38.3
[1.38.2]: https://github.com/letsrevel/revel-backend/compare/v1.38.1...v1.38.2
[1.38.1]: https://github.com/letsrevel/revel-backend/compare/v1.38.0...v1.38.1
[1.38.0]: https://github.com/letsrevel/revel-backend/compare/v1.37.3...v1.38.0
[1.37.3]: https://github.com/letsrevel/revel-backend/compare/v1.37.2...v1.37.3
[1.37.2]: https://github.com/letsrevel/revel-backend/compare/v1.37.1...v1.37.2
[1.37.1]: https://github.com/letsrevel/revel-backend/compare/v1.37.0...v1.37.1
[1.37.0]: https://github.com/letsrevel/revel-backend/compare/v1.36.3...v1.37.0
[1.36.3]: https://github.com/letsrevel/revel-backend/compare/v1.36.0...v1.36.3
[1.36.0]: https://github.com/letsrevel/revel-backend/compare/v1.35.1...v1.36.0
[1.35.1]: https://github.com/letsrevel/revel-backend/compare/v1.35.0...v1.35.1
[1.35.0]: https://github.com/letsrevel/revel-backend/compare/v1.34.4...v1.35.0
[1.34.4]: https://github.com/letsrevel/revel-backend/compare/v1.34.3...v1.34.4
[1.34.3]: https://github.com/letsrevel/revel-backend/compare/v1.34.2...v1.34.3
[1.34.2]: https://github.com/letsrevel/revel-backend/compare/v1.34.1...v1.34.2
[1.34.1]: https://github.com/letsrevel/revel-backend/compare/v1.34.0...v1.34.1
[1.34.0]: https://github.com/letsrevel/revel-backend/compare/v1.33.0...v1.34.0
[1.33.0]: https://github.com/letsrevel/revel-backend/compare/v1.32.0...v1.33.0
[1.32.0]: https://github.com/letsrevel/revel-backend/compare/v1.31.13...v1.32.0
[1.31.13]: https://github.com/letsrevel/revel-backend/compare/v1.31.12...v1.31.13
[1.31.12]: https://github.com/letsrevel/revel-backend/compare/v1.31.11...v1.31.12
[1.31.11]: https://github.com/letsrevel/revel-backend/compare/v1.31.10...v1.31.11
[1.31.10]: https://github.com/letsrevel/revel-backend/compare/v1.31.9...v1.31.10
[1.31.9]: https://github.com/letsrevel/revel-backend/compare/v1.31.8...v1.31.9
[1.31.8]: https://github.com/letsrevel/revel-backend/compare/v1.31.7...v1.31.8
[1.31.7]: https://github.com/letsrevel/revel-backend/compare/v1.31.5...v1.31.7
[1.31.5]: https://github.com/letsrevel/revel-backend/compare/v1.31.4...v1.31.5
[1.31.4]: https://github.com/letsrevel/revel-backend/compare/v1.31.3...v1.31.4
[1.31.3]: https://github.com/letsrevel/revel-backend/compare/v1.31.2...v1.31.3
[1.31.2]: https://github.com/letsrevel/revel-backend/compare/v1.31.1...v1.31.2
[1.31.1]: https://github.com/letsrevel/revel-backend/compare/v1.31.0...v1.31.1
[1.31.0]: https://github.com/letsrevel/revel-backend/compare/v1.30.2...v1.31.0
[1.30.2]: https://github.com/letsrevel/revel-backend/compare/v1.30.1...v1.30.2
[1.30.1]: https://github.com/letsrevel/revel-backend/compare/v1.30.0...v1.30.1
[1.30.0]: https://github.com/letsrevel/revel-backend/compare/v1.28.0...v1.30.0
[1.28.0]: https://github.com/letsrevel/revel-backend/compare/v1.27.0...v1.28.0
[1.27.0]: https://github.com/letsrevel/revel-backend/compare/v1.26.0...v1.27.0
[1.26.0]: https://github.com/letsrevel/revel-backend/compare/v1.25.4...v1.26.0
[1.25.4]: https://github.com/letsrevel/revel-backend/compare/v1.25.3...v1.25.4
[1.25.3]: https://github.com/letsrevel/revel-backend/compare/v1.25.2...v1.25.3
[1.25.2]: https://github.com/letsrevel/revel-backend/compare/v1.25.1...v1.25.2
[1.25.1]: https://github.com/letsrevel/revel-backend/compare/v1.25.0...v1.25.1
[1.25.0]: https://github.com/letsrevel/revel-backend/compare/v1.23.0...v1.25.0
[1.23.0]: https://github.com/letsrevel/revel-backend/compare/v1.22.0...v1.23.0
[1.22.0]: https://github.com/letsrevel/revel-backend/compare/v1.21.2...v1.22.0
[1.21.2]: https://github.com/letsrevel/revel-backend/compare/v1.21.1...v1.21.2
[1.21.1]: https://github.com/letsrevel/revel-backend/compare/v1.21.0...v1.21.1
[1.21.0]: https://github.com/letsrevel/revel-backend/compare/v1.20.4...v1.21.0
[1.20.4]: https://github.com/letsrevel/revel-backend/compare/v1.20.3...v1.20.4
[1.20.3]: https://github.com/letsrevel/revel-backend/compare/v1.20.2...v1.20.3
[1.20.2]: https://github.com/letsrevel/revel-backend/compare/v1.20.0...v1.20.2
[1.20.0]: https://github.com/letsrevel/revel-backend/compare/v1.19.0...v1.20.0
[1.19.0]: https://github.com/letsrevel/revel-backend/compare/v1.18.1...v1.19.0
[1.18.1]: https://github.com/letsrevel/revel-backend/compare/v1.18.0...v1.18.1
[1.18.0]: https://github.com/letsrevel/revel-backend/compare/v1.17.2...v1.18.0
[1.17.2]: https://github.com/letsrevel/revel-backend/compare/v1.17.1...v1.17.2
[1.17.1]: https://github.com/letsrevel/revel-backend/compare/v1.17.0...v1.17.1
[1.17.0]: https://github.com/letsrevel/revel-backend/compare/v1.16.3...v1.17.0
[1.16.3]: https://github.com/letsrevel/revel-backend/compare/v1.16.1...v1.16.3
[1.16.1]: https://github.com/letsrevel/revel-backend/compare/v1.16.0...v1.16.1
[1.16.0]: https://github.com/letsrevel/revel-backend/compare/v1.15.0...v1.16.0
[1.15.0]: https://github.com/letsrevel/revel-backend/compare/v1.14.0...v1.15.0
[1.14.0]: https://github.com/letsrevel/revel-backend/compare/v1.13.5...v1.14.0
[1.13.5]: https://github.com/letsrevel/revel-backend/compare/v1.13.4...v1.13.5
[1.13.4]: https://github.com/letsrevel/revel-backend/compare/v1.13.3...v1.13.4
[1.13.3]: https://github.com/letsrevel/revel-backend/compare/v1.13.2...v1.13.3
[1.13.2]: https://github.com/letsrevel/revel-backend/compare/v1.13.1...v1.13.2
[1.13.1]: https://github.com/letsrevel/revel-backend/compare/v1.13.0...v1.13.1
[1.13.0]: https://github.com/letsrevel/revel-backend/compare/v1.12.1...v1.13.0
[1.12.1]: https://github.com/letsrevel/revel-backend/compare/v1.12.0...v1.12.1
[1.12.0]: https://github.com/letsrevel/revel-backend/compare/v1.11.0...v1.12.0
[1.11.0]: https://github.com/letsrevel/revel-backend/compare/v1.10.0...v1.11.0
[1.10.0]: https://github.com/letsrevel/revel-backend/compare/v1.9.0...v1.10.0
[1.9.0]: https://github.com/letsrevel/revel-backend/compare/v1.8.1...v1.9.0
[1.8.1]: https://github.com/letsrevel/revel-backend/compare/v1.8.0...v1.8.1
[1.8.0]: https://github.com/letsrevel/revel-backend/compare/v1.7.1...v1.8.0
[1.7.1]: https://github.com/letsrevel/revel-backend/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/letsrevel/revel-backend/compare/v1.6.1...v1.7.0
[1.6.1]: https://github.com/letsrevel/revel-backend/compare/v1.5.3...v1.6.1
[1.5.3]: https://github.com/letsrevel/revel-backend/compare/v1.5.2...v1.5.3
[1.5.2]: https://github.com/letsrevel/revel-backend/compare/v1.5.1...v1.5.2
[1.5.1]: https://github.com/letsrevel/revel-backend/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/letsrevel/revel-backend/compare/v1.4.5...v1.5.0
[1.4.5]: https://github.com/letsrevel/revel-backend/compare/v1.4.4...v1.4.5
[1.4.4]: https://github.com/letsrevel/revel-backend/compare/v1.4.3...v1.4.4
[1.4.3]: https://github.com/letsrevel/revel-backend/compare/v1.4.2...v1.4.3
[1.4.2]: https://github.com/letsrevel/revel-backend/compare/v1.4.1...v1.4.2
[1.4.1]: https://github.com/letsrevel/revel-backend/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/letsrevel/revel-backend/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/letsrevel/revel-backend/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/letsrevel/revel-backend/compare/v1.1.1...v1.2.0
[1.1.1]: https://github.com/letsrevel/revel-backend/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/letsrevel/revel-backend/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/letsrevel/revel-backend/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/letsrevel/revel-backend/releases/tag/v1.0.0
