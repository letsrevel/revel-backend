# Checkboxes at Checkout and RSVP

An organizer can put up to 3 **checkboxes** on an event and up to 3 on each ticket tier, for example "I accept the house rules". The buyer answers them at checkout or with a "yes" to the event. Revel stores each answer with the exact text that the buyer saw, and the time.

This page covers the definitions, the ids, the check, the stored answers, the paths that ask, and who reads the answers.

---

## Definitions

`Event.checkboxes` and `TicketTier.checkboxes` are JSON lists of `{text, required}`. The type and the validator are in `events/utils/checkboxes.py`.

- The text is markdown, sanitized like other markdown, and has 1 to 10,000 characters. `required` is true by default.
- Two boxes with the same text in one list are refused.
- A duplicate of an event, and each new occurrence of a series, copies the boxes.
- The texts are in the event detail, the tier list of one event, the pass quote and the organizer edit views. They are not in other lists. List queries defer the column (`without_checkboxes()`).

**The id of a box is a fingerprint of its text**: the first 16 bytes of SHA-256, as a UUID (`checkbox_id`). It is computed, never stored in the definition. An edited text is a new id. So the id in an answer says which text the buyer saw. It is not a v4 UUID: do not validate it as `UUID4`.

## The check

The client sends `checkboxes: [{id, accepted}]`: the event boxes on the request, the tier boxes on each cart item. `checkbox_service.check_answers` is the one check for every path.

| Case | Result |
|---|---|
| A required box is missing or not accepted | 400 `checkbox_required` |
| The same id twice in one list | 400 `checkbox_duplicate` |
| An id that is not a current box | 409 `checkbox_changed` |
| An optional box with `accepted: false` | Stored as not accepted |
| An optional box that is not sent | Passes, and nothing is stored: nothing says that the buyer saw it |

The error body has the ids concerned. The stored text and `required` come from the database rows, never from the request.

The check runs on the locked event and tier rows, before anything is written. The guest RSVP request is the exception: it writes no RSVP yet, so it checks the event as read, without a lock. The confirmation stores what this request showed.

## Stored answers

`CheckboxAcceptance` is one row for one purchase, or for one "yes". `answers` is a list of `CheckboxAnswer`: scope, event, tier, tier name, text, `required`, `accepted`. `answered_at` is the time of the answer.

- The text is a full copy in a plain JSON column. It is not in the markdown registries, so a later re-sanitize does not change it.
- No API and no admin page changes a row. Two purchases never share a row.
- `Ticket.checkbox_acceptance` points at the row only when the row has an entry for the ticket's event or tier (`answers_for_ticket`).
- The answers are the buyer's. The other people of a group ticket do not answer.
- **Limit:** a link in a text is stored as a link. The page behind the link is not stored.

## Paths

| Path | Rule |
|---|---|
| Checkout with an account, every payment method, also a waitlist offer or an invitation | Asked in `create_batch` |
| Guest checkout | Asked at the checkout. See [Guests](#guests) |
| Series pass | Asked once for all covered events and tiers: one flat list, each different text once. The quote has this list |
| Pass tickets that are issued later (extension, backfill) | Not asked: the buyer is not there. The ticket has no answers |
| RSVP "yes" | Asked. "No" and "maybe" are never asked and never blocked |
| A repeated "yes" with an account, for example a note edit | Passes without answers when the newest stored answers accept every box that is required now |
| "Yes" after a "no" | Asked again |
| Telegram bot | It cannot show the boxes. A "yes" to an event with a required box gets a link to the event page |
| Box office sales and comps, RSVPs by staff | Not asked: staff cannot tick for somebody. A free ticket that an invitee checks out is asked |
| Listings on other platforms | See [Listings on other platforms](#listings-on-other-platforms) |

### Guests

A cart without a Stripe payment, and every guest RSVP, waits for a click in an email. The answers belong to the text that the guest saw at the request.

- The token carries the ids, the ticks, `required` and the time. It does not carry the texts, because the token has a length limit.
- `CheckboxText` keeps the shown texts: one immutable row for each different text. It has organizer text only, no personal data. A row is written only for a box that was current at that request.
- `create_batch` checks under the row locks, then raises `GuestEmailConfirmationRequired`. That rolls back and frees the locks. The exception carries the checked entries. Do not read the boxes again after it.
- The confirmation stores the answers of the request and does not check the current boxes. A box that was added or became required in the meantime does not block it. The link lives one hour.
- A token from before this feature has no answers. The normal check runs then, so a required box refuses it.
- A guest "yes" is always asked, also when the address said yes before. The caller is anonymous, and the answer must not show who said yes.

A paid online cart of a guest has no email step. Its answers are stored at once.

### Listings on other platforms

A sale on another platform asks no checkbox (ADR-0017). Only required boxes matter.

- **A required box on the event** blocks the whole event, like an admission questionnaire. Push, publish and resume answer 400 `event_required_checkbox`, and a live sale stops, also with auto-sync off. A draft event is the exception, also as for a questionnaire: its checkbox does not change a listing. The sale stops when the organizer opens the event.
- **A required box on a tier** keeps that tier off the listing (`tier_required_checkbox`). A resume does not show its class again.
- **Limit:** a required box that is added to a tier that is already listed counts from the next push, as for the other tier rules. With auto-sync off, the organizer must push.

## Lifetime

| Event | Answers |
|---|---|
| Cancel, refund, a change from "yes" to "no" | Stay |
| Abandoned checkout | Deleted with the PENDING tickets (`checkbox_cleanup`), when no other ticket points at the row. When Stripe cancels the payment (`payment_intent.canceled`), the tickets become CANCELLED and are not deleted, so the answers stay |
| A box edited or removed, a tier deleted | No change |
| The event or the RSVP deleted | Deleted. The answers of a series pass stay with the pass, also the entries of a deleted event |
| The account deleted | Deleted, except the rows behind tickets and passes that stay (see the engineering notes, "Account erasure") |

The data export of the buyer has the answers. A ticket that grants a day membership also puts a copy into the member register, see [Member Register](member-register.md#day-memberships).

Only the buyer answers at checkout. Another person of a [day membership ticket](member-register.md#day-memberships-for-other-people) accepts the required boxes with their check-in.

## Who reads the answers

- Staff with `manage_tickets` on the single ticket, and staff with `invite_to_event` on the single RSVP. The lists have only `has_checkbox_answers`.
- Staff with `manage_event`, in the [attendee export](exports.md#attendee-export). The export asks for no other permission: it already has the email and the payment status of every attendee.
- Staff with `manage_members` on the single register entry.
- OAuth apps never read them: the fields are `null` for an app token. An app with the scope of these routes can see `has_checkbox_answers`. An app can start the attendee export, but it cannot get the file: `GET /exports/{id}` refuses app tokens.
- No MCP tool returns answers. The event and tier tools can read and set the checkboxes, because these are organizer text.
