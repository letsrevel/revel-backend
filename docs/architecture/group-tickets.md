# Group Tickets

A **group ticket** admits N people with one purchase. The organizer sets `TicketTier.people_per_ticket` (1 to 20). The buyer pays one price and gets N tickets, one per person. Each person is checked in on their own.

This page covers the data model, the money rule, units, the checkout payload, names, cancel and refund, check-in, and the v1 limits.

---

## Data model

There is no group table. A group is N `Ticket` rows of one buyer and one tier.

- `Ticket.group_id` is NULL for a single ticket.
- In a group, every member has `group_id` equal to the id of the **lead** ticket. The lead is the ticket whose `id == group_id`.
- Every other member is a **companion**.
- `TicketTier.people_per_ticket` defaults to 1. A tier with 1 behaves as before.
- `TicketTier.require_guest_names` makes a name mandatory for each companion.

The helpers are in `events/service/ticket_group.py`: `lead_id`, `lead_of`, `members_q`, `lock_group`, `cancel_companions`, `move_companions`.

## Money is on the lead

- The lead has the price, the `Payment`, the discount code and the refund.
- A non-online companion has `price_paid` `0.00`.
- On a paid online checkout, an online companion keeps `price_paid` NULL, like every online ticket, and has its own `0.00` `Payment`. The `Payment` is the money record online.
- An online cart that a discount code or a PWYC amount brings to zero goes to free checkout. Then the lead and every companion get `price_paid` `0.00`, and no `Payment` row is written.
- Pricing (`seating/pricing.py`) zeroes every line that is not the first of its chunk.
- The invoice and the credit note have one line per group. The lead's line adds the group size, for example `(×4)`.
- A companion pass and PDF show the group price (`resolve_ticket_price` reads the lead).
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
- The buyer cannot cancel when any member is checked in.
- Lock order is the global one: `Payment` rows of all members (pk order), then `TicketTier`, then `Ticket` rows of all members (pk order). See `lock_group`.
- `cancel_companions` runs before the lead's save. It writes the companions with a queryset `update()`, so the buyer gets one notification.
- Each companion gives its place back. The tier counter is floored at zero (`release_places`).
- The refund, the discount use and the cancellation events of the money are the lead's.
- Offline confirm, unconfirm and mark-refunded move the whole group (`move_companions`).
- A Django admin delete of any member deletes the whole group (`delete_tickets`).

## Check-in

- Each person is checked in on their own ticket.
- Check-in of a group member locks the whole group, in the order above.
- Checking in a PENDING member confirms the whole group first. Then only that person is checked in. The locked status decides this.
- A price typed at check-in is the group total and always goes to the lead. A companion keeps 0.00.
- The first check-in of the group records that price. A later scan can repeat it but not change it (409). The organizer can still correct the lead's price.
- PWYC offline or at-the-door group: while the lead has no price, every check-in must send the group total, on any member (400). A companion's scan gets "The group total is required"; the lead's own scan gets the PWYC "price paid is required" message of a single ticket. A companion's own `0.00` does not count as the group's price. The member-card scan goes through the same check-in, and it checks in only a holder of exactly one ticket, so it never checks in a group member.
- An at-the-door group counts as paid when any member is checked in.

## Invoices, emails, exports, webhooks

- One invoice line and one credit note line per group.
- One purchase email per group: the lead's email, with the PDF of every member.
- The ticket schemas and the `ticket.cancelled` webhook payload carry `group_id`.
- The admin ticket schemas (`AdminTicketSchema`, `AdminTicketDetailSchema`) carry `group_price_paid`: the lead's `price_paid` on every member, `null` for a single ticket. The list and detail routes annotate it (`Ticket.objects.with_group_price()`, one subquery); other routes read it with one query per companion.
- The attendee export has a Group column: the first 8 characters of `group_id`.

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
