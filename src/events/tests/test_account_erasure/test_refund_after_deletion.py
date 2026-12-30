"""A refund that Revel created, settled after account deletion removed its ticket.

The account deletion goes through the API, and its task runs as an after-commit step. The helpers run
those steps with ``TestCase.captureOnCommitCallbacks(execute=True)``.
"""

import hashlib
import hmac
import json
import time
import typing as t
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.core import mail
from django.db import transaction
from django.test import TestCase
from django.test.client import Client
from structlog.testing import capture_logs

from accounts.models import RevelUser
from events.models import (
    Event,
    Organization,
    OrganizationStaff,
    Payment,
    PermissionMap,
    PermissionsSchema,
    PlatformFeeRecord,
    Refund,
    SaleRecordRefund,
    Ticket,
)
from events.service import refund_service
from events.tests.test_account_erasure.conftest import delete_through_api, make_payment, make_ticket
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.registry import get_template

pytestmark = pytest.mark.django_db

Factory = t.Callable[[timedelta], Event]

_SECRET = "whsec_after_deletion"
_ACCOUNT = "acct_after_deletion"
_REASON = "expired_or_canceled_card"
_SENTENCE = "The refund of 10.00 EUR for a ticket that is no longer in Revel did not go through at Stripe."


@pytest.fixture(autouse=True)
def outside_services(settings: t.Any) -> t.Iterator[None]:
    """Set the webhook secret and never run the credit-note task."""
    from events.tasks import generate_attendee_credit_note_task

    settings.STRIPE_WEBHOOK_SECRETS = [_SECRET]
    with patch.object(generate_attendee_credit_note_task, "delay"):
        yield


@pytest.fixture
def connected_organization(organization: Organization) -> Organization:
    """The organization, bound to a connected Stripe account."""
    organization.stripe_account_id = _ACCOUNT
    organization.save(update_fields=["stripe_account_id"])
    return organization


def _post_webhook(event_type: str, obj: dict[str, t.Any], event_id: str, account: str = _ACCOUNT) -> None:
    """Post a signed event to the webhook URL, as Stripe does."""
    body = json.dumps(
        {
            "id": event_id,
            "object": "event",
            "type": event_type,
            "livemode": False,
            "account": account,
            "data": {"object": obj},
        }
    )
    timestamp = int(time.time())
    signature = hmac.new(_SECRET.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(
            "/api/stripe/webhook",
            data=body,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=f"t={timestamp},v1={signature}",
        )
    assert response.status_code == 200, response.content


def _delete_account(user: RevelUser) -> None:
    """Delete the account through the API and run its after-commit steps."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        delete_through_api(user)


def _issue_refund(payment: Payment, stripe_id: str = "re_removed") -> dict[str, t.Any]:
    """Create a refund as Revel does; return the Stripe refund object (status ``pending``)."""
    with patch("stripe.Refund.create", return_value=MagicMock(id=stripe_id)) as create, transaction.atomic():
        refund_service.issue_refund(
            payment,
            amount=None,
            initiated_by=None,
            reason="",
            source=Refund.Source.USER_CANCELLATION,
        )
    return {
        "object": "refund",
        "id": stripe_id,
        "amount": create.call_args.kwargs["amount"],
        "currency": "eur",
        "payment_intent": payment.stripe_payment_intent_id,
        "charge": "ch_after_deletion",
        "metadata": create.call_args.kwargs["metadata"],
        "failure_reason": None,
        "status": "pending",
    }


def _settled(refund: dict[str, t.Any], status: str) -> dict[str, t.Any]:
    return {**refund, "status": status, "failure_reason": _REASON if status == "failed" else None}


def _charge(refund: dict[str, t.Any]) -> dict[str, t.Any]:
    return {
        "object": "charge",
        "id": "ch_after_deletion",
        "payment_intent": refund["payment_intent"],
        "refunds": {"data": [refund]},
    }


def _failures() -> list[Notification]:
    return list(Notification.objects.filter(notification_type=NotificationType.REFUND_FAILED))


def _unmatched() -> int:
    return Notification.objects.filter(notification_type=NotificationType.REFUND_UNMATCHED).count()


@pytest.fixture
def removed_refund(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> dict[str, t.Any]:
    """An open refund of a cancelled ticket whose buyer then deleted the account."""
    ticket = make_ticket(holder, ended_event_factory(-timedelta(days=5)), status=Ticket.TicketStatus.CANCELLED)
    refund = _issue_refund(make_payment(ticket))
    _delete_account(holder)
    assert not Ticket.objects.filter(pk=ticket.pk).exists()
    assert not Refund.objects.exists()
    return refund


def test_a_failed_refund_of_a_removed_ticket_tells_the_owner_once(
    removed_refund: dict[str, t.Any], connected_organization: Organization
) -> None:
    failed = _settled(removed_refund, "failed")

    with capture_logs() as logs:
        _post_webhook("refund.failed", failed, "evt_failed")

    (notification,) = _failures()
    assert notification.user_id == connected_organization.owner_id
    assert notification.context["kind"] == "ticket"
    assert notification.context["refund_amount"] == "10.00"
    assert notification.context["currency"] == "EUR"
    assert notification.context["failure_reason"] == _REASON
    assert notification.context["refund_id"] == "re_removed"
    assert notification.context["holder_name"] == ""
    assert notification.context["holder_email"] == ""
    assert "event_id" not in notification.context
    assert "resolve_url" not in notification.context
    (line,) = [line for line in logs if line["event"] == "removed_ticket_refund_failed"]
    assert line["log_level"] == "error"
    assert line["organization_id"] == str(connected_organization.pk)
    assert line["refund_id"] == "re_removed"

    _post_webhook("refund.failed", failed, "evt_failed")
    _post_webhook("refund.updated", failed, "evt_updated")

    assert len(_failures()) == 1


def test_a_failure_that_was_reported_before_the_deletion_is_not_reported_again(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    ticket = make_ticket(holder, ended_event_factory(-timedelta(days=5)), status=Ticket.TicketStatus.CANCELLED)
    failed = _settled(_issue_refund(make_payment(ticket)), "failed")
    _post_webhook("refund.updated", failed, "evt_updated")
    assert len(_failures()) == 1
    _delete_account(holder)
    assert not Ticket.objects.filter(pk=ticket.pk).exists()

    _post_webhook("refund.failed", failed, "evt_failed")

    assert len(_failures()) == 1


def test_a_canceled_refund_of_a_removed_ticket_tells_the_owner(removed_refund: dict[str, t.Any]) -> None:
    _post_webhook("refund.updated", _settled(removed_refund, "canceled"), "evt_canceled")

    assert len(_failures()) == 1


def test_only_staff_with_org_wide_manage_tickets_are_told(
    removed_refund: dict[str, t.Any],
    connected_organization: Organization,
    django_user_model: t.Type[RevelUser],
) -> None:
    allowed = django_user_model.objects.create_user(username="allowed", email="allowed@example.com", password="pw")
    denied = django_user_model.objects.create_user(username="denied", email="denied@example.com", password="pw")
    OrganizationStaff.objects.create(organization=connected_organization, user=allowed)
    OrganizationStaff.objects.create(
        organization=connected_organization,
        user=denied,
        permissions=PermissionsSchema(default=PermissionMap(manage_tickets=False)).model_dump(mode="json"),
    )

    _post_webhook("refund.failed", _settled(removed_refund, "failed"), "evt_failed")

    assert {n.user_id for n in _failures()} == {connected_organization.owner_id, allowed.pk}


def _record_state(record: PlatformFeeRecord) -> tuple[t.Any, ...]:
    """The status, the refunded amount, whether there is a refund date, and the statuses of the refund rows."""
    record.refresh_from_db()
    return (
        record.status,
        record.refund_amount,
        record.refunded_at is not None,
        [row.status for row in record.refunds.all()],
    )


_REFUNDED = (PlatformFeeRecord.Status.REFUNDED, Decimal("10.00"), True, [Refund.RefundStatus.SUCCEEDED])


@pytest.mark.parametrize("event_type", ["refund.updated", "charge.refunded"])
def test_a_succeeded_refund_of_a_removed_ticket_updates_only_its_record(
    removed_refund: dict[str, t.Any], event_type: str
) -> None:
    succeeded = _settled(removed_refund, "succeeded")
    notifications = Notification.objects.count()
    mail.outbox.clear()

    _post_webhook(event_type, _charge(succeeded) if event_type == "charge.refunded" else succeeded, "evt_ok")

    assert _record_state(PlatformFeeRecord.objects.get()) == _REFUNDED
    assert SaleRecordRefund.objects.get().stripe_refund_id == "re_removed"
    assert not _failures()
    assert _unmatched() == 0
    assert Notification.objects.count() == notifications
    assert mail.outbox == []
    assert not Refund.objects.exists()
    assert not Payment.objects.exists()


def test_a_failed_refund_without_revel_metadata_is_known_by_its_stripe_id(
    removed_refund: dict[str, t.Any], connected_organization: Organization
) -> None:
    _post_webhook("refund.failed", {**_settled(removed_refund, "failed"), "metadata": {}}, "evt_failed")

    (notification,) = _failures()
    assert notification.user_id == connected_organization.owner_id
    assert notification.context["refund_id"] == "re_removed"


def test_an_unknown_failed_refund_without_revel_metadata_tells_nobody(removed_refund: dict[str, t.Any]) -> None:
    unknown = {**_settled(removed_refund, "failed"), "id": "re_unknown", "metadata": {}}

    _post_webhook("refund.failed", unknown, "evt_failed")

    assert not _failures()
    assert SaleRecordRefund.objects.get().status == Refund.RefundStatus.PENDING


def test_a_failed_refund_of_an_account_of_no_organization_is_only_logged(
    removed_refund: dict[str, t.Any],
) -> None:
    with capture_logs() as logs:
        _post_webhook("refund.failed", _settled(removed_refund, "failed"), "evt_failed", account="acct_unknown")

    assert not _failures()
    (line,) = [line for line in logs if line["event"] == "removed_ticket_refund_failed"]
    assert line["organization_id"] is None


def test_the_notice_of_a_removed_ticket_reads_correctly_in_every_channel(
    removed_refund: dict[str, t.Any],
) -> None:
    _post_webhook("refund.failed", _settled(removed_refund, "failed"), "evt_failed")

    (notification,) = _failures()
    template = get_template(NotificationType.REFUND_FAILED)
    html = template.get_email_html_body(notification)
    assert html
    bodies = [
        template.get_in_app_body(notification),
        template.get_telegram_body(notification),
        template.get_email_text_body(notification),
        html,
    ]
    for body in bodies:
        assert _SENTENCE in body
        assert _REASON in body
        assert "re_removed" in body
        assert "The buyer did not get this refund." in body
        assert "Buyer:" not in body
        assert "Review the ticket in Revel" not in body
        assert "()" not in body
        assert "None" not in body


@pytest.fixture
def mixed_purchase(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> t.Callable[..., tuple[list[Payment], dict[str, t.Any]]]:
    """Tickets of one payment intent: some kept, one cancelled with an open refund; then the account is deleted."""

    def _make(kept: int = 1) -> tuple[list[Payment], dict[str, t.Any]]:
        event = ended_event_factory(-timedelta(days=5))
        intent = f"pi_{uuid.uuid4().hex}"
        payments = [make_payment(make_ticket(holder, event)) for _ in range(kept)]
        cancelled = make_payment(make_ticket(holder, event, status=Ticket.TicketStatus.CANCELLED))
        Payment.objects.filter(user=holder).update(stripe_payment_intent_id=intent)
        cancelled.refresh_from_db()
        refund = _issue_refund(cancelled)
        _delete_account(holder)
        assert not Payment.objects.filter(pk=cancelled.pk).exists()
        assert Payment.objects.filter(stripe_payment_intent_id=intent).count() == kept
        for payment in payments:
            state = _refund_state(payment)
            assert state[:3] == (Payment.PaymentStatus.SUCCEEDED, None, None) and state[4] == 0
        return payments, refund

    return _make


MixedPurchase = t.Callable[..., tuple[list[Payment], dict[str, t.Any]]]


def _refund_state(payment: Payment) -> tuple[t.Any, ...]:
    payment.refresh_from_db()
    return (
        payment.status,
        payment.refund_amount,
        payment.refund_status,
        payment.stripe_refund_id,
        payment.refunds.count(),
    )


@pytest.mark.parametrize("status", ["succeeded", "pending"])
@pytest.mark.parametrize("event_type", ["refund.updated", "charge.refunded"])
def test_a_refund_of_a_removed_ticket_leaves_the_kept_payment_alone(
    mixed_purchase: MixedPurchase, event_type: str, status: str
) -> None:
    (kept,), refund = mixed_purchase()
    settled = _settled(refund, status)
    before = _refund_state(kept)

    _post_webhook(event_type, _charge(settled) if event_type == "charge.refunded" else settled, "evt_ok")

    pending = (PlatformFeeRecord.Status.SUCCEEDED, None, False, [Refund.RefundStatus.PENDING])
    assert _record_state(PlatformFeeRecord.objects.get()) == (_REFUNDED if status == "succeeded" else pending)
    assert _refund_state(kept) == before
    assert not _failures()
    assert _unmatched() == 0


@pytest.mark.parametrize("status", ["succeeded", "pending"])
@pytest.mark.parametrize("event_type", ["refund.updated", "charge.refunded"])
def test_a_refund_of_a_removed_ticket_without_a_record_is_skipped(
    mixed_purchase: MixedPurchase, event_type: str, status: str
) -> None:
    (kept,), refund = mixed_purchase()
    PlatformFeeRecord.objects.all().delete()
    settled = _settled(refund, status)
    before = _refund_state(kept)

    with patch("events.service.stripe_webhook_refunds.logger") as log:
        _post_webhook(event_type, _charge(settled) if event_type == "charge.refunded" else settled, "evt_ok")

    log.info.assert_any_call(
        "stripe_refund_removed_ticket_skipped",
        payment_intent_id=settled["payment_intent"],
        refund_id=settled["id"],
        ticket_id=settled["metadata"]["ticket_id"],
        status=status,
    )
    assert _refund_state(kept) == before
    assert not _failures()
    assert _unmatched() == 0


@pytest.mark.parametrize(("event_type", "status"), [("refund.failed", "failed"), ("refund.updated", "canceled")])
def test_a_failed_refund_of_a_removed_ticket_next_to_a_kept_one_tells_the_owner(
    mixed_purchase: MixedPurchase, event_type: str, status: str
) -> None:
    (kept,), refund = mixed_purchase()
    before = _refund_state(kept)

    _post_webhook(event_type, _settled(refund, status), "evt_failed")

    (notification,) = _failures()
    assert notification.context["refund_amount"] == "10.00"
    assert "event_id" not in notification.context
    assert _refund_state(kept) == before


def test_charge_refunded_with_a_failed_refund_of_a_removed_ticket_stays_silent(
    mixed_purchase: MixedPurchase,
) -> None:
    (kept,), refund = mixed_purchase()
    before = _refund_state(kept)

    _post_webhook("charge.refunded", _charge(_settled(refund, "failed")), "evt_charge")

    assert not _failures()
    assert _unmatched() == 0
    assert _refund_state(kept) == before


def test_a_refund_of_a_removed_ticket_raises_no_unmatched_notice(mixed_purchase: MixedPurchase) -> None:
    payments, refund = mixed_purchase(kept=2)
    before = [_refund_state(payment) for payment in payments]

    _post_webhook("charge.refunded", _charge(_settled(refund, "succeeded")), "evt_charge")

    assert _unmatched() == 0
    assert [_refund_state(payment) for payment in payments] == before


_FOREIGN_METADATA: list[dict[str, str]] = [
    {},
    {"ticket_id": str(uuid.uuid4()), "refund_id": str(uuid.uuid4()), "source": "another_system"},
    {"ticket_id": "42", "refund_id": "43", "source": "user_cancellation"},
]


@pytest.mark.parametrize("metadata", _FOREIGN_METADATA)
def test_a_known_refund_without_revel_metadata_goes_to_the_record(
    mixed_purchase: MixedPurchase, metadata: dict[str, str]
) -> None:
    (kept,), refund = mixed_purchase()
    before = _refund_state(kept)

    _post_webhook("refund.updated", {**_settled(refund, "succeeded"), "metadata": metadata}, "evt_ok")

    assert _record_state(PlatformFeeRecord.objects.get()) == _REFUNDED
    assert _refund_state(kept) == before


@pytest.mark.parametrize("metadata", _FOREIGN_METADATA)
def test_an_unknown_refund_of_all_that_remains_is_matched_to_the_kept_payment(
    mixed_purchase: MixedPurchase, metadata: dict[str, str]
) -> None:
    (kept,), refund = mixed_purchase()
    unknown = {**_settled(refund, "succeeded"), "id": "re_dashboard", "metadata": metadata}

    _post_webhook("refund.updated", unknown, "evt_ok")

    kept.refresh_from_db()
    assert kept.status == Payment.PaymentStatus.REFUNDED
    assert kept.refund_amount == Decimal("10.00")
    record = PlatformFeeRecord.objects.get()
    assert _record_state(record) == (PlatformFeeRecord.Status.SUCCEEDED, None, False, [Refund.RefundStatus.PENDING])
