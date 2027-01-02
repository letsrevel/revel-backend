# ADR-0023: Sale records after an account deletion

## Status

Accepted (2026-12-30)

## Context

An account deletion removes the tickets, payments and membership payments of the account that it does not keep.
The organizer's revenue is computed from these rows. So a deletion changed the revenue of a past period, also of
a period that the organizer had already reported for tax. `PlatformFeeRecord` already kept the platform fee of a
removed payment for the monthly platform fee invoice.

## Decision

`PlatformFeeRecord` holds the whole sale: date, amount, tax, country, refunds, what was sold, ticket number and
Stripe references. It holds no name, email address or user id. The deletion writes one record for each paid sale
that it removes, in the same transaction and under the same locks. `SaleRecordRefund` holds each refund of an
online ticket, because a sale can have refunds in several periods.

- The revenue code reads the live rows, then the records. Rows only move from live to record. If a sale is in both
  reads, the record counts.
- The tax is fixed at the deletion, as the report showed it at that time.
- A refund that Stripe reports later changes the record.
- A record stays for 10 years from the end of the year of the latest of: the sale, the end of the event, the last
  refund. The task `events.delete_expired_sale_records` deletes it after that.

## Consequences

- The figures of a period are the same before and after a deletion. In the membership sheet of the report, the
  member name and email address are empty.
- A record is personal data: the Stripe ids and the ticket number can lead to a person. Say "without the name",
  never "anonymous".
- Sales of accounts that were deleted before this change do not come back. Their records hold only the fee.
- The class name is narrower than its content. A rename is not an expand-only migration. The admin shows "sale record".
- `event` and `tier` have no database constraint. The previous release does not know these links, so its delete of
  an event would fail on a constraint.
- An event with sold tickets cannot be deleted (#1784). When all its buyers deleted their accounts, no ticket is left
  and the delete is allowed. The sales then stay in the totals, the VAT buckets and the report of the organization,
  under the stored names. They are not in the list by event, so that list can sum to less than the totals.
- A new reader of sales must read the records too. `events.service.collected_money` defines the rows for the report, the
  organization summary and the operator summary (#2140).
- The organization's membership payment list shows the records only on request (`include_removed`). A record has no
  subscription, plan id or billing period, so those fields are null in its row.

## Alternatives rejected

- **A new table next to `PlatformFeeRecord`.** One sale would have two rows that must agree.
- **Keep the tickets and payments on the erased account, without personal data.** Attendee lists, exports, capacity
  and member lists would have to exclude them for 10 years, and the account id would link all purchases of a person.
