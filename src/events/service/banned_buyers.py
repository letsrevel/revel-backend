"""Checkouts and confirmations of people who are BANNED from, or hard-blacklisted in, an organization."""

import typing as t
from uuid import UUID

from django.db import transaction

from events.models import EventRSVP, HeldSeriesPass, Organization, Payment, Ticket
from events.service.blacklist_service import is_email_hard_blacklisted
from events.service.holder_visibility import is_known_holder
from events.service.pending_checkout import expire_stripe_sessions_best_effort
from events.utils.visibility import is_shut_out, shut_out_user_ids
from notifications.signals.payment import send_banned_buyer_paid

_Holding = t.TypeVar("_Holding", Ticket, HeldSeriesPass, EventRSVP)


def queue_checkout_expiry(organization_id: UUID) -> None:
    """After commit, queue the expiry of the open checkouts of the organization's shut-out buyers."""
    # Imported here to avoid a cycle (events.tasks imports services).
    from events.tasks.reservations import expire_checkouts_of_banned_buyers as expiry_task

    def dispatch_checkout_expiry() -> None:
        expiry_task.delay(str(organization_id))

    transaction.on_commit(dispatch_checkout_expiry, robust=True)


def expire_checkouts_of_banned_buyers(organization_id: UUID | str) -> None:
    """Expire the Stripe sessions of the unpaid checkouts of the organization's shut-out buyers.

    The Payment rows stay PENDING, and the expiry sweep gives the places back. The rows are locked before their
    session ids are read, without a filter on the session id: a session step in flight holds these rows and
    stamps them, so the lock waits for it. No lock is held across the Stripe calls.
    """
    organization = Organization.objects.filter(pk=organization_id).first()
    if organization is None:
        return
    pending = Payment.objects.filter(
        status=Payment.PaymentStatus.PENDING, ticket__event__organization_id=organization.pk
    )
    shut_out = shut_out_user_ids(organization, pending.values("user_id"))
    if not shut_out:
        return
    with transaction.atomic():
        locked = list(
            pending.filter(user_id__in=shut_out)
            .select_for_update(no_key=True, of=("self",))
            .order_by("pk")
            .values_list("stripe_session_id", flat=True)
        )
    session_ids = sorted({session_id for session_id in locked if session_id})
    expire_stripe_sessions_best_effort(session_ids, organization.stripe_account_id)


def alert_staff_if_banned(payments: list[Payment], tickets_by_id: dict[t.Any, Ticket]) -> None:
    """After commit, tell staff that the confirmed ``payments`` of one checkout came from a shut-out buyer."""
    if not payments:
        return
    ticket = tickets_by_id[payments[0].ticket_id]
    if not is_shut_out(ticket.user, ticket.event.organization):
        return

    def dispatch_banned_buyer_alert() -> None:
        send_banned_buyer_paid(payments=payments)

    transaction.on_commit(dispatch_banned_buyer_alert, robust=True)


def with_holder_banned(obj: _Holding, organization: Organization) -> _Holding:
    """Set ``obj.holder_banned``: whether the holder is shut out of ``organization``. For staff responses only.

    For a holder the organization does not know (``known_holder_q``) only a blacklist entry with the account's email
    counts, because staff see only that email (ADR-0020). Enforcement always uses ``is_shut_out``.
    """
    holder = obj.user
    obj.holder_banned = is_shut_out(holder, organization) and (  # type: ignore[attr-defined]  # response-only
        is_known_holder(organization, holder) or is_email_hard_blacklisted(organization, holder.email)
    )
    return obj
