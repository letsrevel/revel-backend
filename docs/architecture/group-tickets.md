# Group Tickets

A **group ticket** admits N people with one purchase. The organizer sets `TicketTier.people_per_ticket` (1 to 20). The buyer pays one price and gets one ticket that admits N people. The whole group is checked in at once.

This page covers the data model, the user-facing view, the money rule, units, the checkout payload, names, cancel and refund, check-in, and the v1 limits.

---

## Data model

There is no group table. A group is N `Ticket` rows of one buyer and one tier.

- `Ticket.group_id` is NULL for a single ticket.
- In a group, every member has `group_id` equal to the id of the **lead** ticket. The lead is the ticket whose `id == group_id`.
- Every other member is a **companion**. A companion is a per-person row that stays internal (see [One ticket for the user](#one-ticket-for-the-user)).
- `TicketTier.people_per_ticket` defaults to 1. A tier with 1 behaves as before.
- `TicketTier.require_guest_names` makes a name mandatory for each companion.

The helpers are in `events/service/ticket_group.py`: `lead_id`, `lead_of`, `lead_with_members`, `members_q`, `lock_group`, `cancel_companions`, `move_companions`.
The model has `Ticket.is_group_companion` and `Ticket.group_summary()`. The queryset has `user_facing()` and `with_group_members()`.

## One ticket for the user

A group ticket is ONE ticket for every user-facing purpose: My tickets, the event status, the checkout and guest checkout responses, the admin ticket list, attribution, the wallet pass and the PDF.

- `Ticket.objects.user_facing()` keeps single tickets and group leads. It drops the companions. Use it in controllers, schemas and notifications. Never use it in a counting path.
- The ticket schemas (`UserTicketSchema`, `AdminTicketSchema`, `CheckInResponseSchema`) carry `group_size` (the people admitted, `null` for a single ticket) and `group_members` (the companions, as `{id, guest_name}`).
- `group_id` and `group_price_paid` are not in the API.
- `with_group_members()` annotates a whole list with one query. An unannotated group costs one query.
- The admin routes that get a companion id answer with the lead. The rename route changes the name of the person it got, and the lead answers.
- The admin ticket search also matches the names of the companions, so a search for a companion finds the group (`GroupNameSearching`).
- The wallet and PDF routes answer 404 for a companion id.
- In Django admin, the user of every group member is disabled: a group has one owner. The status is create-only for every ticket.

The per-person rows still count for capacity, `quantity_sold`, the waitlist, `attendee_count`, the attendee export, the invoices and credit notes, the event-cancel sweep and account deletion.

## Money is on the lead

- The lead has the price, the `Payment`, the discount code and the refund.
- A non-online companion has `price_paid` `0.00`.
- On a paid online checkout, an online companion keeps `price_paid` NULL, like every online ticket, and has its own `0.00` `Payment`. The `Payment` is the money record online.
- An online cart that a discount code or a PWYC amount brings to zero goes to free checkout. Then the lead and every companion get `price_paid` `0.00`, and no `Payment` row is written.
- Pricing (`seating/pricing.py`) zeroes every line that is not the first of its chunk.
- The invoice and the credit note have one line per group. The lead's line adds the group size, for example `(×4)`.
- The Stripe refund matcher ignores `0.00` payments.

## Units: places and groups

| Rule | Counts |
|---|---|
| Tier capacity (`total_quantity`, `quantity_sold`) | places |
| Event `max_tickets_per_user` | places |
| Tier `max_tickets_per_user` | groups (places held, divided by the group size, rounded up) |

- `total_quantity` must be a multiple of the group size.
- The group size must not be above the event's `max_tickets_per_user`. The event limit must not be lower than the size of any of its group tiers.
- The tier schemas have `groups_available`: `total_available` divided by the group size.

## Checkout payload

The cart has one item per person. The tier item count must be a multiple of N.

- The items are chunked in order, N items per chunk.
- The first item of a chunk is the lead. The `index % N` rule decides this.
- All rows of a chunk get `group_id` equal to the lead's id.
- Only the lead keeps the discount code and the buyer-name default.
- A discount code counts one use per group, in the cart pre-check (`validate_cart_discount`) and in `apply_discount`.
- The group size and the names are checked again on the locked tier, so a size change during checkout gives a 400.

## Names

- The lead follows the event rule `require_ticket_names`.
- A companion follows the tier flag `require_guest_names`. A companion without a name has a blank name. A companion never takes the buyer's name.
- A rename (`update_guest_name`) and the holder snapshot on account deletion follow the same rule.
- `assert_group_names` in `batch_ticket_service/context.py` enforces this. The guest checkout calls it too.

## Cancel and refund

A route that gets any member id works on the lead, then copies the result to the companions in the same transaction.

- `lead_of(ticket)` redirects a companion to the lead.
- The buyer cannot cancel when the group is checked in. The check-in writes every member, so the lead shows it.
- Lock order is the global one: `Payment` rows of all members (pk order), then `TicketTier`, then `Ticket` rows of all members (pk order). See `lock_group`.
- `cancel_companions` runs before the lead's save. It writes the companions with a queryset `update()`, so the buyer gets one notification.
- Each companion gives its place back. The tier counter is floored at zero (`release_places`).
- The refund, the discount use and the cancellation events of the money are the lead's.
- The `ticket.cancelled` webhook is sent once for the group, from the lead.
- Offline confirm, unconfirm and mark-refunded move the whole group (`move_companions`).
- A Django admin delete of any member deletes the whole group (`delete_tickets`).

## Check-in

A group is one ticket at the door. There are no partial arrivals.

- A scan of the group ticket, or of any old companion QR code, checks in the whole group. A scan of a companion that is not cancelled goes to the lead.
- The check-in locks the whole group in the order above (`lock_group` on the lead).
- A PENDING offline group is confirmed in the same step, and then checked in. The locked status decides this.
- The lead is written with `save()`, so the group has one event. The companions that are not cancelled are written with a queryset `update()`.
- A price typed at the door (PWYC offline or at the door) is the group total. It goes to the lead. A companion keeps 0.00.
- The old 409 "price already recorded" and the "group total required" 400 are gone. The PWYC "price paid is required" rule of a single ticket applies to the group.
- A second scan answers 400: "This group ticket was already checked in at {time} ({count} people)."
- The member-card scan goes through the same check-in. It counts only the tickets a person sees (single tickets and group leads). A member with exactly one such ticket is checked in; when that ticket is a group, the whole group is checked in. A member with more than one gets the list and must scan a ticket's own QR code.
- An at-the-door group counts as paid when its lead is checked in, like a single ticket.

## Invoices, emails, exports, webhooks

- One invoice line and one credit note line per group.
- One purchase email per group: the lead's email, with the PDF of the group ticket.
- The emails say "Group ticket for N people." and name the other people when names were given.
- The ticket schemas carry `group_size` and `group_members`. They do not carry `group_id`.
- `ticket.sold` counts tickets in `quantity` and `lines[].quantity`: a group is 1. It has a `places` field: the people admitted. The companion rows are dropped from the event.
- `ticket.cancelled` is sent once per group, from the lead. It carries `group_size` (`null` for a single ticket), not `group_id`.
- The organization summary counts a group once in `tickets_sold`. `attending` still counts every person.
- The attendee export keeps a Group column: the first 8 characters of `group_id`. The export is per person. The checkbox answers are on the row of the lead only.

## v1 limits

A group tier refuses:

- assigned seating,
- category prices,
- a link to a series pass,
- a day membership grant,
- sale at the box office,
- an event with an open waitlist (and the waitlist cannot open on an event that has a group tier).

The group size changes only before the first sale. It is checked under the tier lock.

## Out of scope

- Per-person questionnaires (#1771).
- A companion place claimed by another account.
- Waitlists for group tiers: an offer reserves one place, not a whole group, so the two are refused together.
