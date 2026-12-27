"""Account deletion at each stage of an account: what is refused, what goes and what stays."""

import json
import typing as t
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
import stripe
from celery.exceptions import Retry
from django.core import mail
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import (
    EmailChange,
    Referral,
    ReferralCode,
    ReferralPayout,
    ReferralPayoutStatement,
    RevelUser,
    UserBillingProfile,
)
from accounts.tasks.gdpr import delete_user_account
from api.tests.helpers.gaps import expect_when_built, not_built_yet
from api.tests.helpers.http import (
    assert_account_emptied,
    assert_account_gone,
    assert_account_unchanged,
    confirm_deletion,
    delete_by_email_link,
    mailed_token,
    organizer_pages,
    request_deletion,
)
from api.tests.helpers.outside import Outside
from api.tests.helpers.viewers import person
from api.tests.test_personal_data import stages
from common.models import SiteSettings
from events.models import (
    DiscountCode,
    HeldSeriesPass,
    MembershipPayment,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    Organization,
    OrganizationMember,
    OrganizationOwnershipTransfer,
    OwnershipTransferStatus,
    Payment,
    PlatformFeeRecord,
    Refund,
    Ticket,
)
from events.tests import payment_step_helpers as steps
from events.tests.access_helpers import call, client_for
from notifications.enums import NotificationType
from notifications.models import Notification
from revel.celery import app as celery_app

pytestmark = pytest.mark.django_db(transaction=True)

PASSWORD = "a-Strong-password-123!"


def _login(user: RevelUser) -> int:
    body = {"username": user.username, "password": PASSWORD}
    return int(call(Client(), "POST", "token_obtain_pair", body).status_code)


# ---- nothing special, owner, recent email change ----


def test_d01_an_account_with_nothing_special_is_removed() -> None:
    user = stages.subject()
    assert _login(user) == 200

    deletion = delete_by_email_link(user)

    assert_account_gone(user, deletion)
    assert _login(user) == 401


def test_d01_a_member_is_removed_from_the_organization() -> None:
    org = stages.organization()
    user = stages.subject()
    stages.member(user, org)
    assert "Quillfeather" in organizer_pages(org)["list_organization_members"]

    deletion = delete_by_email_link(user)

    assert_account_gone(user, deletion)
    assert not OrganizationMember.objects.filter(organization=org).exists()
    stages.assert_profile_not_in(organizer_pages(org), user)


def test_d02_an_owner_of_an_organization_gets_the_mail_but_cannot_confirm() -> None:
    org = stages.organization()
    owner = org.owner

    token = request_deletion(owner)
    deletion = confirm_deletion(token)

    assert_account_unchanged(owner, deletion, 400)
    assert Organization.objects.filter(pk=org.pk, owner=owner).exists()


def test_d03_a_recent_email_change_blocks_the_deletion_until_the_undo_window_ends() -> None:
    user = stages.subject()
    old_email = user.email
    with TestCase.captureOnCommitCallbacks(execute=True):
        asked = call(
            client_for(user),
            "POST",
            "email-change-request",
            {"new_email": "moved@example.com", "password": PASSWORD},
        )
    assert asked.status_code == 200, asked.content
    token = mailed_token("moved@example.com", "/account/confirm-email-change")
    with TestCase.captureOnCommitCallbacks(execute=True):
        confirmed = call(Client(), "POST", "email-change-confirm", {"token": token})
    assert confirmed.status_code == 200, confirmed.content
    user.refresh_from_db()
    assert user.email == "moved@example.com" != old_email
    window = EmailChange.objects.get(user=user)
    assert window.expires_at - window.changed_at == timedelta(hours=72)  # the default

    refused = call(client_for(user), "POST", "delete-account-request")
    assert refused.status_code == 400, refused.content

    # A link that was mailed while no undo was possible is refused at the confirmation too.
    EmailChange.objects.filter(pk=window.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
    link = request_deletion(user)
    EmailChange.objects.filter(pk=window.pk).update(expires_at=window.expires_at)
    assert_account_unchanged(user, confirm_deletion(link), 400)

    EmailChange.objects.filter(pk=window.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
    assert_account_gone(user, confirm_deletion(link))


# ---- referrals and payouts ----


def _referrer(*payout_statuses: str) -> tuple[RevelUser, list[ReferralPayout]]:
    """A person who referred somebody, with one payout of 10 EUR for each status."""
    site = SiteSettings.get_solo()
    site.platform_business_name = "Revel Platform"
    site.platform_business_address = "Via Roma 1, Roma"
    site.platform_vat_id = "IT12345678901"
    site.platform_vat_country = "IT"
    site.platform_vat_rate = Decimal("22.00")
    site.save()
    user = stages.subject()
    UserBillingProfile.objects.create(
        user=user,
        billing_name="Dorothea Quillfeather",
        vat_country_code="AT",
        billing_address="Hauptstr. 1, 1010 Wien",
        self_billing_agreed=True,
    )
    code = ReferralCode.objects.create(user=user, code="HIVE0001")
    referral = Referral.objects.create(
        referral_code=code, referred_user=person("invitee"), revenue_share_percent=Decimal("15.00")
    )
    payouts = [
        ReferralPayout.objects.create(
            referral=referral,
            period_start=date(2026, month, 1),
            period_end=date(2026, month, 28),
            net_platform_fees=Decimal("100.00"),
            payout_amount=Decimal("10.00"),
            currency="EUR",
            status=status,
        )
        for month, status in enumerate(payout_statuses, start=1)
    ]
    return user, payouts


@pytest.mark.parametrize(
    ("statuses", "to_lose"),
    [
        pytest.param((), (0, Decimal("0")), id="d04-nothing-to-lose"),
        pytest.param((ReferralPayout.ReferralPayoutStatus.CALCULATED,), (1, Decimal("10")), id="d04-unpaid"),
    ],
)
def test_d04_a_referrer_must_confirm_twice(statuses: tuple[str, ...], to_lose: tuple[int, Decimal]) -> None:
    user, _payouts = _referrer(*statuses)

    token = request_deletion(user)
    refused = confirm_deletion(token)

    assert_account_unchanged(user, refused, 409)
    warning = refused.response.json()
    assert (warning["unpaid_count"], Decimal(warning["unpaid_total"])) == to_lose
    assert ReferralCode.objects.filter(user=user).exists()
    assert_account_gone(user, confirm_deletion(token, force=True))


def test_d04_unpaid_payouts_go_and_paid_payouts_with_their_statements_stay() -> None:
    paid_status, unpaid_status = (
        ReferralPayout.ReferralPayoutStatus.PAID,
        ReferralPayout.ReferralPayoutStatus.CALCULATED,
    )
    user, (paid, unpaid) = _referrer(paid_status, unpaid_status)

    assert_account_gone(user, delete_by_email_link(user, force=True))

    assert not ReferralCode.objects.filter(code="HIVE0001").exists()
    assert not Referral.objects.exists()
    assert not ReferralPayout.objects.filter(pk=unpaid.pk).exists()
    kept = ReferralPayout.objects.get(pk=paid.pk)
    assert (kept.status, kept.payout_amount, kept.referral_id) == (paid_status, Decimal("10.00"), None)
    assert ReferralPayoutStatement.objects.get(payout=paid).document_number


def test_d05_a_payout_in_flight_defers_the_deletion_until_the_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    user, (payout,) = _referrer(ReferralPayout.ReferralPayoutStatus.PENDING)
    # The retry of the task stays in the queue, as if it were not due yet.
    monkeypatch.setattr(celery_app.conf, "task_eager_propagates", False)

    with patch.object(delete_user_account, "retry", return_value=Retry()) as retried:
        deletion = delete_by_email_link(user, force=True)

    assert retried.call_count == 1
    assert deletion.response.status_code == 200, deletion.response.content
    assert deletion.errors == []
    row = RevelUser.objects.get(pk=user.pk)
    assert (row.is_active, row.erased_at, row.email) == (False, None, user.email)
    assert ReferralCode.objects.filter(user=row).exists()

    sweep = celery_app.tasks["accounts.requeue_stale_account_deletions"]
    ReferralPayout.objects.filter(pk=payout.pk).update(status=ReferralPayout.ReferralPayoutStatus.FAILED)
    assert sweep() == {"requeued": 0}
    RevelUser.objects.filter(pk=user.pk).update(deletion_requested_at=timezone.now() - timedelta(hours=25))
    assert sweep() == {"requeued": 1}

    assert not RevelUser.objects.filter(pk=user.pk).exists()


# ---- tickets and passes ----


@pytest.mark.parametrize(
    "ended_ago",
    [pytest.param(None, id="d06-coming"), pytest.param(timedelta(days=119), id="d06-ended-119-days-ago")],
)
def test_d06_a_valid_ticket_stays_and_the_account_is_emptied(ended_ago: timedelta | None) -> None:
    org = stages.organization()
    target = stages.event(org)
    user = stages.subject()
    ticket = stages.paid_ticket(user, stages.tier(target))
    if ended_ago:
        stages.end_event(target, ended_ago)
    snapshot = {"billing_name": "Dorothea Quillfeather", "billing_address": "Imkergasse 4"}
    Payment.objects.filter(ticket=ticket).update(buyer_billing_snapshot=snapshot)
    assert Payment.objects.get(ticket=ticket).raw_response
    assert _login(user) == 200
    stages.upload_picture(user)

    deletion = delete_by_email_link(user)

    row = assert_account_emptied(user, deletion)
    assert not row.profile_picture
    assert _login(user) == 401
    payment = Payment.objects.get(ticket=ticket)
    assert (payment.amount, payment.status) == (Decimal("10.00"), Payment.PaymentStatus.SUCCEEDED)
    assert payment.raw_response == {}
    assert payment.buyer_billing_snapshot == snapshot
    kept = Ticket.objects.get(pk=ticket.pk)
    assert (kept.status, kept.guest_name, kept.holder_email) == (
        Ticket.TicketStatus.ACTIVE,
        "Dorothea Quillfeather",
        user.email,
    )
    tickets = organizer_pages(org, target)["list_tickets"]
    assert "Dorothea Quillfeather" in tickets
    assert user.email in tickets
    assert user.bio not in tickets
    assert str(user.phone_number) not in tickets


def test_d06_the_kept_ticket_still_opens_the_door() -> None:
    org = stages.organization()
    now = timezone.now()
    target = stages.event(org, check_in_starts_at=now - timedelta(hours=1), check_in_ends_at=now + timedelta(days=8))
    user = stages.subject()
    ticket = stages.paid_ticket(user, stages.tier(target))

    assert_account_emptied(user, delete_by_email_link(user))

    ids = {"event_id": target.pk, "code": str(ticket.pk)}
    checked_in = call(client_for(org.owner), "POST", "check_in_ticket", None, **ids)
    assert checked_in.status_code == 200, checked_in.content
    assert Ticket.objects.get(pk=ticket.pk).status == Ticket.TicketStatus.CHECKED_IN


def test_d07_a_paid_ticket_of_an_old_event_goes_and_only_the_fee_is_recorded() -> None:
    org = stages.organization()
    target = stages.event(org)
    user = stages.subject()
    ticket = stages.paid_ticket(user, stages.tier(target))
    payment = Payment.objects.get(ticket=ticket)
    assert payment.platform_fee > 0
    stages.end_event(target, timedelta(days=121))

    deletion = delete_by_email_link(user)

    assert_account_gone(user, deletion)
    assert not Ticket.objects.filter(pk=ticket.pk).exists()
    assert not Payment.objects.exists()
    record = PlatformFeeRecord.objects.get()
    assert (record.pk, record.organization_id, record.source) == (payment.pk, org.pk, PlatformFeeRecord.Source.TICKET)
    assert (record.amount, record.platform_fee) == (Decimal("10.00"), payment.platform_fee)
    stages.assert_profile_not_in(organizer_pages(org, target), user)


def test_d08_a_cancelled_and_refunded_ticket_goes_with_its_payment_and_refund() -> None:
    org = stages.organization()
    target = stages.event(org)
    user = stages.subject()
    ticket = stages.paid_ticket(user, stages.tier(target))
    payment = Payment.objects.get(ticket=ticket)
    stages.cancel_with_refund(ticket)
    assert Refund.objects.filter(payment=payment).count() == 1
    assert "Quillfeather" in organizer_pages(org, target)["list_tickets"]

    deletion = delete_by_email_link(user)

    assert_account_gone(user, deletion)
    assert not Ticket.objects.filter(pk=ticket.pk).exists()
    assert not Payment.objects.exists()
    assert not Refund.objects.exists()
    record = PlatformFeeRecord.objects.get()
    assert (record.pk, record.platform_fee) == (payment.pk, payment.platform_fee)
    stages.assert_profile_not_in(organizer_pages(org, target), user)


def test_d09_a_pending_payment_goes_and_gives_back_the_place_and_the_code(outside: Outside) -> None:
    org = stages.organization()
    target = stages.event(org)
    last_place = stages.tier(target, total_quantity=1)
    code = stages.discount(org)
    user = stages.subject()
    session_id = stages.open_session(user, last_place, discount_code=code.code)
    other = person("other")
    assert stages.checkout(other, last_place).status_code == 429  # sold out
    assert DiscountCode.objects.get(pk=code.pk).times_used == 1

    deletion = delete_by_email_link(user)

    assert_account_gone(user, deletion)
    assert not Ticket.objects.filter(tier=last_place).exists()
    assert not Payment.objects.exists()
    assert outside.stripe.expired_session_ids() == [session_id]
    assert DiscountCode.objects.get(pk=code.pk).times_used == 0
    assert stages.checkout(other, last_place).status_code == 200


def test_d10_an_open_refund_of_a_cancelled_ticket_goes_with_all_its_rows(outside: Outside) -> None:
    org = stages.organization()
    target = stages.event(org)
    user = stages.subject()
    ticket = stages.paid_ticket(user, stages.tier(target))
    stages.cancel_with_refund(ticket)
    assert Refund.objects.get().status == Refund.RefundStatus.PENDING
    payment = Payment.objects.get()
    metadata = outside.stripe.refund.call_args.kwargs["metadata"]

    deletion = delete_by_email_link(user)

    assert_account_gone(user, deletion)
    assert not Ticket.objects.exists()
    assert not Payment.objects.exists()
    assert not Refund.objects.exists()

    # The organizer is told once when Stripe cannot pay that refund.
    failed = {
        "object": "refund",
        "id": "re_test",
        "amount": 1000,
        "currency": "eur",
        "payment_intent": payment.stripe_payment_intent_id,
        "status": "failed",
        "metadata": metadata,
        "failure_reason": "expired_or_canceled_card",
    }
    alerts = Notification.objects.filter(user=org.owner, notification_type=NotificationType.REFUND_FAILED)
    assert not alerts.exists()
    stages.stripe_event("refund.failed", failed, "evt_failed")
    stages.stripe_event("refund.updated", failed, "evt_updated")
    assert alerts.count() == 1


def test_d10_an_open_refund_of_a_kept_ticket_stays_and_its_mail_goes_to_the_kept_address(outside: Outside) -> None:
    org = stages.organization()
    target = stages.event(org)
    user = stages.subject()
    ticket = stages.paid_ticket(user, stages.tier(target))
    with TestCase.captureOnCommitCallbacks(execute=True):
        refunded = call(
            client_for(org.owner), "POST", "refund_ticket_payment", None, event_id=target.pk, ticket_id=ticket.pk
        )
    assert refunded.status_code == 200, refunded.content
    metadata = outside.stripe.refund.call_args.kwargs["metadata"]
    payment = Payment.objects.get(ticket=ticket)

    deletion = delete_by_email_link(user)

    assert_account_emptied(user, deletion)
    assert Refund.objects.get().status == Refund.RefundStatus.PENDING
    mail.outbox.clear()
    refund_object = {
        "object": "refund",
        "id": "re_test",
        "amount": 1000,
        "currency": "eur",
        "payment_intent": payment.stripe_payment_intent_id,
        "status": "succeeded",
        "metadata": metadata,
        "failure_reason": None,
    }
    stages.stripe_event("refund.updated", refund_object, "evt_refunded")
    assert Refund.objects.get().status == Refund.RefundStatus.SUCCEEDED
    assert [message.to for message in mail.outbox if user.email in message.to] == [[user.email]]


def test_d11_an_active_pass_stays_with_the_holder_name_and_address() -> None:
    org = stages.organization()
    user = stages.subject()
    series_pass, held = stages.active_pass(user, org)

    deletion = delete_by_email_link(user)

    assert_account_emptied(user, deletion)
    kept = HeldSeriesPass.objects.get(pk=held.pk)
    assert (kept.status, kept.holder_name, kept.holder_email) == (
        HeldSeriesPass.HeldSeriesPassStatus.ACTIVE,
        "Dotty Quillfeather",
        user.email,
    )
    holders = organizer_pages(org, series_pass=series_pass)["list_series_pass_holders"]
    assert "Dotty Quillfeather" in holders
    assert user.email in holders
    assert user.bio not in holders
    assert str(user.phone_number) not in holders


def test_d12_an_active_subscription_is_cancelled_at_stripe_and_removed(outside: Outside) -> None:
    org = stages.organization()
    user = stages.subject()
    subscription = stages.online_subscription(user, org)
    payment = subscription.payments.get()
    assert "Quillfeather" in organizer_pages(org)["list_subscriptions"]
    assert OrganizationMember.objects.filter(user=user).exists()
    assert MembershipSubscription.history.filter(user_id=user.pk).exists()

    deletion = delete_by_email_link(user)

    assert_account_gone(user, deletion)
    assert [call_.args[0] for call_ in outside.subscription_cancel.call_args_list] == ["sub_hive"]
    assert not MembershipSubscription.objects.exists()
    assert not MembershipPayment.objects.exists()
    assert not MembershipSubscription.history.filter(user_id=user.pk).exists()
    assert not OrganizationMember.objects.filter(organization=org).exists()
    record = PlatformFeeRecord.objects.get()
    assert (record.pk, record.source, record.platform_fee) == (
        payment.pk,
        PlatformFeeRecord.Source.MEMBERSHIP,
        Decimal("1.00"),
    )
    stages.assert_profile_not_in(organizer_pages(org), user)


def test_d12_the_deletion_goes_on_and_logs_the_ids_when_stripe_is_down(outside: Outside) -> None:
    org = stages.organization()
    user = stages.subject()
    stages.online_subscription(user, org)
    outside.subscription_cancel.side_effect = stripe.APIConnectionError("down")

    deletion = delete_by_email_link(user)

    [failure] = [line for line in deletion.logs if line["log_level"] == "error"]
    assert_account_gone(user, deletion, errors=(failure["event"],))
    assert outside.subscription_cancel.called
    assert not MembershipSubscription.objects.exists()
    assert "sub_hive" in json.dumps(failure, default=str)


def test_d13_a_subscription_from_a_register_entry_goes_back_to_the_entry(settings: t.Any) -> None:
    settings.FEATURE_ACCOUNTLESS_SUBSCRIPTIONS = True
    org = stages.organization()
    user = stages.subject()
    record = stages.register_entry(org, user, "Dorothea Quillfeather")
    offline = stages.plan(org, MembershipSubscriptionPlan.PaymentMethod.OFFLINE)
    record.tier = offline.tier
    record.save(update_fields=["tier"])
    created = call(
        client_for(org.owner),
        "POST",
        "create_record_subscription",
        {"plan_id": str(offline.pk), "initial_payment_amount": "10.00", "initial_payment_currency": "EUR"},
        slug=org.slug,
        record_id=record.pk,
    )
    assert created.status_code == 201, created.content
    stages.claim_entry(user, record)
    subscription = MembershipSubscription.objects.get()
    assert subscription.user_id == user.pk

    deletion = delete_by_email_link(user)

    assert_account_gone(user, deletion)
    record.refresh_from_db()
    assert record.user_id is None
    handed_back = MembershipSubscription.objects.get()
    assert (handed_back.user_id, handed_back.record_id, handed_back.status) == (
        None,
        record.pk,
        MembershipSubscription.SubscriptionStatus.CANCELLED,
    )
    assert MembershipPayment.objects.get().subscription_id == subscription.pk


# ---- ownership transfer, repeated confirmation ----


def test_d14_an_open_transfer_ends_when_the_recipient_deletes_and_the_giver_is_refused(settings: t.Any) -> None:
    settings.FEATURE_ORGANIZATION_TRANSFER = True
    org = stages.organization()
    recipient = stages.subject()
    with TestCase.captureOnCommitCallbacks(execute=True):
        started = call(
            client_for(org.owner),
            "POST",
            "start_ownership_transfer",
            {
                "recipient_email": recipient.email,
                "recipient_email_confirm": recipient.email,
                "previous_owner_role": "stay_staff",
                "password": PASSWORD,
                "acknowledge": True,
            },
            slug=org.slug,
        )
    assert started.status_code == 201, started.content
    transfer = OrganizationOwnershipTransfer.objects.get()
    assert transfer.recipient_email == recipient.email
    open_status = transfer.status
    assert_account_unchanged(org.owner, delete_by_email_link(org.owner), 400)
    transfer.refresh_from_db()
    assert transfer.status == open_status

    deletion = delete_by_email_link(recipient)

    assert_account_gone(recipient, deletion)
    transfer.refresh_from_db()
    assert transfer.status == OwnershipTransferStatus.CANCELLED != open_status
    assert transfer.recipient_email != recipient.email
    assert Organization.objects.get(pk=org.pk).owner_id == org.owner_id


def test_d15_while_a_deletion_is_pending_nothing_can_be_done_and_it_runs_once() -> None:
    org = stages.organization()
    target = stages.event(org)
    free = stages.tier(target, payment_method="free", price=Decimal("0"))
    user = stages.subject()
    session = client_for(user)
    first, second = request_deletion(user), request_deletion(user)
    assert first != second

    with patch.object(delete_user_account, "delay") as queued:
        deletion = confirm_deletion(first)
        assert deletion.response.status_code == 200, deletion.response.content
        assert confirm_deletion(first).response.status_code == 401
        assert confirm_deletion(second).response.status_code == 200

    assert queued.call_count == 1
    assert session.get(reverse("api:me")).status_code == 401
    payload = {"items": [{"tier_id": str(free.pk), "tickets": [{"guest_name": "Dot"}]}]}
    assert steps.post_json(session, "multi_tier_checkout", payload, event_id=target.pk).status_code == 401
    assert RevelUser.objects.get(pk=user.pk).email == user.email
    assert not Ticket.objects.exists()

    delete_user_account.apply(args=queued.call_args.args, kwargs=dict(queued.call_args.kwargs)).get()
    assert_account_gone(user, deletion)


# ---- the organizer's revenue ----


def _financials(org: Organization) -> str:
    return stages.page(org.owner, "organization_financials", slug=org.slug)


def _revenue_of_removed_ticket(org: Organization, user: RevelUser, cancel: bool) -> t.Callable[[], str]:
    target = stages.event(org)
    ticket = stages.paid_ticket(user, stages.tier(target))
    if cancel:
        stages.cancel_with_refund(ticket)
    else:
        stages.end_event(target, timedelta(days=121))
    return lambda: _financials(org)


def _revenue_of_subscription(org: Organization, user: RevelUser) -> t.Callable[[], str]:
    stages.online_subscription(user, org)
    return lambda: _financials(org)


def _revenue_of_event_page(org: Organization, user: RevelUser) -> t.Callable[[], str]:
    target = stages.event(org)
    stages.paid_ticket(user, stages.tier(target))
    stages.end_event(target, timedelta(days=121))
    return lambda: stages.page(org.owner, "event_revenue", event_id=target.pk)


def _gross_amounts(value: t.Any) -> set[str]:
    """Every ``gross`` amount anywhere in a revenue answer."""
    if isinstance(value, dict):
        own = {value["gross"]} if "gross" in value else set()
        return own.union(*(_gross_amounts(item) for item in value.values()))
    if isinstance(value, list):
        return set[str]().union(*(_gross_amounts(item) for item in value))
    return set()


@not_built_yet
@pytest.mark.parametrize(
    "stage",
    [
        pytest.param("old-event", id="d07-old-event-ticket"),
        pytest.param("cancelled", id="d08-cancelled-ticket"),
        pytest.param("subscription", id="d12-subscription"),
        pytest.param("event-page", id="d28-event-revenue-page"),
    ],
)
def test_d07_d08_d12_d28_the_organizer_revenue_is_the_same_after_the_deletion(stage: str) -> None:
    org = stages.organization()
    user = stages.subject()
    builders: dict[str, t.Callable[[], t.Callable[[], str]]] = {
        "old-event": lambda: _revenue_of_removed_ticket(org, user, cancel=False),
        "cancelled": lambda: _revenue_of_removed_ticket(org, user, cancel=True),
        "subscription": lambda: _revenue_of_subscription(org, user),
        "event-page": lambda: _revenue_of_event_page(org, user),
    }
    revenue = builders[stage]()
    before = revenue()
    assert _gross_amounts(json.loads(before)) == {"10.00"}, before

    assert_account_gone(user, delete_by_email_link(user))

    after = revenue()
    expect_when_built(json.loads(after) == json.loads(before), "revenue of a sale stays after a deletion")
