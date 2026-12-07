# Organization Ownership Transfer

An organization has one owner (`Organization.owner`). The owner can give the organization to another person.
A platform administrator can also move it at once from the Django admin. Both paths change the owner in one
function, `apply_ownership_change`, and both write an `OrganizationOwnershipTransfer` row. That row is the audit
record. The admin and the API never delete it. It goes only when the organization itself is deleted.

Code:

- `events/models/ownership_transfer.py`: the transfer row and `OwnershipTransferToken`.
- `events/service/organization_service/ownership_transfer.py`: recipient checks, the owner change, the admin path.
- `events/service/organization_service/ownership_transfer_flow.py`: the owner-driven flow.
- `events/tasks/ownership_transfer.py`: the notice emails and the beat task.
- `events/controllers/organization_admin/ownership_transfer.py`, `events/controllers/ownership_transfers.py`: the API.

## Feature flag

`FEATURE_ORGANIZATION_TRANSFER` (default `False`). While it is off:

- Every transfer endpoint answers 404.
- The owner-driven steps send no new email. Notices that were queued before the flag went off, and their
  retries, still go out: the notice task does not check the flag. The admin path sends its completion notice.
- The beat task `events.complete_due_ownership_transfers` completes no transfer. It still sends the integrations
  task again when a send was lost (see Integrations), because the admin path does not use the flag.

The admin path does not use the flag. Account deletion cancels open transfers also while the flag is off.

Turn the flag off only when no owner-driven transfer is open. While it is off, open transfers do not expire or
complete, and their endpoints (cancel included) answer 404. They continue when the flag is on again.

## The owner-driven flow

```
pending_confirmation --(owner's link)--> offered --(recipient accepts)--> accepted --(48 h, beat task)--> completed
pending_confirmation | offered --> expired            accepted --(a final check fails)--> failed
       any open state --> cancelled
```

1. **Start.** The owner types the recipient's email address two times. The owner selects if they stay as staff or
   leave. The owner enters the password, and a TOTP code when two-factor authentication is on. The owner confirms
   that the Stripe account, the VAT number and the billing details stay with the organization. The service does not
   look up the recipient's account at this step, so the endpoint does not tell if an address has an account.
2. **Confirm.** A link goes to the owner's own address. It works until 24 hours after the start. The link sends the offer.
3. **Offer.** A link goes to the recipient's address. It works until 7 days after the
   offer is created, so a delayed email leaves less time. The offer page can show the offer before the
   recipient signs in (`POST /ownership-transfers/offer`), and this does not use the link up.
4. **Accept.** Only an account whose verified email is the offered address can accept. The match ignores case and
   nothing else (no dot or plus folding). An account that was created from the offer link gets no rights until it
   accepts.
5. **Cooling-off.** The transfer completes 48 hours after the acceptance. Until then, the owner or the recipient
   can cancel it. A cancel link from a notice works until one day after the end date that was known when the notice
   was sent. The link in the acceptance notice covers the whole cooling-off period.
6. **Completion.** The beat task (every 5 minutes) locks the rows and runs the checks again. It completes only a
   transfer whose acceptance notice reached the previous owner (see Notices). If a check fails, the transfer ends
   as `failed` and the owner does not change. An accepted transfer never expires.

### Rules

- One open transfer for each organization (a partial unique constraint, and a check in the service).
- Start and accept are refused for 48 hours after a change of the email, the password, the TOTP setup or a new
  sign-in identity (`accounts.service.security_recency`), and while an email change can still be undone.
- The recipient must not own an organization (a platform superuser can own more than one), must not be banned by
  this organization, must be active, must not be a guest account, and must not be deleting or erased.
- Impersonated sessions cannot start, cancel or accept.
- The password and TOTP checks run before the database transaction, so their failure counters stay.

### Tokens

Each link has a random token (`secrets.token_urlsafe(32)`). The token table stores only its SHA-256 hash. A token can
be used one time. The notice task issues the tokens, so a raw token is never a task argument (task arguments are
kept in the broker). Each email gets its own token. The links use the platform frontend, never an organization's
custom domain, because the organization controls the DNS of that domain.

Link paths (frontend): `/ownership-transfer/confirm?token=`, `/ownership-transfer/offer?token=`,
`/ownership-transfer/cancel?token=`.

## The admin path

A superuser opens an organization in the Django admin and uses **Transfer ownership**. The form asks for the new
owner (username), the role of the previous owner, the integrations choice and a reason. The reason is required and
is stored in the transfer row. It is not in any email.

- The transfer happens at once: no offer and no cooling-off.
- The new owner may already own another organization (owner decision). All other recipient checks apply.
- An open user-flow transfer of the organization ends as `cancelled` with the reason `superseded`.
- The `owner` field is read-only on the change form for all users. It stays editable on the add form.

## At completion

In one transaction, with the user rows, the organization and the transfer row locked:

1. On the first completed transfer only, if the organization has no pinned referral, it is pinned to the previous
   owner's (the creator's) referral. After an earlier completed transfer, a null referral stays null. The referrer
   keeps the payouts (#1669).
2. The recipient becomes the owner. The recipient's staff row is deleted. Every enabled webhook destination of the
   organization is disabled (reason "disabled after an ownership transfer"), so the new owner reviews where the
   event data goes. Every destination of the organization gets the marker `owner_review_required`. A destination
   that was already disabled keeps its reason (gone, failing, or a Revel admin lock). Nothing is enabled again
   automatically, and only the owner can enable a marked destination (staff get `403 owner_review_required`).
   A Revel admin lock is checked first: while it is on, everyone gets `400 disabled_by_operator`, the owner too.
   When a Revel admin lifts a lock on a marked destination, it stays disabled and waits for the owner's review
   (#1747). The new owner gets one `webhook_destination_disabled`
   notice for each destination that was enabled, after the commit (#1725). A generic destination is disabled
   without a notice while `WEBHOOKS_GENERIC_ENABLED` is off, because the owner cannot see it.
3. The previous owner gets a new staff row with the default permissions (`stay_staff`), or nothing (`leave`). Any
   old staff row is deleted first. A membership row stays.
4. The staff-granting organization links stop working. The new owner can create new ones.
5. The permission snapshots of both users are invalidated.

After the commit, two separate tasks start. One disconnects the connected platforms
(`integrations.disconnect_after_ownership_transfer`, with the transfer id) if the recipient asked for it, and always
when the previous owner leaves. The other sends the notices. They can finish in any order.

The integrations task works in two phases:

1. In one transaction, it locks the transfer, copies the connections into memory, deletes all connection rows of the
   organization and sets `integrations_disconnected_at` on the transfer.
2. Without a transaction, it unregisters the webhook and revokes the token on each platform. It is best effort. A
   failure or a missing provider is logged and skipped.

The stamp means that the local rows are gone. It does not mean that the remote revoke worked. A task that runs twice
does nothing the second time, so it cannot delete a connection the new owner made later. A crash between the two
phases loses only the remote revoke.

The beat task `events.complete_due_ownership_transfers` also sends the integrations task again for each completed
transfer that asked for it, has no stamp and finished more than 5 minutes ago. This covers a lost send.

After a completed transfer that disconnects integrations (the recipient asked for it, or the previous owner left),
the organization refuses to start or finish a platform connection until the stamp is set (error code
`ownership_change_pending`, HTTP 409). A transfer that does not disconnect integrations never blocks a connection. The new owner can try again after a few minutes.

The connect callback locks the organization row (`FOR NO KEY UPDATE`) for the owner check. Under
`ATOMIC_REQUESTS` the lock stays until the request ends, so it also covers the provider call that binds the account.
An ownership change on the same organization waits for that call. This is an accepted trade-off: callbacks are rare
and short, and the lock is what makes the owner check and the cleanup check safe.

The Stripe account, the VAT number and the billing details always stay with the organization. In the owner-driven
flow, the owner and the recipient both confirm this. The admin path has no such confirmation. No Stripe call is made.

## Notices

Plain transactional emails (not the notification system), because some recipients have no account, and a security
notice must not depend on preferences. The organization's contact address (only when it is verified) and billing
address get a notice at each step, with a cancel link while the transfer is open. A notice is skipped if the transfer has already moved to a
later step when the email task runs. In the owner-driven flow, the recipient gets notices only after the offer went
out. In an admin transfer, the recipient gets only the completion notice.

Delivery:

- The notice task sends one message per address. A failed address does not stop the others. The task retries
  only the failed addresses (up to 3 times, 1 to 3 minutes apart), each time with a new link.
- The acceptance notice is the previous owner's only warning during the cooling-off, so completion waits for it.
  The task sends it to the previous owner first and to the others only after that send worked, so no one reads an
  end date the previous owner was not warned about. It stamps `accepted_notice_sent_at` when the notice reached the
  previous owner's address.
- While the stamp is missing, the beat task sends the acceptance notice again (previous owner first, as above),
  from 15 minutes after the acceptance, at most once an hour. After 24 hours it stops, logs `ownership_transfer_accepted_notice_undelivered` at
  error level, and clears `completes_at`. The transfer then stays accepted. It does not complete until either side
  cancels it, a platform admin acts, or a late delivery of the warning stamps it (see the next item).
- If the stamp comes more than 1 hour after the acceptance (or after the beat task stopped), the cooling-off
  starts again from the stamp. The previous owner gets about 48 hours after the warning is sent. A send that
  stalls shortens this by the stall. A late notice
  to the previous owner shows the restarted end date, and its cancel link covers it.
- The other notices (confirm, offer, the step notices) are best effort, like the other link emails. A lost
  confirm or offer link is recovered when the step expires (24 hours, 7 days), or when the owner cancels and
  starts again.

## Lock order

User rows (two users in pk order, `FOR NO KEY UPDATE`) → `Organization` → `OrganizationOwnershipTransfer` →
`OwnershipTransferToken`. See "Organization ownership" in [engineering notes](../engineering-notes.md).
