"""Membership-subscription handlers for the Stripe webhook dispatcher.

Mixin methods for :class:`events.service.stripe_webhooks.StripeEventHandler`,
split out to keep that module under the file-length cap. The dispatch map and
dedup gate stay in ``stripe_webhooks``; these methods mirror Stripe
subscription/invoice state onto the local rows via ``subscription.stripe.sync``
and route full charge refunds through ``subscription.refunds``.
"""

import functools
import typing as t
import uuid

import stripe
import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from events.models import MembershipPayment, MembershipSubscription, Refund
from events.service import sale_record_refunds, stripe_incidents
from events.service.stripe_webhook_refunds import _stripe_refund_outcome, is_refund_failure_delivery
from events.service.subscription import refunds as subscription_refunds
from events.service.subscription.stripe import checkout as subscription_stripe_checkout
from events.service.subscription.stripe import plan_change as subscription_stripe_plan_change
from events.service.subscription.stripe import sync as subscription_stripe_sync
from events.service.subscription.stripe.payloads import stripe_account_kwargs
from events.utils.currency import from_stripe_amount, to_stripe_amount
from events.utils.subscription_periods import is_calendar_plan
from notifications.signals.payment import send_refund_failed

logger = structlog.get_logger(__name__)


def cancel_unlinked_stripe_subscription(
    subscription: MembershipSubscription, stripe_sub_id: str, *, reason: str
) -> bool:
    """Close a Stripe Subscription we refused to link onto a terminal row.

    Call it outside any row lock: the webhook runs it post-commit, and the nightly
    ``events.cancel_unlinked_stripe_subscriptions`` runs it again while Stripe still reports
    the subscription as live. ``stripe_sub_id`` is stamped on the in-memory instance
    only — the terminal row must not carry a link the rest of the pipeline would act
    on — which is all ``cancel_stripe_subscription_best_effort`` needs to address the
    Stripe object. Never save ``subscription`` after this call.

    Returns:
        True when the Stripe side is known to be closed. A failure is logged, not raised.
    """
    subscription.stripe_subscription_id = stripe_sub_id
    return subscription_stripe_checkout.cancel_stripe_subscription_best_effort(subscription, reason=reason)


class SubscriptionWebhookHandlersMixin:
    """Membership subscription webhook handlers (Phases 2-4)."""

    if t.TYPE_CHECKING:
        # Provided by the host StripeEventHandler; declared for mypy only.
        def _resolve_refunds(self, charge_data: dict[str, t.Any]) -> list[dict[str, t.Any]]: ...

    @staticmethod
    def _event_account_owns(event: stripe.Event, subscription: MembershipSubscription) -> bool:
        """Whether this delivery's connected account owns ``subscription``.

        Mirrors :func:`stripe_account_kwargs`' host-org rule rather than
        inventing a second one: a platform-endpoint delivery carries no
        ``account``, and an org sitting on the platform's own Stripe account is
        addressed without ``stripe_account`` — so both render as "no connected
        account" and must compare equal.

        Args:
            event: The inbound Stripe event.
            subscription: The row the event's metadata resolved to.

        Returns:
            ``True`` when the event may act on this row.
        """
        event_account = getattr(event, "account", "") or ""
        org_account = subscription.organization.stripe_account_id or ""
        if org_account == settings.STRIPE_ACCOUNT:
            org_account = ""
        if event_account == settings.STRIPE_ACCOUNT:
            event_account = ""
        return event_account == org_account

    def handle_subscription_checkout_completed(self, event: stripe.Event) -> None:
        """Link the Stripe Subscription a completed Checkout Session created.

        In ``mode=subscription`` the Stripe Subscription only exists once the
        session completes, so the local PENDING row (created at session mint
        time with ``stripe_checkout_session_id`` set) has no
        ``stripe_subscription_id`` until this event. Everything downstream
        (``customer.subscription.*`` sync, ``invoice.paid`` → ACTIVE + member
        grant) keys off that id, so this link is what plugs the row into the
        existing pipeline.

        Sessions without our ``membership_subscription_id`` metadata are
        ignored — orgs can run their own subscription checkouts on the same
        Connect account.
        """
        session = event.data.object
        raw_id = (session.get("metadata") or {}).get("membership_subscription_id")
        if not raw_id:
            logger.info("subscription_checkout_completed_no_metadata", session_id=session.get("id"))
            return
        try:
            subscription_pk = uuid.UUID(raw_id)
        except ValueError:
            logger.warning(
                "subscription_checkout_completed_bad_metadata",
                session_id=session.get("id"),
                membership_subscription_id=raw_id,
            )
            return

        subscription = (
            MembershipSubscription.objects.select_for_update(of=("self",))
            .select_related("organization")
            .filter(pk=subscription_pk)
            .first()
        )
        if subscription is None:
            # A paid session whose metadata matches nothing: Stripe created a
            # Subscription that will keep billing, and reconcile walks local
            # rows only, so it can never find this. Alert rather than shrug.
            stripe_incidents.record_subscription_checkout_without_row(
                session_id=str(session.get("id") or ""),
                membership_subscription_id=raw_id,
            )
            return

        # Connect authorization: ``membership_subscription_id`` is the only
        # attacker-choosable correlation key in the whole subscription pipeline
        # (everything downstream keys on Stripe-generated ``sub_``/``in_`` ids).
        # Every org holds a direct-charge Standard account and can mint a
        # Session with arbitrary metadata on it, so without this check an org
        # could link — and then drive — a subscription row belonging to another
        # org. Never raise: a 5xx here would wedge Stripe redelivery.
        if not self._event_account_owns(event, subscription):
            logger.warning(
                "subscription_checkout_completed_account_mismatch",
                session_id=session.get("id"),
                subscription_id=str(subscription.pk),
                event_account=getattr(event, "account", "") or "",
            )
            return

        stripe_sub = session.get("subscription")
        stripe_sub_id = stripe_sub.get("id") if isinstance(stripe_sub, dict) else stripe_sub
        if not stripe_sub_id:
            logger.warning(
                "subscription_checkout_completed_missing_subscription",
                session_id=session.get("id"),
                subscription_id=str(subscription.pk),
            )
            return
        if subscription.is_terminal:
            # The row was terminalized (immediate cancel, ban, refund
            # auto-cancel) while this session was still payable, and the member
            # paid it anyway. Linking would revive a deliberately frozen row and
            # grant a membership nobody is entitled to; leaving the new Stripe
            # Subscription open would let it bill forever. So: alert, and close
            # the Stripe side after commit — never a network call under this row
            # lock. If that cancel fails, the nightly reconcile sends it again.
            stripe_incidents.record_subscription_checkout_while_terminal(
                subscription_id=str(subscription.pk),
                status=subscription.status,
                session_id=str(session.get("id") or ""),
                stripe_subscription_id=stripe_sub_id,
            )
            transaction.on_commit(
                functools.partial(
                    cancel_unlinked_stripe_subscription,
                    subscription,
                    stripe_sub_id,
                    reason="checkout_completed_while_terminal",
                )
            )
            return

        if subscription.stripe_subscription_id == stripe_sub_id:
            # Idempotent redelivery — the link already stands. The backfill below
            # still runs: ``stripe_webhooks.replay`` routes redelivered
            # subscription checkouts back through this handler precisely so a
            # dropped first ``invoice.paid`` self-heals, and returning here would
            # make that dead code. The backfill is a no-op once the invoice has a
            # ledger row, so redelivery stays idempotent.
            self._backfill_initial_invoice(session, subscription)
            return

        subscription.stripe_subscription_id = stripe_sub_id
        subscription.save(update_fields=["stripe_subscription_id", "updated_at"])
        logger.info(
            "subscription_checkout_completed_linked",
            session_id=session.get("id"),
            subscription_id=str(subscription.pk),
            stripe_subscription_id=stripe_sub_id,
        )
        # Out-of-order delivery guard: Stripe guarantees no event ordering, and
        # for ``mode=subscription`` the first ``invoice.paid`` fires almost
        # simultaneously with this event. If the invoice event arrived FIRST it
        # found no local row carrying this ``stripe_subscription_id`` and was
        # silently dropped (its dedup row committed as HANDLED, so Stripe never
        # retries it) — losing the member's first payment from the ledger and
        # leaving the row PENDING. Replay the already-paid initial invoice now.
        self._backfill_initial_invoice(session, subscription)

    @staticmethod
    def _backfill_initial_invoice(session: t.Any, subscription: MembershipSubscription) -> None:
        """Record the checkout's first invoice if its ``invoice.paid`` was dropped.

        No-op when *this invoice* is already recorded (the normal ordering), when
        the session carries no invoice reference, or when the invoice isn't paid
        yet (async payment methods — the later ``invoice.paid`` now resolves
        against the freshly-linked row). The guard is scoped to the invoice id,
        not to the subscription: a revival reuses the same row and keeps the
        member's whole payment history, so a subscription-wide ``exists()`` would
        disable this self-heal for exactly the flow that needs it. This mirrors
        the reconcile task's own ledger backfill.

        The ``Invoice.retrieve`` runs while holding this member's row lock — the
        documented single-member-blast-radius trade for webhook paths — and a
        Stripe failure propagates so the whole delivery (including the link and
        the dedup row) rolls back and Stripe redelivers.
        """

        def mirror_subscription() -> None:
            stripe_sub = stripe.Subscription.retrieve(
                t.cast(str, subscription.stripe_subscription_id), **stripe_account_kwargs(subscription.organization)
            )
            subscription_stripe_sync.sync_subscription_from_stripe(dict(stripe_sub))

        invoice_ref = session.get("invoice")
        invoice_id = invoice_ref.get("id") if isinstance(invoice_ref, dict) else invoice_ref
        if not invoice_id:
            if is_calendar_plan(subscription.plan):
                # A free calendar stub (``proration_behavior="none"``) may open no invoice at all, so
                # no ``invoice.paid`` will ever activate the row; and any ``customer.subscription.*``
                # that beat this link was dropped. Mirror the Subscription itself.
                mirror_subscription()
            return
        if MembershipPayment.objects.filter(stripe_invoice_id=invoice_id).exists():
            return
        # Expand down to the PaymentIntent so record_stripe_payment_from_invoice
        # can read the intent id and the collected application fee (not readable
        # on the Invoice at the pinned dahlia API version) without a second fetch.
        invoice = stripe.Invoice.retrieve(
            invoice_id,
            expand=["payments.data.payment.payment_intent"],
            **stripe_account_kwargs(subscription.organization),
        )
        if invoice.get("status") != "paid":
            return
        subscription_stripe_sync.record_stripe_payment_from_invoice(dict(invoice), succeeded=True)
        logger.info(
            "subscription_checkout_initial_invoice_backfilled",
            subscription_id=str(subscription.pk),
            stripe_invoice_id=invoice_id,
        )
        subscription.refresh_from_db(fields=["current_period_end"])
        if subscription.current_period_end is None and is_calendar_plan(subscription.plan):
            # A free stub's invoice can carry no lines, so it yields no period; the dropped
            # ``customer.subscription.*`` would have set it. Mirror the Subscription itself.
            mirror_subscription()

    def handle_subscription_checkout_expired(self, event: stripe.Event) -> None:
        """Free the cap slot held by an abandoned ONLINE checkout.

        A PENDING row is created before the member is redirected to Stripe, so
        an abandoned session leaves a row that counts against the plan's
        ``max_subscriptions`` cap (and its ``sold_out`` flag) until the same
        user happens to retry. Stripe fires ``checkout.session.expired`` when
        the session's ``expires_at`` passes — clear the stranded row then.
        Sessions without our ``membership_subscription_id`` metadata (ticket
        checkouts, org-run sessions) are ignored; the nightly reconcile sweep
        backstops a dropped delivery of this event.
        """
        session = event.data.object
        raw_id = (session.get("metadata") or {}).get("membership_subscription_id")
        if not raw_id:
            return
        try:
            subscription_pk = uuid.UUID(raw_id)
        except ValueError:
            logger.warning(
                "subscription_checkout_expired_bad_metadata",
                session_id=session.get("id"),
                membership_subscription_id=raw_id,
            )
            return
        subscription = (
            MembershipSubscription.objects.select_for_update()
            .filter(
                pk=subscription_pk,
                status=MembershipSubscription.SubscriptionStatus.PENDING,
            )
            .first()
        )
        if subscription is None:
            return  # already completed, cleared, or superseded — nothing to free
        if subscription.stripe_subscription_id:
            return  # session completed after all (out-of-order delivery) — leave it
        if subscription.stripe_checkout_session_id != session.get("id"):
            return  # row already carries a newer session — expiring the old one frees nothing
        subscription_stripe_checkout.clear_stale_pending_checkout(subscription)
        logger.info(
            "subscription_checkout_expired_cleared",
            session_id=session.get("id"),
            subscription_id=str(subscription_pk),
        )

    @staticmethod
    def _succeeded_refund_cents(refunds: list[dict[str, t.Any]]) -> int:
        """Sum the refunds that Stripe says ``succeeded``, in minor units.

        ``charge.amount_refunded`` counts pending refunds too, so it is not used for this.
        A refund without a status counts as pending (see ``_stripe_refund_outcome``).
        """
        return sum(
            int(refund.get("amount") or 0)
            for refund in refunds
            if _stripe_refund_outcome(refund) == Refund.RefundStatus.SUCCEEDED
        )

    @staticmethod
    def _latest_refund_id(refunds: list[dict[str, t.Any]]) -> str:
        """Return the id of the newest refund in ``refunds``, or ``""`` if there is none.

        Stripe returns refunds newest-first, so the head is the refund the delivery is about.
        ``refunds`` comes from ``_resolve_refunds`` (on the host handler), which fetches the list
        from Stripe with the connected-account header. That fetch runs while this member's row lock is held, the
        documented single-member-blast-radius trade for the subscription webhook paths. A Stripe
        failure propagates, so Stripe redelivers the event.
        """
        return t.cast(str, refunds[0].get("id") or "") if refunds else ""

    @staticmethod
    def _record_partial_refund(
        membership_payment: MembershipPayment,
        amount_refunded: int,
        refund_id: str,
    ) -> None:
        """Stamp the refund audit trail for a partially-refunded membership charge.

        Deliberately leaves ``status`` at SUCCEEDED: only a full refund revokes
        the period. Downstream fee invoicing and referral payouts are unchanged
        by design — netting a partial refund out of an already-issued platform
        fee invoice needs a credit note, which is a separate decision.

        The date moves only when the refunded amount goes up, as for a sale record
        (``sale_record_refunds.apply_membership_refunds``): the revenue report puts the refund in
        a period by it.

        Args:
            membership_payment: The matched ledger row.
            amount_refunded: Cumulative succeeded refund amount, in minor units.
            refund_id: The Stripe refund id, from :meth:`_latest_refund_id`.
        """
        refunded = from_stripe_amount(amount_refunded, membership_payment.currency)
        if refunded > (membership_payment.refund_amount or 0):
            membership_payment.refunded_at = timezone.now()
        membership_payment.refund_amount = refunded
        if refund_id:
            membership_payment.stripe_refund_id = refund_id
        membership_payment.save(
            update_fields=["refund_amount", "refunded_at", "stripe_refund_id", "updated_at"],
        )

    def _apply_succeeded_refunds(
        self,
        membership_payment: MembershipPayment,
        *,
        succeeded_cents: int,
        amount_cents: int | None,
        refund_id: str,
        may_reopen: bool,
    ) -> None:
        """Bring a MembershipPayment in line with the sum of its succeeded refunds.

        - The succeeded refunds cover the charge: delegate to ``subscription_refunds.refund_payment``.
          It marks the row REFUNDED and, if the refund covers the current period, cancels the
          subscription. The Stripe-side cancel runs after commit, so no network call happens under
          the row locks held here.
        - They cover part of it: record the partial refund; the member keeps the period.
        - They cover less than before (a refund failed later): the row loses the amount, and a
          REFUNDED row goes back to SUCCEEDED when ``may_reopen``. The subscription stays cancelled.

        Args:
            membership_payment: The locked ledger row.
            succeeded_cents: The sum of the succeeded refunds, in minor units.
            amount_cents: The charged amount, in minor units (None when unknown).
            refund_id: The Stripe refund id to stamp.
            may_reopen: Whether a REFUNDED row may go back to SUCCEEDED.
        """
        if amount_cents is not None and succeeded_cents >= amount_cents > 0:
            if membership_payment.status != MembershipPayment.PaymentStatus.REFUNDED:
                payment = subscription_refunds.refund_payment(membership_payment, recorded_by=None)
                if refund_id:
                    # Parity with the ticket side, which stamps the refund id on every refund it applies.
                    # refund_payment is shared with staff-recorded refunds, which have no Stripe refund
                    # to point at, so the id is stamped here rather than inside it.
                    payment.stripe_refund_id = refund_id
                    payment.save(update_fields=["stripe_refund_id", "updated_at"])
            return

        if membership_payment.status == MembershipPayment.PaymentStatus.REFUNDED:
            if may_reopen:
                membership_payment.status = MembershipPayment.PaymentStatus.SUCCEEDED
                self._record_remaining_refund(membership_payment, succeeded_cents, refund_id)
            return

        if succeeded_cents > 0:
            if not may_reopen and membership_payment.refund_amount is not None:
                # Stripe can list a failure before its event arrives. Only the failure event may lower the
                # amount, because it also alerts the staff.
                succeeded_cents = max(
                    succeeded_cents, to_stripe_amount(membership_payment.refund_amount, membership_payment.currency)
                )
            # ``succeeded_cents`` is cumulative, so a later top-up that reaches the full charge
            # falls through to the branch above and flips to REFUNDED.
            self._record_partial_refund(membership_payment, succeeded_cents, refund_id)
        elif membership_payment.refund_amount is not None and may_reopen:
            self._record_remaining_refund(membership_payment, 0, refund_id)

    def _record_remaining_refund(
        self, membership_payment: MembershipPayment, succeeded_cents: int, refund_id: str
    ) -> None:
        """Set the refund audit fields after a refund failed: what is still refunded, or nothing."""
        if succeeded_cents > 0:
            self._record_partial_refund(membership_payment, succeeded_cents, refund_id)
            membership_payment.save(update_fields=["status", "updated_at"])
            return
        membership_payment.refund_amount = None
        membership_payment.refunded_at = None
        membership_payment.save(update_fields=["status", "refund_amount", "refunded_at", "updated_at"])

    def _handle_subscription_refund(
        self,
        event: stripe.Event,
        membership_payment: MembershipPayment,
    ) -> None:
        """Apply a charge.refunded event to a MembershipPayment.

        Only refunds that Stripe says ``succeeded`` count (#1507). ``charge.amount_refunded`` also
        counts pending refunds, so a pending full refund must not mark the payment REFUNDED or
        cancel the subscription: that cancel cannot be undone. The ``refund.updated`` event applies
        the refund when it succeeds (:meth:`_handle_subscription_refund_object`).

        The refunds are always read from Stripe, under the row lock that the caller holds. The event can
        arrive after a refund failed, and its own list still says ``succeeded``.

        Idempotent on already-REFUNDED rows. ``charge.refunded`` fires for both
        partial and full refunds, but only a fully refunded charge flips the
        MembershipPayment to REFUNDED and triggers the auto-cancel path; a
        partial refund is recorded on the audit-trail fields and otherwise left
        alone (see :meth:`_record_partial_refund`).

        Args:
            event: The Stripe webhook event.
            membership_payment: The MembershipPayment row matched by payment_intent_id.
        """
        if membership_payment.status == MembershipPayment.PaymentStatus.REFUNDED:
            # Idempotent: re-delivered webhook for an already-processed refund.
            return

        charge_data = event.data.object
        amount = charge_data.get("amount")
        amount_refunded = charge_data.get("amount_refunded")
        # Only the id, so the list comes from Stripe: a charge with its own list (an endpoint without a pinned
        # version) can be older than a failure that is already applied (#2141). Read before any write, so a
        # Stripe failure aborts the delivery with the ledger untouched.
        refunds = self._resolve_refunds({"id": charge_data.get("id")})
        if amount_refunded is None:
            # Nothing to record, and ``from_stripe_amount(None, ...)`` would
            # TypeError into a 500 — which rolls the dedup row back and puts
            # Stripe into a retry loop that can never succeed. Drop instead.
            logger.warning(
                "stripe_subscription_refund_amount_missing",
                payment_intent_id=charge_data.get("payment_intent"),
                membership_payment_id=str(membership_payment.id),
            )
            return
        # No refund object anywhere: fall back to the charge total, so the ledger still records the money moved.
        succeeded_cents = self._succeeded_refund_cents(refunds) if refunds else int(amount_refunded)
        self._apply_succeeded_refunds(
            membership_payment,
            succeeded_cents=succeeded_cents,
            amount_cents=amount,
            refund_id=self._latest_refund_id(refunds),
            may_reopen=False,
        )
        logger.info(
            "stripe_subscription_refund_processed",
            payment_intent_id=charge_data.get("payment_intent"),
            membership_payment_id=str(membership_payment.id),
            subscription_id=str(membership_payment.subscription_id),
            amount=amount,
            amount_refunded=amount_refunded,
            succeeded_refunded=succeeded_cents,
        )

    def _handle_subscription_refund_object(self, event: stripe.Event, payment_intent_id: str) -> None:
        """Apply a ``refund.updated`` or ``refund.failed`` event to a MembershipPayment (#1507).

        A pending refund that succeeds now counts and may cancel the subscription. A refund that
        fails or is canceled later reopens a REFUNDED payment (REFUNDED -> SUCCEEDED, the refund
        amount follows the refunds that remain). The subscription stays cancelled: the member
        subscribes again if wanted. Staff get the ERROR log ``membership_refund_failed`` and a
        REFUND_FAILED notification. The member gets no email, because no "refunded" email exists
        for a membership.

        The charge's refunds are fetched under the MembershipPayment row lock (as in the
        ``charge.refunded`` path), so the list is never older than the last committed failure.
        """
        refund = event.data.object
        membership_payment = (
            MembershipPayment.objects.select_for_update(of=("self",))
            .select_related("subscription__plan", "subscription__organization", "subscription__user")
            .filter(stripe_payment_intent_id=payment_intent_id)
            .first()
        )
        if membership_payment is None:  # removed with its account
            self._handle_removed_membership_refund(event, payment_intent_id)
            return
        # Fetched under the row lock, like the charge.refunded path: a failure that commits meanwhile
        # waits for the lock, so the list is current when it is applied. The cost is one Stripe call
        # while one MembershipPayment row is locked (the accepted single-row trade, as in the refund paths).
        charge_id = refund.get("charge")
        by_id = self._refunds_by_id({"id": charge_id}) if charge_id else {}
        # The list is current, the payload may be a late retry: the payload only fills a gap.
        effective = by_id.setdefault(str(refund.get("id")), dict(refund))
        refunds = list(by_id.values())

        previous_status = membership_payment.status
        failed = _stripe_refund_outcome(effective) == Refund.RefundStatus.FAILED
        self._apply_succeeded_refunds(
            membership_payment,
            succeeded_cents=self._succeeded_refund_cents(refunds),
            amount_cents=to_stripe_amount(membership_payment.amount, membership_payment.currency),
            refund_id=self._latest_refund_id(refunds),
            may_reopen=failed,
        )
        # One alert per failure: refund.failed and refund.updated both fire for it.
        if (event.type, effective.get("status")) in (("refund.failed", "failed"), ("refund.updated", "canceled")):
            self._report_failed_subscription_refund(membership_payment, effective, previous_status, payment_intent_id)

    def _refunds_by_id(self, charge: dict[str, t.Any]) -> dict[str, dict[str, t.Any]]:
        """The refunds of ``charge`` by their Stripe id, newest first."""
        return {str(listed.get("id")): listed for listed in self._resolve_refunds(charge)}

    def _handle_removed_membership_refund(self, event: stripe.Event, payment_intent_id: str) -> bool:
        """Apply a refund event to the record of a membership payment that an account deletion removed.

        Call it after the lock on the live payment found no row. Only the record changes. When the refund
        failed, the staff get the same notice as for a live payment, without the member.

        Returns:
            Whether there is such a record.
        """
        record = sale_record_refunds.lock_membership_record(payment_intent_id)
        if record is None:
            return False
        obj = event.data.object
        is_charge = event.type == "charge.refunded"
        # Only the id, so the list comes from Stripe: a charge with its own list (an endpoint without a pinned
        # version) can be older than a failure that is already on the record.
        charge = {"id": obj.get("id") if is_charge else obj.get("charge")}
        # Under the lock of one record, as for a live payment: see _handle_subscription_refund_object.
        by_id = self._refunds_by_id(charge) if charge.get("id") else {}
        failed = False
        if not is_charge:
            effective = by_id.setdefault(str(obj.get("id")), dict(obj))
            failed = _stripe_refund_outcome(effective) == Refund.RefundStatus.FAILED
        succeeded_cents = self._succeeded_refund_cents(list(by_id.values()))
        if is_charge and not by_id:
            succeeded_cents = int(obj.get("amount_refunded") or 0)
        sale_record_refunds.apply_membership_refunds(record, succeeded_cents, may_reopen=failed)
        logger.info("stripe_removed_membership_refund_processed", record_id=str(record.pk), failed=failed)
        if failed and record.organization is not None and is_refund_failure_delivery(event):
            logger.error(
                "removed_membership_refund_failed",
                record_id=str(record.pk),
                organization_id=str(record.organization_id),
                refund_id=obj.get("id"),
            )
            send_refund_failed(
                organization=record.organization,
                refund_id=str(obj.get("id") or ""),
                payment_intent_id=payment_intent_id,
                refund_amount=from_stripe_amount(int(obj.get("amount") or 0), record.currency),
                currency=record.currency,
                failure_reason=str(obj.get("failure_reason") or ""),
                holder_name="",
                holder_email="",
                plan_name=record.item_name,
            )
        return True

    @staticmethod
    def _report_failed_subscription_refund(
        membership_payment: MembershipPayment,
        refund: dict[str, t.Any],
        previous_status: str,
        payment_intent_id: str,
    ) -> None:
        """Log the ERROR ``membership_refund_failed`` (ids only) and notify the staff."""
        subscription = membership_payment.subscription
        logger.error(
            "membership_refund_failed",
            payment_id=str(membership_payment.id),
            subscription_id=str(subscription.id),
            payment_intent_id=payment_intent_id,
            organization_id=str(subscription.organization_id),
            refund_id=refund.get("id"),
            status=refund.get("status"),
            failure_reason=refund.get("failure_reason"),
            previous_status=previous_status,
        )
        holder = subscription.user
        assert holder is not None  # noqa: S101  # ONLINE (Stripe) rows always have an account (#1874)
        send_refund_failed(
            organization=subscription.organization,
            refund_id=str(refund.get("id") or ""),
            payment_intent_id=payment_intent_id,
            refund_amount=from_stripe_amount(int(refund.get("amount") or 0), membership_payment.currency),
            currency=membership_payment.currency,
            failure_reason=str(refund.get("failure_reason") or ""),
            holder_name=holder.get_display_name(),
            holder_email=holder.email,
            plan_name=subscription.plan.name,
            subscription_cancelled_by_refund=(
                previous_status == MembershipPayment.PaymentStatus.REFUNDED
                and subscription.status == MembershipSubscription.SubscriptionStatus.CANCELLED
            ),
        )

    def handle_subscription_schedule_released(self, event: stripe.Event) -> None:
        """Clear the local pending-downgrade fields once Stripe releases a schedule.

        Two cases need this. First, ``release_online_schedule`` clears
        ``stripe_schedule_id``/``pending_plan`` locally *before* cancel/pause
        makes its own Stripe call; if that call raises, the enclosing atomic
        block rolls the clear back while the Stripe-side release stands — and no
        price swap follows, so ``_apply_stripe_price_swap`` never repairs it.
        The row would advertise a downgrade Stripe will never apply, and
        ``_validate_change_plan_state`` would block any further plan change.
        Second, an org can release a schedule straight from the Stripe Dashboard.

        Leaves ``plan`` alone: a schedule completing into a legitimately applied
        downgrade emits this alongside ``customer.subscription.updated``, and
        that is the path that owns the plan swap.
        """
        schedule = event.data.object
        schedule_id = schedule.get("id")
        if not schedule_id:
            return
        subscription = (
            MembershipSubscription.objects.select_for_update(of=("self",))
            .filter(stripe_schedule_id=schedule_id)
            .first()
        )
        if subscription is None:
            return
        subscription_stripe_plan_change.clear_schedule_fields(subscription)
        logger.info(
            "subscription_schedule_released_cleared",
            subscription_id=str(subscription.pk),
            stripe_schedule_id=schedule_id,
        )

    def handle_customer_subscription_created(self, event: stripe.Event) -> None:
        """Mirror Stripe Subscription state when Stripe confirms creation."""
        subscription_stripe_sync.sync_subscription_from_stripe(dict(event.data.object))

    def handle_customer_subscription_updated(self, event: stripe.Event) -> None:
        """Mirror status / period / cancel_at_period_end onto the local row."""
        subscription_stripe_sync.sync_subscription_from_stripe(dict(event.data.object))

    def handle_customer_subscription_deleted(self, event: stripe.Event) -> None:
        """Stripe-side cancellation (immediate or end-of-period) — mark terminal."""
        subscription_stripe_sync.sync_subscription_from_stripe(dict(event.data.object))

    def handle_invoice_paid(self, event: stripe.Event) -> None:
        """Record a SUCCEEDED MembershipPayment + revive PENDING/PAST_DUE → ACTIVE."""
        subscription_stripe_sync.record_stripe_payment_from_invoice(dict(event.data.object), succeeded=True)

    def handle_invoice_payment_failed(self, event: stripe.Event) -> None:
        """Record a FAILED MembershipPayment + transition subscription to PAST_DUE."""
        subscription_stripe_sync.record_stripe_payment_from_invoice(dict(event.data.object), succeeded=False)

    def handle_invoice_payment_action_required(self, event: stripe.Event) -> None:
        """Handle an off-session renewal blocked on SCA/3DS confirmation.

        The invoice stays open (no immediate ``payment_failed``), so without
        this hook an SCA-stuck renewal would surface only via a much later
        failure event or the nightly reconcile. Routing through the failed
        branch transitions the sub to PAST_DUE and fires the payment-failed
        dunning notification (whose portal link is where the member completes
        the confirmation). The monotonicity guard in
        ``record_stripe_payment_from_invoice`` keeps a later ``invoice.paid``
        (or an out-of-order one) authoritative for the ledger.
        """
        subscription_stripe_sync.record_stripe_payment_from_invoice(dict(event.data.object), succeeded=False)
