"""Stripe webhook event handlers."""

import functools
import typing as t
import uuid
from decimal import Decimal

import stripe
import structlog
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from accounts.models import RevelUser
from common.exception_logging import error_summary
from common.models import SiteSettings, StripeConnectMixin
from common.service.stripe_config import configure_stripe
from common.service.stripe_connect_service import sync_account_status
from events.exceptions import InvalidStripeWebhookSignatureError, SessionTotalMismatchError
from events.models import (
    Event,
    HeldSeriesPass,
    MembershipPayment,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    Organization,
    OrganizationDomain,
    Payment,
    Refund,
    StripeWebhookEvent,
    Ticket,
    TicketTier,
)
from events.service import banned_buyers, discount_code_service, refund_service, reservation_release
from events.service.stripe_incidents import record_paid_session_without_payments, record_session_total_mismatch
from events.service.stripe_webhook_disputes import DisputeHandlersMixin
from events.service.stripe_webhook_refunds import TicketRefundHandlersMixin, is_refund_failure_delivery
from events.service.stripe_webhook_subscriptions import SubscriptionWebhookHandlersMixin
from events.service.waitlist_service import enqueue_waitlist_processing
from events.utils.currency import to_stripe_amount
from events.utils.erased_holder import stripe_payload_to_store
from notifications.signals.series_pass import send_series_pass_purchased
from webhooks.service import org_events
from webhooks.service.operator_events import emit_fee_collected

logger = structlog.get_logger(__name__)


configure_stripe()

# Placeholder values that must never be treated as real signing secrets.
_PLACEHOLDER_SECRETS = frozenset({"whsec_...", "whsec_placeholder", ""})


def _emit_session_fee(
    moved: list[Payment], tickets_by_id: dict[t.Any, Ticket], session_id: str, *, connected: bool
) -> None:
    """Emit one ``platform.fee_collected`` for the payments that this call moved to SUCCEEDED (late rows too).

    ``connected`` is True when the session ran on a connected account (the event carries ``account``).
    The session builder decided this at build time, so the organization's current binding does not count.
    """
    if not connected:
        return  # A platform-account session carried no application fee, so nothing was collected.
    amounts: dict[str, Decimal] = {}
    for payment in moved:
        amounts[payment.currency] = amounts.get(payment.currency, Decimal("0")) + payment.platform_fee
    if any(amount > 0 for amount in amounts.values()):
        # One session is one organization: the first moved payment's ticket gives it.
        organization = tickets_by_id[moved[0].ticket_id].event.organization
        emit_fee_collected(organization, source="checkout", reference=session_id, amounts=amounts)


def real_webhook_secrets() -> list[str]:
    """Return ``settings.STRIPE_WEBHOOK_SECRETS`` without the placeholder values."""
    return [s for s in settings.STRIPE_WEBHOOK_SECRETS if s not in _PLACEHOLDER_SECRETS]


# The metadata keys Revel sets on its checkout sessions (stripe_service.py), used to refund only Revel sessions (#1489).
_TICKET_CHECKOUT_METADATA = ("ticket_ids", "event_id", "user_id", "batch_size")
_SERIES_PASS_CHECKOUT_METADATA = ("held_pass_id", "user_id", "ticket_ids")


def verify_webhook(payload: bytes, signature_header: str) -> stripe.Event:
    """Validate the ``Stripe-Signature`` header and return the parsed event.

    A two-endpoint Connect setup (platform "Your account" + "Connected
    accounts") points both endpoints at the same URL, each with its own
    ``whsec_*`` secret. We can't know up front which endpoint signed a given
    delivery, so we try each entry of ``settings.STRIPE_WEBHOOK_SECRETS`` in
    order; the first HMAC match wins. If none match — or no real secret is
    configured — we fail closed with ``InvalidStripeWebhookSignatureError``
    (rendered as 403 by the events exception handler).
    """
    secrets = real_webhook_secrets()
    if not secrets:
        logger.warning("stripe_webhook_secret_missing")
        raise InvalidStripeWebhookSignatureError()
    last_error: stripe.error.SignatureVerificationError | None = None
    for secret in secrets:
        try:
            return t.cast(stripe.Event, stripe.Webhook.construct_event(payload, signature_header, secret))
        except stripe.error.SignatureVerificationError as exc:
            last_error = exc
            continue
        except ValueError as exc:
            # construct_event parses JSON only AFTER the HMAC matched, so the
            # signature is fine and the body is malformed — retrying other
            # secrets can't change the verdict. Terminal.
            logger.warning("stripe_webhook_malformed_json", error=error_summary(exc))
            raise InvalidStripeWebhookSignatureError() from exc
    logger.warning("stripe_webhook_signature_failed", error=str(last_error))
    raise InvalidStripeWebhookSignatureError()


@transaction.atomic
def handle_event(event: stripe.Event) -> None:
    """Route a verified event to its handler, idempotent on Stripe's event id.

    The ``StripeWebhookEvent`` INSERT is the idempotency token: Stripe
    redeliveries trip the unique constraint and skip the full handler. The
    insert runs in a nested atomic block (savepoint) so a duplicate-key
    violation doesn't poison the outer transaction. If the handler raises, the
    whole request transaction (ATOMIC_REQUESTS) rolls back including this row,
    so the next Stripe retry reprocesses the event.

    A duplicate is not a pure no-op: the first delivery's ``on_commit``
    ``.delay()`` calls ran *after* its commit and may have failed (e.g. broker
    outage) without rolling anything back, so redelivery is Stripe's retry
    mechanism for exactly that window — :meth:`StripeEventHandler.replay`
    re-enqueues the idempotent downstream tasks.
    """
    try:
        with transaction.atomic():
            record = StripeWebhookEvent.objects.create(
                event_id=event.id,
                event_type=event.type,
                account=getattr(event, "account", "") or "",
                livemode=bool(getattr(event, "livemode", False)),
                payload=dict(event),
            )
    except IntegrityError, DjangoValidationError:
        # IntegrityError = DB unique violation (race past full_clean);
        # ValidationError = TimeStampedModel.save's full_clean caught the
        # duplicate first. Either way: redelivery — retry the post-commit
        # task dispatches, then stop.
        logger.info("stripe_webhook_duplicate", event_id=event.id, event_type=event.type)
        StripeEventHandler(event).replay()
        return

    handled = StripeEventHandler(event).handle()
    record.outcome = StripeWebhookEvent.Outcome.HANDLED if handled else StripeWebhookEvent.Outcome.UNHANDLED
    record.save(update_fields=["outcome", "updated_at"])


class StripeEventHandler(SubscriptionWebhookHandlersMixin, TicketRefundHandlersMixin, DisputeHandlersMixin):
    """Handles the business logic for different types of Stripe webhook events."""

    def __init__(self, event: stripe.Event):
        """Initialize the Stripe event handler."""
        self.event = event

    def handle(self) -> bool:
        """Route the event to its handler. Returns True if the type is mapped."""
        handlers: dict[str, t.Callable[[stripe.Event], None]] = {
            "checkout.session.completed": self.handle_checkout_session_completed,
            # Delayed payment methods (e.g. SEPA debit): the completion arrives "unpaid" and the money
            # arrives later in one of these two events (#1661). A success carries the same session as a
            # card completion, so it reuses the completion handler (and its lock order and orphan refund).
            "checkout.session.async_payment_succeeded": self.handle_checkout_session_async_payment_succeeded,
            "checkout.session.async_payment_failed": self.handle_checkout_session_async_payment_failed,
            "account.updated": self.handle_account_updated,
            "charge.refunded": self.handle_charge_refunded,
            "payment_intent.canceled": self.handle_payment_intent_canceled,
            # Card disputes: one idempotent upsert for the whole lifecycle (#1245).
            "charge.dispute.created": self.handle_charge_dispute,
            "charge.dispute.updated": self.handle_charge_dispute,
            "charge.dispute.closed": self.handle_charge_dispute,
            # A refund that settles after it was created: pending -> succeeded, or failed/canceled (#1489, #1507).
            "refund.failed": self.handle_refund_event,
            "refund.updated": self.handle_refund_event,
            # Membership subscriptions (Phases 2-4). Diff-based and idempotent:
            # the dedup gate skips true redeliveries, these also tolerate the
            # nightly reconciliation feeding them retrieved payloads.
            "checkout.session.expired": self.handle_subscription_checkout_expired,
            "customer.subscription.created": self.handle_customer_subscription_created,
            "customer.subscription.updated": self.handle_customer_subscription_updated,
            "customer.subscription.deleted": self.handle_customer_subscription_deleted,
            "invoice.paid": self.handle_invoice_paid,
            "invoice.payment_failed": self.handle_invoice_payment_failed,
            "invoice.payment_action_required": self.handle_invoice_payment_action_required,
            "subscription_schedule.released": self.handle_subscription_schedule_released,
        }
        handler = handlers.get(self.event.type)
        if handler is None:
            self.handle_unknown_event(self.event)
            return False
        handler(self.event)
        return True

    def handle_unknown_event(self, event: stripe.Event) -> None:
        """Log unhandled event types for future development."""
        logger.info("stripe_webhook_unhandled_event", event_type=event.type, event_id=event.id)

    def replay(self) -> None:
        """Re-enqueue idempotent downstream tasks for a redelivered event.

        The dedup gate in :func:`handle_event` stops the full handler from
        re-running, but the first delivery's ``transaction.on_commit``
        ``.delay()`` calls fired after that commit and may have failed (e.g.
        broker outage) without rolling the dedup row back. Stripe redelivery
        is the retry mechanism for that window, so re-enqueue the tasks here;
        downstream is idempotent and skips work already done.
        """
        replayers: dict[str, t.Callable[[stripe.Event], None]] = {
            "checkout.session.completed": self.replay_checkout_session_completed,
            "checkout.session.async_payment_succeeded": self.replay_checkout_session_async_payment_succeeded,
            "charge.refunded": self.replay_charge_refunded,
            # Same credit-note retry: a refund that succeeded at refund.updated may have lost its enqueue (#1507).
            "refund.updated": self.replay_charge_refunded,
            "refund.failed": self.replay_charge_refunded,
        }
        replayer = replayers.get(self.event.type)
        if replayer is not None:
            replayer(self.event)

    def replay_checkout_session_completed(self, event: stripe.Event) -> None:
        """Re-enqueue invoice generation for a redelivered checkout completion.

        Mirrors the unconditional enqueue (and its guards) in
        :meth:`handle_checkout_session_completed` so a ``.delay()`` that
        failed on the first delivery gets retried.
        """
        session = event.data.object
        session_id = session["id"]
        if session.get("mode") == "subscription" or (session.get("metadata") or {}).get("membership_subscription_id"):
            # Subscription checkouts have no Payment rows and no on_commit task
            # to re-enqueue — instead re-run the (idempotent) link + initial-
            # invoice backfill so a redelivery self-heals a dropped first
            # ``invoice.paid`` (link is a no-op when already set; the backfill
            # skips when a payment row exists).
            self.handle_subscription_checkout_completed(event)
            return
        if session["payment_status"] not in {"paid", "no_payment_required"}:
            return
        if not Payment.objects.filter(stripe_session_id=session_id).exists():
            return

        def _trigger_invoice() -> None:
            from events.tasks import generate_attendee_invoice_task

            generate_attendee_invoice_task.delay(session_id)

        transaction.on_commit(_trigger_invoice)

    def replay_charge_refunded(self, event: stripe.Event) -> None:
        """Re-enqueue credit-note generation for a redelivered refund.

        Mirrors the "pure duplicate webhook" branch of
        :meth:`_schedule_credit_note`: the payments the first delivery
        refunded have SUCCEEDED Refund rows by now, so retry the credit
        note for exactly those.
        """
        payment_intent_id = event.data.object.get("payment_intent")
        if not payment_intent_id:
            return
        membership_payment = (
            MembershipPayment.objects.filter(
                stripe_payment_intent_id=payment_intent_id,
                status=MembershipPayment.PaymentStatus.REFUNDED,
            )
            .select_related("subscription", "subscription__plan", "subscription__organization")
            .first()
        )
        if membership_payment is not None:
            # Subscription-refund redelivery: the first delivery terminalized
            # the row and queued a post-commit best-effort Stripe cancel that
            # may have failed (the exact window replay exists for, #492). If
            # the local row is CANCELLED with a live Stripe link, retry the
            # cancel — idempotent, tolerates an already-canceled Stripe sub.
            sub = membership_payment.subscription
            if (
                sub.status == MembershipSubscription.SubscriptionStatus.CANCELLED
                and sub.plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.ONLINE
                and sub.stripe_subscription_id
            ):
                from events.service.subscription.stripe.checkout import cancel_stripe_subscription_best_effort

                transaction.on_commit(
                    functools.partial(cancel_stripe_subscription_best_effort, sub, reason="refund_auto_cancel_replay")
                )
            return
        # Gate on SUCCEEDED Refund rows: refund_status is PENDING while another refund is pending.
        # One read gives both lists, so a refund.failed that commits meanwhile cannot leave a payment id
        # with no refund id (the credit-note task reads an empty refund list as "the full payment amount").
        rows = list(
            Refund.objects.filter(
                payment__stripe_payment_intent_id=payment_intent_id, status=Refund.RefundStatus.SUCCEEDED
            )
            .select_related("payment")
            .order_by("created_at", "pk")
        )
        if not rows:
            return
        sid = rows[0].payment.stripe_session_id
        # A payment may have only a partial refund (#865), so pass the actual Refund rows rather than
        # assuming full-payment amounts: the task is amount-aware when refund_ids is given.
        ids = list(dict.fromkeys(str(row.payment_id) for row in rows))
        refund_ids = [str(row.pk) for row in rows]

        def _retry_credit_note() -> None:
            from events.tasks import generate_attendee_credit_note_task

            generate_attendee_credit_note_task.delay(sid, ids, refund_ids)

        transaction.on_commit(_retry_credit_note)

    def _apply_session_payments(
        self,
        payments: list[Payment],
        tickets_by_id: dict[t.Any, Ticket],
        payment_intent_id: str | None,
        raw_response: t.Any,
        session_id: str,
    ) -> list[str]:
        """Mark the session's payments SUCCEEDED and activate their tickets; return the late payment ids.

        Only PENDING or FAILED payments change: a replayed event must not undo a SUCCEEDED or REFUNDED one.
        """
        late_payment_ids: list[str] = []
        note_marked = False
        for payment in payments:
            if payment.status not in (Payment.PaymentStatus.PENDING, Payment.PaymentStatus.FAILED):
                continue  # Already processed (SUCCEEDED) or refunded: a replayed event must not undo either

            ticket = tickets_by_id[payment.ticket_id]
            if ticket.status == Ticket.TicketStatus.CANCELLED:
                if self._record_late_payment(payment, ticket, payment_intent_id, raw_response, session_id):
                    late_payment_ids.append(str(payment.pk))
                continue

            payment.status = Payment.PaymentStatus.SUCCEEDED
            payment.stripe_payment_intent_id = payment_intent_id
            payment.raw_response = stripe_payload_to_store(payment, raw_response)
            payment.save(update_fields=["status", "stripe_payment_intent_id", "raw_response"])
            notifies = ticket.status == Ticket.TicketStatus.PENDING and not ticket.is_group_companion
            ticket.status = Ticket.TicketStatus.ACTIVE
            if notifies and not note_marked:
                # Transient: the staff notification of this one ticket carries the buyer's note (#2116).
                ticket._carries_purchase_note = True  # type: ignore[attr-defined]
                note_marked = True
            ticket.save(update_fields=["status"])
        return late_payment_ids

    @staticmethod
    def _record_late_payment(
        payment: Payment, ticket: Ticket, payment_intent_id: str | None, raw_response: t.Any, session_id: str
    ) -> bool:
        """Record a payment that completed for a cancelled ticket; return whether its refund is due.

        A late payment must not resurrect the ticket (a user cancel, an event cancel, or an organizer
        cancelling a pending series pass). The money was captured: a charged row gets a durable "refund due"
        marker (SUCCEEDED + refund PENDING with no Refund row yet), set with a queryset update so no payment
        confirmation is sent. The refund runs after commit; cleanup_expired_payments re-queues a lost
        dispatch (#1459).
        """
        refund_due = payment.amount > 0 and bool(payment_intent_id)
        Payment.objects.filter(pk=payment.pk).update(
            status=Payment.PaymentStatus.SUCCEEDED,
            stripe_payment_intent_id=payment_intent_id,
            raw_response=stripe_payload_to_store(payment, raw_response),
            refund_status=Payment.RefundStatus.PENDING if refund_due else None,
            updated_at=timezone.now(),
        )
        logger.warning(
            "stripe_session_completed_cancelled_ticket_refund_due"
            if refund_due
            else "stripe_session_completed_cancelled_ticket_nothing_charged",
            session_id=session_id,
            ticket_id=str(ticket.id),
            payment_id=str(payment.pk),
            has_payment_intent=bool(payment_intent_id),
        )
        return refund_due

    @transaction.atomic
    def handle_checkout_session_completed(self, event: stripe.Event) -> None:
        """Handles the successful completion of a checkout session.

        Updates payment and ticket status and triggers confirmation email.
        Supports both single-ticket and batch ticket purchases. Sessions in
        ``mode=subscription`` (membership subscriptions) are dispatched to the
        subscription handler instead — they have no Payment/Ticket rows.
        """
        session = event.data.object
        session_id = session["id"]

        if session.get("mode") == "subscription" or (session.get("metadata") or {}).get("membership_subscription_id"):
            self.handle_subscription_checkout_completed(event)
            return

        if session["payment_status"] not in {"paid", "no_payment_required"}:
            logger.warning(
                "stripe_session_unresolved_payment",
                session_id=session_id,
                payment_status=session["payment_status"],
            )
            return

        # Get all payments for this session (supports batch purchases). Lock order:
        # Payment (pk order) -> HeldSeriesPass -> SeriesPass -> TicketTier -> Ticket (docs/engineering-notes.md).
        # Every path that cancels a ticket with a Payment locks the Payment first, so the
        # ticket statuses read below cannot change under us.
        payments = list(
            Payment.objects.select_for_update(of=("self",)).filter(stripe_session_id=session_id).order_by("pk")
        )

        if not payments:
            self._report_missing_payments(session, session_id)
            return

        if reservation_release.only_released_rows_are_left(payments, session.get("amount_total")):
            self._report_missing_payments(session, session_id)
            return

        self._reconcile_session_total(session, payments)

        # Always enqueue invoice generation (idempotent downstream).
        # This must run even on duplicate webhooks so that a previously failed
        # .delay() call gets retried when Stripe re-delivers the event.
        def _trigger_invoice() -> None:
            from events.tasks import generate_attendee_invoice_task

            generate_attendee_invoice_task.delay(session_id)

        transaction.on_commit(_trigger_invoice)

        # Check if already processed (idempotency for payment/ticket updates)
        if all(p.status in (Payment.PaymentStatus.SUCCEEDED, Payment.PaymentStatus.REFUNDED) for p in payments):
            logger.info(
                "stripe_webhook_duplicate_payment_success",
                session_id=session_id,
                payment_count=len(payments),
            )
            return

        payment_intent_id = session.get("payment_intent")
        raw_response = dict(event)

        # Tickets of an event that was cancelled meanwhile are released below, so their money is refunded.
        release_ids = reservation_release.lock_for_completed_session(session_id, payments)

        # Series passes first. Their backfill numbers tickets, so every tier and event of the session is
        # locked before it (docs/engineering-notes.md, "Lock order").
        activated_passes = self._activate_series_passes(session_id, [p.ticket_id for p in payments])

        # Re-read the tickets under a row lock (pk order, after the tier and event locks
        # above): the cancelled-ticket skip below must see the committed status.
        tickets_by_id = {
            ticket.pk: ticket
            for ticket in Ticket.objects.select_for_update(of=("self",))
            .select_related("tier", "user", "event__organization")
            .filter(pk__in=[p.ticket_id for p in payments])
            .order_by("pk")
        }

        reservation_release.release_locked_tickets(release_ids, tickets_by_id)
        # After the release, so the ticket count leaves out the released tickets.
        for held_pass in activated_passes:
            org_events.emit_series_pass_sold(held_pass)

        moved = [p for p in payments if p.status in (Payment.PaymentStatus.PENDING, Payment.PaymentStatus.FAILED)]
        late_payment_ids = self._apply_session_payments(
            payments, tickets_by_id, payment_intent_id, raw_response, session_id
        )
        confirmed = [p for p in moved if p.status == Payment.PaymentStatus.SUCCEEDED]
        banned_buyers.alert_staff_if_banned(confirmed, tickets_by_id)
        _emit_session_fee(moved, tickets_by_id, session_id, connected=bool(self._event_account()))
        org_events.emit_tickets_sold([tickets_by_id[p.ticket_id] for p in confirmed], "online")
        if late_payment_ids:
            transaction.on_commit(refund_service.late_payment_refund_dispatch(late_payment_ids))

        # Notifications are now handled by Payment post_save signal in notifications/signals/payment.py
        logger.info(
            "stripe_payment_success",
            session_id=session_id,
            payment_count=len(payments),
            ticket_ids=[str(p.ticket_id) for p in payments],
            total_amount=float(sum(p.amount for p in payments)),
            currency=payments[0].currency,
        )

    @staticmethod
    def _is_subscription_session(session: t.Any) -> bool:
        """Return True for a membership subscription checkout (no Payment or Ticket rows)."""
        return session.get("mode") == "subscription" or bool(
            (session.get("metadata") or {}).get("membership_subscription_id")
        )

    def handle_checkout_session_async_payment_succeeded(self, event: stripe.Event) -> None:
        """Confirm a ticket or series-pass checkout whose delayed payment succeeded (#1661).

        A subscription checkout is skipped: its completion already linked the row, and ``invoice.paid``
        activates it. Running the subscription handler again would report a terminal-row incident twice.
        """
        session = event.data.object
        if self._is_subscription_session(session):
            logger.info("stripe_subscription_async_payment_succeeded_skipped", session_id=session["id"])
            return
        self.handle_checkout_session_completed(event)

    def replay_checkout_session_async_payment_succeeded(self, event: stripe.Event) -> None:
        """Replay a redelivered delayed-payment success; subscription checkouts are skipped, as in the handler."""
        if self._is_subscription_session(event.data.object):
            return
        self.replay_checkout_session_completed(event)

    def handle_checkout_session_async_payment_failed(self, event: stripe.Event) -> None:
        """Log a delayed payment that failed (#1661); change nothing.

        The Payment rows stay PENDING, and the expiry sweep frees the held places as for an abandoned checkout.
        """
        logger.warning("stripe_session_async_payment_failed", session_id=event.data.object["id"])

    def _report_missing_payments(self, session: t.Any, session_id: str) -> None:
        """Grade a session that has no Payment rows left to confirm (#750), and refund a charged Revel one (#1489).

        A zero-total session (a free ticket, a fully-discounted cart, a session
        Stripe expired and re-delivered) is benign noise and stays a warning.

        A session that captured *money* is not: whatever the cause — the expiry
        sweep having deleted the rows of a checkout whose confirmation kept
        failing, a reservation reclaimed mid-flight, an account deleted while its
        checkout was open — the buyer has been charged and we hold no record to
        confirm or re-issue from. The handler still returns 200 because a
        redelivery would find exactly the same nothing. When the session is a
        Revel ticket or series-pass checkout, the full amount is refunded after
        commit by ``events.refund_orphaned_checkout_session`` (the platform fee is
        kept, as for late payments). Any other session keeps the alert only.

        Only this first-delivery path refunds, never :meth:`replay`: a duplicate
        delivery can arrive after the Payment rows of a confirmed sale were
        deleted with the account, and that sale must not be refunded.
        """
        amount_total = session.get("amount_total")
        if not amount_total:
            logger.warning("stripe_session_no_payments", session_id=session_id)
            return
        payment_intent_id = session.get("payment_intent")
        stripe_account = self._event_account()
        organization_id = self._revel_checkout_organization_id(session, stripe_account)
        refund_eligible = (
            organization_id is not None
            and bool(payment_intent_id)
            and self._has_revel_return_url(session, session_id, organization_id)
        )
        record_paid_session_without_payments(
            session_id=session_id,
            amount_total=int(amount_total),
            currency=session.get("currency"),
            payment_intent_id=payment_intent_id,
            organization_id=organization_id,
            refund_eligible=refund_eligible,
        )
        if refund_eligible:
            transaction.on_commit(
                refund_service.orphaned_checkout_refund_dispatch(
                    session_id=session_id,
                    payment_intent_id=t.cast(str, payment_intent_id),
                    stripe_account=stripe_account,
                    organization_id=t.cast(str, organization_id),
                )
            )

    def handle_refund_failure(self, event: stripe.Event) -> None:
        """Alert when an automatic refund of a session with no Payment rows fails after it was created (#1489).

        ``refund.failed`` handles a ``failed`` refund; ``refund.updated`` handles only a ``canceled`` one, so
        a failure is logged once. Only a refund with the metadata that
        ``refund_service.refund_orphaned_checkout_session`` sets, with no Payment row for its payment intent,
        on an account of an organization, logs the ERROR ``orphaned_checkout_refund_failed`` (ids only):
        staff then refund by hand. Any other refund is left alone.
        """
        refund = event.data.object
        if not is_refund_failure_delivery(event):
            return
        session_id = (refund.get("metadata") or {}).get(refund_service.ORPHANED_CHECKOUT_REFUND_METADATA_KEY)
        payment_intent_id = refund.get("payment_intent")
        if not session_id or not payment_intent_id:
            return
        if Payment.objects.filter(stripe_payment_intent_id=payment_intent_id).exists():
            return
        organization = self._event_organization()
        if organization is None:
            return
        logger.error(
            "orphaned_checkout_refund_failed",
            session_id=str(session_id),
            payment_intent_id=str(payment_intent_id),
            organization_id=str(organization.pk),
            refund_id=refund.get("id"),
            status=refund.get("status"),
            failure_reason=refund.get("failure_reason"),
        )

    def _event_organization(self) -> Organization | None:
        """The organization that owns the Stripe account of the event, or None."""
        account = self._event_account() or settings.STRIPE_ACCOUNT
        return Organization.objects.filter(stripe_account_id=account).first()

    def _event_account(self) -> str:
        """Return the connected account of the event, or "" for the platform account."""
        account = getattr(self.event, "account", None)
        return account if isinstance(account, str) else ""

    @staticmethod
    def _revel_checkout_organization_id(session: t.Any, stripe_account: str) -> str | None:
        """Return the organization of a Revel ticket or series-pass checkout session, else None (#1489).

        Organizations use Standard Connect accounts, so the Connect webhook also gets sessions that other
        software created on them. Only the full metadata shape that Revel sets counts, in ``mode=payment``:
        a ticket checkout (``_create_stripe_session``) or a series-pass checkout
        (``_create_series_pass_stripe_session``), with UUIDs where Revel writes them (also each entry of the
        comma-separated ``ticket_ids``). The session's Stripe account must belong to an organization. When
        the checkout's parent row still exists (the event of a ticket checkout, the ``HeldSeriesPass`` of a
        series-pass checkout), it must belong to that organization. When it is gone (deleted with the account
        or the event), the Stripe account alone identifies the organization (``stripe_account_id`` is unique,
        also for the platform account). Subscription checkouts never get here: the handler sends them to the
        subscription handler first.
        """
        metadata = session.get("metadata") or {}
        if session.get("mode") != "payment":
            return None
        if all(metadata.get(key) for key in _TICKET_CHECKOUT_METADATA):
            uuid_keys = ("event_id", "user_id")
        elif all(metadata.get(key) for key in _SERIES_PASS_CHECKOUT_METADATA):
            uuid_keys = ("held_pass_id", "user_id")
        else:
            return None
        try:
            parsed = {key: uuid.UUID(str(metadata[key])) for key in uuid_keys}
            for ticket_id in str(metadata["ticket_ids"]).split(","):  # comma-separated, as stripe_service writes it
                uuid.UUID(ticket_id)
        except ValueError:
            return None
        organizations = Organization.objects.filter(stripe_account_id=stripe_account or settings.STRIPE_ACCOUNT)
        if (event_id := parsed.get("event_id")) is not None:
            parent_org_id = Event.objects.filter(pk=event_id).values_list("organization_id", flat=True).first()
        else:
            parent_org_id = (
                HeldSeriesPass.objects.filter(pk=parsed["held_pass_id"])
                .values_list("series_pass__event_series__organization_id", flat=True)
                .first()
            )
        if parent_org_id is not None:
            organizations = organizations.filter(pk=parent_org_id)
        organization_id = organizations.values_list("pk", flat=True).first()
        return str(organization_id) if organization_id is not None else None

    @staticmethod
    def _has_revel_return_url(session: t.Any, session_id: str, organization_id: str) -> bool:
        """Return whether the session's ``success_url`` is on a Revel frontend origin (#1489).

        Revel builds every ticket and series-pass ``success_url`` on ``SiteSettings.frontend_base_url``
        (#1153). An active custom domain of the organization is accepted too. A session that fails the
        check is not refunded, and the skip is logged with ids only.
        """
        origins = {str(SiteSettings.get_solo().frontend_base_url).rstrip("/")}
        hostnames = OrganizationDomain.objects.filter(
            organization_id=organization_id, status=OrganizationDomain.Status.ACTIVE
        ).values_list("hostname", flat=True)
        origins |= {str(settings.CUSTOM_DOMAIN_URL_TEMPLATE).format(hostname=h).rstrip("/") for h in hostnames}
        success_url = str(session.get("success_url") or "")
        if any(success_url.startswith(f"{origin}/") for origin in origins):
            return True
        logger.warning(
            "orphaned_checkout_refund_skipped_foreign_return_url",
            session_id=session_id,
            organization_id=organization_id,
        )
        return False

    @staticmethod
    def _reconcile_session_total(session: t.Any, payments: list[Payment]) -> None:
        """Refuse to confirm a session whose total disagrees with our Payment rows (#739).

        The books-vs-charge check nothing in this path used to do: before per-ticket
        prices, every Payment in a batch held the same amount and the session was
        built from that one scalar, so the two could not diverge. They can now, and a
        divergence means the captured amount, the recorded revenue and the platform
        fee are all computed off different totals — permanently, and silently.

        Raising rolls the whole webhook transaction back (including the dedup row and
        the queued invoice ``on_commit``), so Stripe redelivers and the discrepancy
        stays visible instead of being written into the ledger. ``amount_total`` is
        optional in the payload: absent, there is nothing to reconcile against.

        Raises:
            SessionTotalMismatchError: If Stripe's total differs from ``sum(Payment.amount)``.
        """
        amount_total = session.get("amount_total")
        if amount_total is None:
            return
        currency = payments[0].currency
        recorded = to_stripe_amount(sum((p.amount for p in payments), Decimal("0")), currency)
        if int(amount_total) != recorded:
            # Emitted *before* the raise: the rollback takes every database trace of
            # this attempt with it, and the expiry sweep deletes the rows within
            # minutes, so this is the only surviving record of the incident (#750).
            record_session_total_mismatch(
                call_site="webhook",
                payments=payments,
                charged_minor_units=int(amount_total),
                recorded_minor_units=recorded,
                currency=currency,
                session_id=session["id"],
                payment_intent_id=session.get("payment_intent"),
            )
            raise SessionTotalMismatchError(
                f"Stripe charged {amount_total} but recorded Payment total is {recorded} ({currency})"
            )

    @staticmethod
    def _activate_series_passes(session_id: str, ticket_ids: list[uuid.UUID]) -> list[HeldSeriesPass]:
        """Activate any series pass bought in this session (idempotent) and return the activated ones.

        ``.update()`` intentionally skips signals — ids are captured beforehand so
        the purchase notification can be sent explicitly (once, on commit). Each
        activated pass is then backfilled: the extension task only materializes
        tickets for ACTIVE holders, so without this a mid-checkout buyer would
        miss any extension linked while the pass sat PENDING.

        Locks the tiers and events of ``ticket_ids`` and of the backfill first, also without a pass.
        """
        # Imported here to avoid a cycle (series_pass_service -> events.tasks -> services).
        from events.service.series_pass_holder_service import backfill_missing_tickets, lock_before_activation

        # Locked (pk order) after the Payment rows: HeldSeriesPass comes right after Payment.
        pending = list(
            HeldSeriesPass.objects.select_for_update(of=("self",))
            .filter(stripe_session_id=session_id, status=HeldSeriesPass.HeldSeriesPassStatus.PENDING)
            .order_by("pk")
        )
        lock_before_activation(pending, ticket_ids)
        activated_pass_ids = [held_pass.pk for held_pass in pending]
        if not activated_pass_ids:
            return []
        HeldSeriesPass.objects.filter(id__in=activated_pass_ids).update(
            status=HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
        )
        activated = list(HeldSeriesPass.objects.filter(id__in=activated_pass_ids).select_related("series_pass", "user"))
        for held_pass in activated:
            backfill_missing_tickets(held_pass)
        for held_pass_id in activated_pass_ids:
            transaction.on_commit(functools.partial(send_series_pass_purchased, held_pass_id))
        return activated

    @transaction.atomic
    def handle_account_updated(self, event: stripe.Event) -> None:
        """Handle updates to connected Stripe accounts.

        This webhook fires when account details change, including when
        charges_enabled and details_submitted status change during onboarding.
        Syncs the status on whichever model owns the account (Organization or RevelUser).
        """
        if not getattr(event, "account", None):
            # account.updated for the platform's OWN account (only possible if
            # the platform endpoint ever subscribes to it) — nothing to mirror;
            # host-org binding is managed via the admin action.
            # warning, not debug: reaching this branch means the platform
            # endpoint is subscribed to account.updated, which the provisioning
            # command never does — surface the misconfiguration in prod logs.
            logger.warning("stripe_account_updated_platform_self_skipped", event_id=event.id)
            return

        account_data = event.data.object
        account_id = account_data["id"]

        connectable = self._find_connectable(account_id)
        if connectable is None:
            logger.warning("stripe_account_updated_unknown", account_id=account_id)
            return

        # Re-fetch instead of trusting the payload: deliveries can arrive out of order, and a stale payload
        # would overwrite newer state. A Stripe error propagates, so the dedup row rolls back and Stripe retries.
        # The global STRIPE_HTTP_TIMEOUT_SECONDS (per attempt, stripe-python retries twice) bounds this call; there is
        # no dedicated client. If Stripe gives up on the delivery first, its retry finds the committed dedup row.
        sync_account_status(connectable, source="webhook", ref=event.id)
        logger.info(
            "stripe_account_updated",
            account_id=account_id,
            charges_enabled=connectable.stripe_charges_enabled,
            details_submitted=connectable.stripe_details_submitted,
        )

    @staticmethod
    def _find_connectable(account_id: str) -> StripeConnectMixin | None:
        """Look up the model that owns *account_id* (Organization first, then RevelUser)."""
        try:
            return Organization.objects.get(stripe_account_id=account_id)
        except Organization.DoesNotExist:
            pass
        try:
            return RevelUser.objects.get(stripe_account_id=account_id)
        except RevelUser.DoesNotExist:
            return None

    @transaction.atomic
    def handle_charge_refunded(self, event: stripe.Event) -> None:
        """Route a charge.refunded event to the subscription or ticket refund handler.

        Stripe Payment Intents are per-purchase, so a matching MembershipPayment row
        means the refund is for a subscription invoice; otherwise it is a ticket refund.
        """
        charge_data = event.data.object
        payment_intent_id = charge_data.get("payment_intent")

        if not payment_intent_id:
            logger.warning("stripe_refund_missing_intent", charge_id=charge_data.get("id"))
            return

        # Phase 4: Subscription refunds — handled by subscription.lifecycle.
        membership_payment = (
            MembershipPayment.objects.select_for_update().filter(stripe_payment_intent_id=payment_intent_id).first()
        )
        if membership_payment is not None:
            self._handle_subscription_refund(event, membership_payment)
            return
        if self._handle_removed_membership_refund(event, payment_intent_id):
            return

        self._handle_ticket_refunds(event, payment_intent_id)

    def _resolve_refunds(self, charge_data: dict[str, t.Any]) -> list[dict[str, t.Any]]:
        """Return the charge's refunds, from the payload or the Stripe API.

        Payloads rendered at API versions >= 2022-11-15 don't embed the
        charge's refunds list, so any *pinned* webhook endpoint delivers
        ``charge.refunded`` without it — fetch it outbound in that case.
        Embedded refunds (old unpinned endpoints) short-circuit without an
        API call.

        Connected-account events carry ``event.account``; the refunds then
        live on that account, so the request needs the ``Stripe-Account``
        header. A failed call raises, rolling the webhook transaction (and the
        dedup row) back so the Stripe retry reprocesses the event.

        Args:
            charge_data: The Charge object from the webhook payload.

        Returns:
            The charge's refunds as dicts. Empty if the charge has none (or
            the payload carries no charge id).
        """
        embedded = charge_data.get("refunds", {}).get("data", []) or []
        if embedded:
            return list(embedded)
        charge_id = charge_data.get("id")
        if not charge_id:
            return []
        params: dict[str, t.Any] = {"charge": charge_id, "limit": 100}
        if account := getattr(self.event, "account", None):
            params["stripe_account"] = account
        # auto_paging_iter walks past the first page (limit is just page size),
        # so a charge with >100 refunds doesn't silently drop the tail.
        return [dict(refund) for refund in stripe.Refund.list(**params).auto_paging_iter()]

    @transaction.atomic
    def handle_payment_intent_canceled(self, event: stripe.Event) -> None:
        """Handle canceled payment intents.

        This fires when a payment is canceled before being captured.
        For example, when a checkout session expires without payment.
        Supports both single-ticket and batch ticket purchases.
        """
        payment_intent_data = event.data.object
        payment_intent_id = payment_intent_data.get("id")

        if not payment_intent_id:
            logger.warning("stripe_payment_intent_canceled_missing_id")
            return

        # Find all payments by payment_intent_id (supports batch purchases). Locked
        # with select_for_update(of=("self",)) — mirroring handle_charge_refunded —
        # so a concurrent reclaim on the same rows (cleanup_expired_payments,
        # cancel_pending_checkout) serializes instead of both reading PENDING and
        # both decrementing the tier from the same unlocked snapshot. No outbound
        # Stripe call happens in this handler, so holding the lock for its duration
        # is safe (#632).
        payments = list(
            Payment.objects.select_for_update(of=("self",))
            .filter(stripe_payment_intent_id=payment_intent_id)
            .order_by("pk")
        )

        if not payments:
            # This is expected for sessions that expire naturally before payment
            logger.debug("stripe_payment_intent_canceled_unknown", payment_intent_id=payment_intent_id)
            return

        # Only process pending payments
        pending_payments = [p for p in payments if p.status == Payment.PaymentStatus.PENDING]
        if not pending_payments:
            logger.info(
                "stripe_payment_intent_canceled_no_pending",
                payment_intent_id=payment_intent_id,
                payment_count=len(payments),
            )
            return

        # Read the tickets in a NEW statement, after the Payment lock is held: a cancel path locks
        # the Payment but changes only the Ticket, so the locking statement cannot be trusted
        # for ticket state (READ COMMITTED re-checks only a changed locked row).
        tickets_by_id = Ticket.objects.select_related("tier").in_bulk(p.ticket_id for p in pending_payments)

        raw_response = dict(event)
        canceled_tickets = []
        released_discount_code_ids: list[uuid.UUID | None] = []
        affected_event_ids: set[uuid.UUID] = set()

        # Cancel any series pass stranded by the dead checkout FIRST, releasing its
        # quantity_sold so the buyer can purchase again — pass row before tier rows,
        # matching SeriesPassPurchaseService.purchase's lock order to avoid
        # deadlocking against a concurrent purchase on the same pass. Imported here
        # to avoid a cycle (series_pass_service -> events.tasks -> services).
        from events.service.series_pass_service import expire_stranded_held_passes

        expire_stranded_held_passes({p.stripe_session_id for p in pending_payments})

        for payment in pending_payments:
            # Update payment status to failed
            payment.status = Payment.PaymentStatus.FAILED
            payment.raw_response = stripe_payload_to_store(payment, raw_response)
            payment.save(update_fields=["status", "raw_response"])

            # Cancel the ticket
            ticket = tickets_by_id[payment.ticket_id]
            already_cancelled = ticket.status == Ticket.TicketStatus.CANCELLED
            was_pending = ticket.status == Ticket.TicketStatus.PENDING
            ticket.status = Ticket.TicketStatus.CANCELLED
            ticket.save(update_fields=["status"])

            # Restore ticket quantity (guard against underflow if row is already at 0).
            # Skip if already CANCELLED: a PENDING payment can be paired with an
            # already-CANCELLED ticket (e.g. cancel_ticket_by_user already released
            # the slot) whose capacity must not be released a second time. Safe by
            # invariant today -- a PENDING payment has no payment_intent_id, so this
            # handler can't match it -- but mirrors handle_charge_refunded's guard for
            # consistency and defense-in-depth (#632).
            if not already_cancelled:
                TicketTier.objects.filter(pk=ticket.tier.pk, quantity_sold__gt=0).update(
                    quantity_sold=F("quantity_sold") - 1
                )
            if was_pending:
                released_discount_code_ids.append(ticket.discount_code_id)
            affected_event_ids.add(ticket.event_id)
            canceled_tickets.append(ticket)

        # Unfinished checkout: give back the discount uses of the tickets that were still PENDING.
        # After the whole tier loop so DiscountCode rows are locked after every tier row
        # (apply_discount's order); see discount_code_service.release_discount_uses.
        discount_code_service.release_discount_uses(released_discount_code_ids)

        # One enqueue per event regardless of how many tickets cancelled inside it.
        for event_id in affected_event_ids:
            enqueue_waitlist_processing(event_id)

        logger.info(
            "stripe_payment_intent_canceled_processed",
            payment_intent_id=payment_intent_id,
            payment_count=len(canceled_tickets),
            ticket_ids=[str(t.id) for t in canceled_tickets],
        )
