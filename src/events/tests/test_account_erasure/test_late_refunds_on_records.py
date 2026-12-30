"""Refunds that Stripe reports after the account deletion, and what they change on the sale records (#2099)."""

import threading
import typing as t
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import transaction
from django.utils import timezone

from accounts.models import RevelUser
from accounts.tasks.gdpr import delete_user_account
from common.models import SiteSettings
from conftest import RevelUserFactory
from events.models import (
    Event,
    EventSeries,
    MembershipPayment,
    Organization,
    OrganizationStaff,
    Payment,
    PermissionMap,
    PermissionsSchema,
    PlatformFeeRecord,
    Refund,
    SaleRecordRefund,
    Ticket,
    TicketTier,
)
from events.service.event_series_service import delete_event_series
from events.service.organization_service.lifecycle import delete_organization
from events.service.pending_checkout import lock_for_bulk_delete
from events.service.revenue_aggregation import CurrencySection, ReportScope, build_revenue_report_data
from events.service.sale_record_refunds import RemovedSales
from events.service.ticket_tier_deletion_service import delete_ticket_tier
from events.tests.test_account_erasure.conftest import make_payment, make_ticket
from events.tests.test_account_erasure.test_platform_fee_records import _membership_payment, _subscription
from events.tests.test_account_erasure.test_refund_after_deletion import (
    Factory,
    MixedPurchase,
    _charge,
    _delete_account,
    _failures,
    _issue_refund,
    _post_webhook,
    _record_state,
    _refund_state,
    _settled,
    _unmatched,
    connected_organization,
    mixed_purchase,
    outside_services,
)
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner
from notifications.enums import NotificationType
from notifications.models import Notification, NotificationPreference
from notifications.service.templates.registry import get_template

__all__ = ["connected_organization", "mixed_purchase", "outside_services"]  # fixtures of the sibling module

pytestmark = pytest.mark.django_db

_SOLD_AT = timezone.make_aware(datetime(2026, 5, 14, 12, 0))
_UPCOMING = -timedelta(days=5)
_OPEN = (PlatformFeeRecord.Status.SUCCEEDED, None, False)


def _dashboard_refund(
    intent: str, amount: int, refund_id: str = "re_dash", status: str = "succeeded", **extra: t.Any
) -> dict[str, t.Any]:
    """A refund that somebody made in the Stripe dashboard: no Revel metadata."""
    return {
        "object": "refund",
        "id": refund_id,
        "amount": amount,
        "currency": "eur",
        "payment_intent": intent,
        "charge": "ch_after_deletion",
        "metadata": {},
        "failure_reason": None,
        "status": status,
        **extra,
    }


def _removed_sales(
    holder: RevelUser, ended_event_factory: Factory, count: int = 1
) -> tuple[str, list[Ticket], list[PlatformFeeRecord]]:
    """Paid and cancelled tickets of one payment intent, without a refund; then the account is deleted."""
    event = ended_event_factory(_UPCOMING)
    tickets = [make_ticket(holder, event, status=Ticket.TicketStatus.CANCELLED) for _ in range(count)]
    for ticket in tickets:
        make_payment(ticket)
    intent = f"pi_{uuid.uuid4().hex}"
    Payment.objects.filter(user=holder).update(stripe_payment_intent_id=intent, created_at=_SOLD_AT)
    _delete_account(holder)
    assert not Payment.objects.exists()
    records = list(PlatformFeeRecord.objects.order_by("pk"))
    assert len(records) == count
    return intent, tickets, records


def _section(organization: Organization, date_from: t.Any, date_to: t.Any) -> list[CurrencySection]:
    scope = ReportScope(org=organization, event_id=None, date_from=date_from, date_to=date_to)
    return build_revenue_report_data(scope).sections


def test_a_pending_refund_that_succeeds_after_the_deletion_is_in_the_report_of_its_month(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    ticket = make_ticket(holder, ended_event_factory(_UPCOMING), status=Ticket.TicketStatus.CANCELLED)
    payment = make_payment(ticket)
    Payment.objects.filter(pk=payment.pk).update(created_at=_SOLD_AT)
    payment.refresh_from_db()
    refund = _issue_refund(payment)
    _delete_account(holder)
    record = PlatformFeeRecord.objects.get()
    assert _record_state(record) == (*_OPEN, [Refund.RefundStatus.PENDING])
    today = timezone.localdate()
    this_month = (today.replace(day=1), today + timedelta(days=1))
    assert not _section(connected_organization, *this_month)
    before = timezone.now()

    _post_webhook("refund.updated", _settled(refund, "succeeded"), "evt_ok")

    record.refresh_from_db()
    assert record.status == PlatformFeeRecord.Status.REFUNDED
    assert record.refund_amount == Decimal("10.00")
    assert record.refunded_at is not None and before <= record.refunded_at <= timezone.now()
    row = record.refunds.get()
    assert (row.status, row.succeeded_at) == (Refund.RefundStatus.SUCCEEDED, record.refunded_at)
    (section,) = _section(connected_organization, *this_month)
    assert section.refunds_total == Decimal("10.00")
    (may,) = _section(connected_organization, _SOLD_AT.date().replace(day=1), _SOLD_AT.date().replace(day=31))
    assert may.refunds_total == Decimal("0")


def test_a_refund_that_fails_after_the_deletion_reopens_the_record(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    ticket = make_ticket(holder, ended_event_factory(_UPCOMING), status=Ticket.TicketStatus.CANCELLED)
    refund = _issue_refund(make_payment(ticket))
    _post_webhook("refund.updated", _settled(refund, "succeeded"), "evt_ok")
    _delete_account(holder)
    record = PlatformFeeRecord.objects.get()
    assert _record_state(record) == (
        PlatformFeeRecord.Status.REFUNDED,
        Decimal("10.00"),
        True,
        [Refund.RefundStatus.SUCCEEDED],
    )
    failed = _settled(refund, "failed")

    _post_webhook("refund.failed", failed, "evt_failed")
    _post_webhook("refund.updated", failed, "evt_updated")

    assert _record_state(record) == (*_OPEN, [Refund.RefundStatus.FAILED])
    assert record.refunds.get().succeeded_at is None
    (notification,) = _failures()
    assert notification.user_id == connected_organization.owner_id


@pytest.mark.parametrize("event_type", ["refund.updated", "charge.refunded"])
def test_dashboard_refunds_of_a_single_removed_sale_add_up(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization, event_type: str
) -> None:
    intent, _, (record,) = _removed_sales(holder, ended_event_factory)
    first = _dashboard_refund(intent, 400, "re_1")
    second = _dashboard_refund(intent, 600, "re_2")

    def _deliver(refunds: list[dict[str, t.Any]], event_id: str) -> None:
        if event_type == "refund.updated":
            _post_webhook(event_type, refunds[0], event_id)
        else:
            _post_webhook(event_type, {**_charge(refunds[0]), "refunds": {"data": refunds}}, event_id)

    _deliver([first], "evt_1")
    assert _record_state(record) == (
        PlatformFeeRecord.Status.SUCCEEDED,
        Decimal("4.00"),
        True,
        [Refund.RefundStatus.SUCCEEDED],
    )

    _deliver([second, first], "evt_2")

    assert _record_state(record)[:3] == (PlatformFeeRecord.Status.REFUNDED, Decimal("10.00"), True)
    assert sorted(record.refunds.values_list("amount", flat=True)) == [Decimal("4.00"), Decimal("6.00")]
    assert _unmatched() == 0


def test_a_repeated_delivery_adds_nothing_and_keeps_the_refund_date(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    intent, _, (record,) = _removed_sales(holder, ended_event_factory)
    refund = _dashboard_refund(intent, 400)
    _post_webhook("refund.updated", refund, "evt_1")
    record.refresh_from_db()
    refunded_at, updated_at = record.refunded_at, record.updated_at
    assert refunded_at is not None

    _post_webhook("refund.updated", refund, "evt_1")
    _post_webhook("refund.updated", refund, "evt_2")
    _post_webhook("charge.refunded", _charge(refund), "evt_3")

    record.refresh_from_db()
    assert SaleRecordRefund.objects.count() == 1
    assert (record.refund_amount, record.refunded_at, record.updated_at) == (Decimal("4.00"), refunded_at, updated_at)


def test_a_late_success_of_a_failed_refund_changes_nothing(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    ticket = make_ticket(holder, ended_event_factory(_UPCOMING), status=Ticket.TicketStatus.CANCELLED)
    refund = _issue_refund(make_payment(ticket))
    _delete_account(holder)
    _post_webhook("refund.failed", _settled(refund, "failed"), "evt_failed")
    record = PlatformFeeRecord.objects.get()

    _post_webhook("refund.updated", _settled(refund, "succeeded"), "evt_late")
    _post_webhook("charge.refunded", _charge(_settled(refund, "succeeded")), "evt_late_charge")

    assert _record_state(record) == (*_OPEN, [Refund.RefundStatus.FAILED])
    assert _unmatched() == 0


def _mixed_amounts(mixed_purchase: MixedPurchase) -> tuple[Payment, PlatformFeeRecord, str]:
    """A kept payment of 10.00 and a removed sale of 7.00 with nothing refunded yet, on one intent."""
    (kept,), refund = mixed_purchase()
    record = PlatformFeeRecord.objects.get()
    SaleRecordRefund.objects.all().delete()  # the open refund of the fixture is not part of these cases
    PlatformFeeRecord.objects.filter(pk=record.pk).update(amount=Decimal("7.00"))
    record.refresh_from_db()
    return kept, record, refund["payment_intent"]


def _kept_rows(payment: Payment) -> list[tuple[Decimal, str]]:
    return [(row.amount, row.status) for row in Refund.objects.filter(payment=payment)]


def _record_rows(record: PlatformFeeRecord) -> list[tuple[Decimal, str]]:
    return [(row.amount, row.status) for row in record.refunds.all()]


@pytest.mark.parametrize("event_type", ["refund.updated", "charge.refunded"])
def test_a_refund_of_all_that_remains_is_shared_by_the_kept_and_the_removed_sale(
    mixed_purchase: MixedPurchase, event_type: str
) -> None:
    kept, record, intent = _mixed_amounts(mixed_purchase)
    refund = _dashboard_refund(intent, 1700)

    _post_webhook(event_type, _charge(refund) if event_type == "charge.refunded" else refund, "evt_all")

    assert _kept_rows(kept) == [(Decimal("10.00"), Refund.RefundStatus.SUCCEEDED)]
    assert _record_rows(record) == [(Decimal("7.00"), Refund.RefundStatus.SUCCEEDED)]
    assert _refund_state(kept)[:2] == (Payment.PaymentStatus.REFUNDED, Decimal("10.00"))
    assert _record_state(record)[:3] == (PlatformFeeRecord.Status.REFUNDED, Decimal("7.00"), True)
    assert _unmatched() == 0


def test_a_pending_shared_refund_settles_on_both_sales(mixed_purchase: MixedPurchase) -> None:
    kept, record, intent = _mixed_amounts(mixed_purchase)

    _post_webhook("charge.refunded", _charge(_dashboard_refund(intent, 1700, status="pending")), "evt_pending")

    assert _kept_rows(kept) == [(Decimal("10.00"), Refund.RefundStatus.PENDING)]
    assert _record_state(record) == (*_OPEN, [Refund.RefundStatus.PENDING])

    _post_webhook("refund.updated", _dashboard_refund(intent, 1700), "evt_ok")

    assert _kept_rows(kept) == [(Decimal("10.00"), Refund.RefundStatus.SUCCEEDED)]
    assert _record_rows(record) == [(Decimal("7.00"), Refund.RefundStatus.SUCCEEDED)]
    assert _record_state(record)[:3] == (PlatformFeeRecord.Status.REFUNDED, Decimal("7.00"), True)


def test_a_part_refund_of_a_mixed_intent_goes_to_nobody(mixed_purchase: MixedPurchase) -> None:
    kept, record, intent = _mixed_amounts(mixed_purchase)

    _post_webhook("charge.refunded", _charge(_dashboard_refund(intent, 500)), "evt_part")

    assert _kept_rows(kept) == []
    assert _record_state(record) == (*_OPEN, [])
    (notification,) = Notification.objects.filter(notification_type=NotificationType.REFUND_UNMATCHED)
    candidates = {c["ticket_id"]: c for c in notification.context["candidates"]}
    assert set(candidates) == {str(kept.ticket_id), str(record.ticket_id)}
    assert candidates[str(record.ticket_id)]["holder_email"] == ""
    assert candidates[str(record.ticket_id)]["amount"] == "7.00"


@pytest.mark.parametrize("named_first", [False, True])
@pytest.mark.parametrize("names_the_kept_ticket", [False, True])
def test_the_order_of_the_refunds_in_one_delivery_does_not_matter(
    mixed_purchase: MixedPurchase, names_the_kept_ticket: bool, named_first: bool
) -> None:
    """A part refund that names its ticket has no row here. A second refund covers all that then remains."""
    kept, record, intent = _mixed_amounts(mixed_purchase)
    ticket_id = kept.ticket_id if names_the_kept_ticket else record.ticket_id
    metadata = {"ticket_id": str(ticket_id), "refund_id": str(uuid.uuid4()), "source": Refund.Source.ORGANIZER_API}
    named = _dashboard_refund(intent, 300, "re_named", metadata=metadata)
    rest = _dashboard_refund(intent, 1400, "re_rest")
    charge = _charge(named)
    charge["refunds"]["data"] = [named, rest] if named_first else [rest, named]

    _post_webhook("charge.refunded", charge, "evt_both")

    assert sum(amount for amount, _status in _kept_rows(kept)) == Decimal("10.00")
    assert sum(amount for amount, _status in _record_rows(record)) == Decimal("7.00")
    assert _unmatched() == 0


def test_the_notice_of_a_failed_shared_refund_names_the_whole_amount(mixed_purchase: MixedPurchase) -> None:
    kept, record, intent = _mixed_amounts(mixed_purchase)
    _post_webhook("charge.refunded", _charge(_dashboard_refund(intent, 1700)), "evt_all")

    _post_webhook("refund.failed", _dashboard_refund(intent, 1700, status="failed"), "evt_failed")

    assert _kept_rows(kept) == [(Decimal("10.00"), Refund.RefundStatus.FAILED)]
    assert _record_rows(record) == [(Decimal("7.00"), Refund.RefundStatus.FAILED)]
    (notification,) = _failures()
    assert notification.context["refund_amount"] == "17.00"


@pytest.mark.parametrize("muted", [False, True])
def test_the_notice_of_a_failed_shared_refund_needs_the_permission_on_every_event(
    mixed_purchase: MixedPurchase,
    ended_event_factory: Factory,
    connected_organization: Organization,
    django_user_model: type[RevelUser],
    muted: bool,
) -> None:
    """The permission rule for a notice about several events (#1913) also counts the event of a removed ticket."""
    kept, record, intent = _mixed_amounts(mixed_purchase)
    other_event = ended_event_factory(-timedelta(days=9))
    PlatformFeeRecord.objects.filter(pk=record.pk).update(event=other_event)
    allowed = django_user_model.objects.create_user(username="allowed@example.com", email="allowed@example.com")
    denied = django_user_model.objects.create_user(username="denied@example.com", email="denied@example.com")
    OrganizationStaff.objects.create(organization=connected_organization, user=allowed)
    OrganizationStaff.objects.create(
        organization=connected_organization,
        user=denied,
        permissions=PermissionsSchema(
            default=PermissionMap(manage_tickets=True),
            event_overrides={other_event.pk: PermissionMap(manage_tickets=False)},
        ).model_dump(mode="json"),
    )
    denied_on_kept = django_user_model.objects.create_user(username="kept@example.com", email="kept@example.com")
    OrganizationStaff.objects.create(
        organization=connected_organization,
        user=denied_on_kept,
        permissions=PermissionsSchema(
            default=PermissionMap(manage_tickets=True),
            event_overrides={kept.ticket.event_id: PermissionMap(manage_tickets=False)},
        ).model_dump(mode="json"),
    )
    # The owner and the allowed person muted this notice, so nobody gets the shared one.
    for user in (connected_organization.owner, allowed) if muted else ():
        preference, _ = NotificationPreference.objects.get_or_create(user=user)
        preference.notification_type_settings = {NotificationType.REFUND_FAILED: {"enabled": False}}
        preference.save()
    _post_webhook("charge.refunded", _charge(_dashboard_refund(intent, 1700)), "evt_all")

    _post_webhook("refund.failed", _dashboard_refund(intent, 1700, status="failed"), "evt_failed")

    assert {n.user_id for n in _failures()} == (set() if muted else {connected_organization.owner_id, allowed.pk})


@pytest.mark.parametrize("has_row", [True, False])
def test_the_notice_of_a_removed_ticket_follows_the_permission_on_its_event(
    holder: RevelUser,
    ended_event_factory: Factory,
    connected_organization: Organization,
    django_user_model: type[RevelUser],
    has_row: bool,
) -> None:
    """Without a row (Stripe has the refund, but Revel rolled back), the ticket id in the metadata finds the record."""
    intent, (ticket,), (record,) = _removed_sales(holder, ended_event_factory)
    assert record.event_id is not None
    allowed = django_user_model.objects.create_user(username="allowed@example.com", email="allowed@example.com")
    denied = django_user_model.objects.create_user(username="denied@example.com", email="denied@example.com")
    for user, on_event in ((allowed, True), (denied, False)):
        OrganizationStaff.objects.create(
            organization=connected_organization,
            user=user,
            permissions=PermissionsSchema(
                default=PermissionMap(manage_tickets=not on_event),
                event_overrides={record.event_id: PermissionMap(manage_tickets=on_event)},
            ).model_dump(mode="json"),
        )
    metadata = {
        "ticket_id": str(ticket.pk),
        "refund_id": str(uuid.uuid4()),
        "source": Refund.Source.ORGANIZER_API.value,
    }
    refund = _dashboard_refund(intent, 1000, metadata={} if has_row else metadata)
    if has_row:
        _post_webhook("charge.refunded", _charge(refund), "evt_all")

    _post_webhook("refund.failed", {**refund, "status": "failed"}, "evt_failed")

    assert {n.user_id for n in _failures()} == {connected_organization.owner_id, allowed.pk}


def test_a_new_refund_after_a_failed_one_reaches_the_record(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    intent, _tickets, (first, second) = _removed_sales(holder, ended_event_factory, count=2)
    _post_webhook("charge.refunded", _charge(_dashboard_refund(intent, 2000)), "evt_all")
    _post_webhook("refund.failed", _dashboard_refund(intent, 2000, status="failed"), "evt_failed")

    _post_webhook("charge.refunded", _charge(_dashboard_refund(intent, 2000, "re_again")), "evt_again")

    for record in (first, second):
        assert _record_state(record)[:3] == (PlatformFeeRecord.Status.REFUNDED, Decimal("10.00"), True)
    assert _unmatched() == 0


def test_a_part_refund_goes_to_the_only_sale_with_a_price(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    """A group (#1770) has one priced payment and 0.00 payments for the companions."""
    intent, _tickets, (lead, companion) = _removed_sales(holder, ended_event_factory, count=2)
    PlatformFeeRecord.objects.filter(pk=companion.pk).update(amount=Decimal("0.00"))

    _post_webhook("charge.refunded", _charge(_dashboard_refund(intent, 300)), "evt_part")

    assert _record_rows(lead) == [(Decimal("3.00"), Refund.RefundStatus.SUCCEEDED)]
    assert _record_rows(companion) == []
    assert _unmatched() == 0


def test_a_part_refund_of_two_removed_tickets_raises_a_readable_notice(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    intent, tickets, records = _removed_sales(holder, ended_event_factory, count=2)

    _post_webhook("charge.refunded", _charge(_dashboard_refund(intent, 500)), "evt_part")

    assert not SaleRecordRefund.objects.exists()
    (notification,) = Notification.objects.filter(notification_type=NotificationType.REFUND_UNMATCHED)
    context = notification.context
    assert notification.user_id == connected_organization.owner_id
    assert {c["ticket_id"] for c in context["candidates"]} == {str(ticket.pk) for ticket in tickets}
    assert [c["holder_email"] for c in context["candidates"]] == ["", ""]
    assert context["refund_amount"] == "5.00"
    base = SiteSettings.get_solo().frontend_base_url
    assert context["resolve_url"] == f"{base}/org/{connected_organization.slug}/admin/events"

    template = get_template(NotificationType.REFUND_UNMATCHED)
    assert template.get_in_app_title(notification)
    assert template.get_email_subject(notification)
    html = template.get_email_html_body(notification)
    assert html is not None
    for body in (
        template.get_in_app_body(notification),
        template.get_telegram_body(notification),
        template.get_email_text_body(notification),
        html,
    ):
        assert "5.00" in body
        assert records[0].item_name in body
        assert "None" not in body


def test_a_refund_of_a_record_sends_no_org_webhook_and_no_credit_note(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization, settings: t.Any
) -> None:
    from events.tasks import generate_attendee_credit_note_task

    intent, _, (record,) = _removed_sales(holder, ended_event_factory)
    settings.WEBHOOKS_ORG_ENABLED = True
    refund = _dashboard_refund(intent, 1000)

    with (
        patch("webhooks.service.org_events.emit_ticket_refunded") as emit,
        patch.object(generate_attendee_credit_note_task, "delay") as credit_note,
    ):
        _post_webhook("charge.refunded", _charge(refund), "evt_charge")
        _post_webhook("refund.updated", refund, "evt_updated")

    assert _record_state(record)[0] == PlatformFeeRecord.Status.REFUNDED
    emit.assert_not_called()
    credit_note.assert_not_called()


def test_a_refund_of_a_ticket_of_another_person_updates_the_record_of_the_deleted_payer(
    holder: RevelUser,
    ended_event_factory: Factory,
    connected_organization: Organization,
    revel_user_factory: RevelUserFactory,
) -> None:
    friend = revel_user_factory.create_user(username="friend@example.com", email="friend@example.com")
    event = ended_event_factory(_UPCOMING)
    own = make_payment(make_ticket(holder, event))  # kept: an upcoming, active ticket
    friend_ticket = make_ticket(friend, event)
    gift = make_payment(friend_ticket)
    intent = f"pi_{uuid.uuid4().hex}"
    Payment.objects.filter(pk__in=[own.pk, gift.pk]).update(user=holder, stripe_payment_intent_id=intent)
    _delete_account(holder)
    assert Ticket.objects.filter(pk=friend_ticket.pk).exists()
    record = PlatformFeeRecord.objects.get(ticket_id=friend_ticket.pk)

    # A part refund: without the ticket in the metadata it would be unclear.
    refund = _dashboard_refund(intent, 400, metadata={"ticket_id": str(friend_ticket.pk)})
    _post_webhook("refund.updated", refund, "evt_ok")

    assert _record_state(record)[:2] == (PlatformFeeRecord.Status.SUCCEEDED, Decimal("4.00"))
    assert _kept_rows(own) == []


def test_an_old_record_without_a_ticket_takes_no_refund(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    payment = make_payment(make_ticket(holder, ended_event_factory(_UPCOMING)))
    old = PlatformFeeRecord.objects.create(
        organization=connected_organization,
        source=PlatformFeeRecord.Source.TICKET,
        status=PlatformFeeRecord.Status.SUCCEEDED,
        paid_at=_SOLD_AT,
        amount=Decimal("10.00"),
        platform_fee=Decimal("0.50"),
        currency="EUR",
        stripe_payment_intent_id=payment.stripe_payment_intent_id or "",
    )

    refund = _dashboard_refund(old.stripe_payment_intent_id, 400)
    _post_webhook("charge.refunded", _charge(refund), "evt_part")

    assert _kept_rows(payment) == [(Decimal("4.00"), Refund.RefundStatus.SUCCEEDED)]
    assert _record_state(old) == (*_OPEN, [])
    assert _unmatched() == 0


# ---- Memberships ----

_MEMBER_INTENT = "pi_removed_member"


@pytest.fixture
def member_record(holder: RevelUser, connected_organization: Organization) -> PlatformFeeRecord:
    """The record of a membership payment of 10.00 whose member deleted the account."""
    fees = {
        "amount": Decimal("10.00"),
        "platform_fee": Decimal("0.50"),
        "stripe_payment_intent_id": _MEMBER_INTENT,
    }
    _membership_payment(_subscription(holder, connected_organization), fees)
    with patch("stripe.Subscription.cancel"):
        _delete_account(holder)
    assert not MembershipPayment.objects.exists()
    return PlatformFeeRecord.objects.get(source=PlatformFeeRecord.Source.MEMBERSHIP)


def _member_refund(refund_id: str, amount: int, status: str = "succeeded") -> dict[str, t.Any]:
    return _dashboard_refund(_MEMBER_INTENT, amount, refund_id, status)


def _post_member(event_type: str, obj: dict[str, t.Any], event_id: str, listed: list[dict[str, t.Any]]) -> None:
    """Post the event; ``listed`` is what ``stripe.Refund.list`` returns for the charge."""
    with patch("stripe.Refund.list") as refund_list:
        refund_list.return_value.auto_paging_iter.return_value = listed
        _post_webhook(event_type, obj, event_id)


def _member_charge(amount_refunded: int) -> dict[str, t.Any]:
    """A charge as the pinned API version sends it: without the list of refunds."""
    return {
        "object": "charge",
        "id": "ch_after_deletion",
        "payment_intent": _MEMBER_INTENT,
        "amount": 1000,
        "amount_refunded": amount_refunded,
    }


def _member_state(record: PlatformFeeRecord) -> tuple[t.Any, ...]:
    record.refresh_from_db()
    return record.status, record.refund_amount, record.refunded_at is not None


def test_charge_refunded_updates_a_membership_record(member_record: PlatformFeeRecord) -> None:
    first = _member_refund("re_m1", 400)
    second = _member_refund("re_m2", 600)

    _post_member("charge.refunded", _member_charge(400), "evt_part", [first])
    assert _member_state(member_record) == (PlatformFeeRecord.Status.SUCCEEDED, Decimal("4.00"), True)

    _post_member("charge.refunded", _member_charge(1000), "evt_full", [second, first])
    assert _member_state(member_record) == (PlatformFeeRecord.Status.REFUNDED, Decimal("10.00"), True)


def test_a_charge_without_a_refund_list_uses_its_total(member_record: PlatformFeeRecord) -> None:
    _post_member("charge.refunded", _member_charge(400), "evt_total", [])

    assert _member_state(member_record) == (PlatformFeeRecord.Status.SUCCEEDED, Decimal("4.00"), True)


@pytest.mark.parametrize("listed_is_empty", [False, True])
def test_an_older_smaller_amount_does_not_lower_a_membership_record(
    member_record: PlatformFeeRecord, listed_is_empty: bool
) -> None:
    first = _member_refund("re_m1", 400)
    second = _member_refund("re_m2", 600)
    _post_member("charge.refunded", _member_charge(1000), "evt_full", [second, first])
    member_record.refresh_from_db()
    refunded_at = member_record.refunded_at

    _post_member("charge.refunded", _member_charge(400), "evt_old", [] if listed_is_empty else [first])

    member_record.refresh_from_db()
    assert member_record.refund_amount == Decimal("10.00")
    assert member_record.status == PlatformFeeRecord.Status.REFUNDED
    assert member_record.refunded_at == refunded_at


def test_refund_updated_succeeded_updates_a_membership_record_once(member_record: PlatformFeeRecord) -> None:
    refund = _member_refund("re_m1", 1000)

    _post_member("refund.updated", refund, "evt_1", [refund])
    assert _member_state(member_record) == (PlatformFeeRecord.Status.REFUNDED, Decimal("10.00"), True)
    refunded_at, updated_at = member_record.refunded_at, member_record.updated_at

    _post_member("refund.updated", refund, "evt_1", [refund])
    _post_member("refund.updated", refund, "evt_2", [refund])
    _post_member("charge.refunded", _member_charge(1000), "evt_3", [refund])

    member_record.refresh_from_db()
    assert (member_record.refunded_at, member_record.updated_at) == (refunded_at, updated_at)


def test_a_failure_after_a_success_reopens_a_membership_record(
    member_record: PlatformFeeRecord, connected_organization: Organization
) -> None:
    succeeded = _member_refund("re_m1", 1000)
    _post_member("refund.updated", succeeded, "evt_ok", [succeeded])
    failed = _settled(succeeded, "failed")

    _post_member("refund.failed", failed, "evt_failed", [failed])
    _post_member("refund.updated", failed, "evt_updated", [failed])

    assert _member_state(member_record) == (*_OPEN,)
    (notification,) = _failures()
    assert notification.user_id == connected_organization.owner_id
    assert notification.context["kind"] == "membership"
    assert notification.context["plan_name"] == "Monthly"
    assert notification.context["refund_amount"] == "10.00"
    assert notification.context["holder_name"] == ""
    assert notification.context["holder_email"] == ""


def test_an_old_charge_with_its_own_refund_list_does_not_bring_back_a_failed_refund(
    member_record: PlatformFeeRecord,
) -> None:
    """An endpoint without a pinned API version sends the refunds in the charge, as they were at that time."""
    succeeded = _member_refund("re_m1", 1000)
    failed = _settled(succeeded, "failed")
    _post_member("refund.updated", succeeded, "evt_ok", [succeeded])
    _post_member("refund.failed", failed, "evt_failed", [failed])
    assert _member_state(member_record) == (*_OPEN,)

    _post_member("charge.refunded", {**_member_charge(1000), "refunds": {"data": [succeeded]}}, "evt_old", [failed])

    assert _member_state(member_record) == (*_OPEN,)


def test_a_failure_of_one_refund_keeps_the_date_of_the_other(member_record: PlatformFeeRecord) -> None:
    first, second = _member_refund("re_m1", 400), _member_refund("re_m2", 600)
    _post_member("charge.refunded", _member_charge(1000), "evt_full", [second, first])
    earlier = timezone.now() - timedelta(days=40)
    PlatformFeeRecord.objects.filter(pk=member_record.pk).update(refunded_at=earlier)
    failed = {**second, "status": "failed"}

    _post_member("refund.failed", failed, "evt_failed", [failed, first])

    member_record.refresh_from_db()
    assert member_record.status == PlatformFeeRecord.Status.SUCCEEDED
    assert (member_record.refund_amount, member_record.refunded_at) == (Decimal("4.00"), earlier)


# ---- A delivery that waits for the deletion ----


@pytest.mark.django_db(transaction=True)
def test_a_refund_that_waits_for_the_deletion_finds_the_record(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    """The deletion has written the record but not committed: the webhook still sees the payment, then waits."""
    ticket = make_ticket(holder, ended_event_factory(_UPCOMING), status=Ticket.TicketStatus.CANCELLED)
    payment = make_payment(ticket)
    refund = _dashboard_refund(payment.stripe_payment_intent_id or "", 1000)
    pause = _Pause(lambda sql: sql.startswith('INSERT INTO "events_platformfeerecord"'))
    runner = _Runner()
    with patch("stripe.Subscription.cancel"), patch("stripe.checkout.Session.expire"):
        runner.start("deletion", lambda: delete_user_account(str(holder.pk)), pause)
        try:
            assert pause.reached.wait(timeout=10), "the deletion never wrote the record"
            delivery: threading.Thread = runner.start(
                "webhook", lambda: _post_webhook("refund.updated", refund, "evt_race")
            )
            _assert_waits_on_lock(delivery)
        finally:
            pause.release.set()
            runner.join()

    assert runner.outcome["deletion"][0] == "ok", runner.outcome["deletion"]
    assert runner.outcome["webhook"][0] == "ok", runner.outcome["webhook"]
    assert not Payment.objects.exists()
    record = PlatformFeeRecord.objects.get()
    assert _record_state(record)[:3] == (PlatformFeeRecord.Status.REFUNDED, Decimal("10.00"), True)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("deleted", ["series", "organization", "organization_after_an_event", "tiers"])
def test_a_delete_of_several_rows_does_not_deadlock_with_a_refund(organization: Organization, deleted: str) -> None:
    """The records of one payment span two events and two tiers. The refund and the delete lock them in pk order.

    Django visits the events of a cascade in pk order. So the first event gets the record with the higher pk. When
    that second event is already gone, its record is linked to the organization only.
    """
    series = EventSeries.objects.create(organization=organization, name="Pass", slug="pass")
    start = timezone.now() - timedelta(days=300)
    event_ids = sorted((uuid.uuid4(), uuid.uuid4()))
    record_ids = sorted((uuid.uuid4(), uuid.uuid4()), reverse=True)
    tiers: list[TicketTier] = []
    for event_id, record_id in zip(event_ids, record_ids, strict=True):
        event = Event.objects.create(
            pk=event_id, organization=organization, event_series=series, name=str(event_id), start=start, end=start
        )
        tiers.append(TicketTier.objects.create(event=event, name="Paid", price=Decimal("10.00")))
        PlatformFeeRecord.objects.create(
            id=record_id,
            organization=organization,
            event=event,
            tier=tiers[-1],
            source=PlatformFeeRecord.Source.TICKET,
            status=PlatformFeeRecord.Status.SUCCEEDED,
            sold_at=start,
            paid_at=start,
            amount=Decimal("10.00"),
            platform_fee=Decimal("0.50"),
            currency="EUR",
            ticket_id=uuid.uuid4(),
            stripe_payment_intent_id="pi_pass",
        )
    pause = _Pause(
        lambda sql: '"events_platformfeerecord"' in sql and ("FOR UPDATE" in sql or sql.startswith("UPDATE"))
    )
    runner = _Runner()

    @transaction.atomic
    def refund() -> int:
        return len(RemovedSales("pi_pass").records)

    @transaction.atomic
    def delete_tiers() -> None:
        """The bulk delete of the admin."""
        rows = TicketTier.objects.filter(pk__in=[tier.pk for tier in tiers])
        lock_for_bulk_delete(Ticket.objects.filter(tier__in=rows), tiers=rows)
        for tier in tiers:
            delete_ticket_tier(tier)

    if deleted == "organization_after_an_event":
        Event.objects.get(pk=event_ids[1]).delete()
    deletes: dict[str, t.Callable[[], None]] = {
        "series": lambda: delete_event_series(series),
        "tiers": delete_tiers,
    }
    runner.start("delete", deletes.get(deleted, lambda: delete_organization(organization)), pause)
    try:
        assert pause.reached.wait(timeout=10), "the delete never locked a record"
        _assert_waits_on_lock(runner.start("refund", refund))
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome == {"delete": ("ok", None), "refund": ("ok", 2)}
    assert PlatformFeeRecord.objects.filter(tier=None).count() == 2
