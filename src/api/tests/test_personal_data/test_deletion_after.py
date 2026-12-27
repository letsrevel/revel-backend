"""The organization after a deletion: its pages, its counts, its fee records, its staff work, and a failed run."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import OperationalError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Referral, ReferralCode, ReferralPayout, RevelUser
from accounts.service import gdpr
from api.tests.helpers.gaps import expect_when_built, not_built_yet
from api.tests.helpers.http import (
    assert_account_emptied,
    assert_account_gone,
    delete_by_email_link,
    organizer_pages,
)
from api.tests.helpers.outside import Outside
from api.tests.helpers.viewers import person
from api.tests.test_personal_data import stages
from api.tests.test_personal_data.full_life import build_full_life, give_organization_away
from events.models import (
    Event,
    EventRSVP,
    MembershipPayment,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMembershipRequest,
    OrganizationStaff,
    Payment,
    PlatformFeeRecord,
    SeriesPass,
    Ticket,
)
from events.tests.access_helpers import call, client_for
from notifications.enums import NotificationType
from notifications.models import Notification
from revel.celery import app as celery_app

pytestmark = pytest.mark.django_db(transaction=True)


# ---- the organizer's pages at each stage ----

_Stage = tuple[Event, SeriesPass | None, str | None]


def _ticket_kept(org: Organization, user: RevelUser) -> _Stage:
    target = stages.event(org)
    stages.paid_ticket(user, stages.tier(target))
    return target, None, "list_tickets"


def _ticket_removed(org: Organization, user: RevelUser) -> _Stage:
    target = stages.event(org)
    stages.cancel_with_refund(stages.paid_ticket(user, stages.tier(target)))
    return target, None, None


def _active_pass(org: Organization, user: RevelUser) -> _Stage:
    series_pass, held = stages.active_pass(user, org)
    ticket = Ticket.objects.filter(held_pass=held).order_by("event__start").first()
    assert ticket is not None
    return ticket.event, series_pass, "list_series_pass_holders"


def _subscription(org: Organization, user: RevelUser) -> _Stage:
    stages.online_subscription(user, org)
    return stages.event(org), None, None


def _membership(org: Organization, user: RevelUser) -> _Stage:
    stages.member(user, org)
    return stages.event(org), None, None


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_ticket_kept, id="d28-ticket-kept"),
        pytest.param(_ticket_removed, id="d28-ticket-removed"),
        pytest.param(_active_pass, id="d28-active-pass"),
        pytest.param(_subscription, id="d28-subscription"),
        pytest.param(_membership, id="d28-membership"),
    ],
)
def test_d28_every_organizer_page_still_answers(build: t.Callable[[Organization, RevelUser], _Stage]) -> None:
    org = stages.organization()
    user = stages.subject()
    target, series_pass, keeps_on = build(org, user)
    before = organizer_pages(org, target, series_pass)
    assert any("Quillfeather" in text for text in before.values())

    deletion = delete_by_email_link(user)

    assert deletion.response.status_code == 200, deletion.response.content
    assert deletion.errors == []
    after = organizer_pages(org, target, series_pass)
    assert after.keys() == before.keys()
    if keeps_on is None:
        stages.assert_profile_not_in(after, user)
    else:
        assert "Quillfeather" in after[keeps_on]
        assert user.email in after[keeps_on]
        for name, text in after.items():
            assert user.bio not in text, name
            assert str(user.phone_number) not in text, name


def test_d28_every_page_answers_after_the_deletion_of_a_person_with_a_row_everywhere() -> None:
    life = build_full_life()
    give_organization_away(life)
    shop, club = life.organizations["shop"], life.organizations["club"]
    assert life.user.email in stages.page(shop.owner, "list_tickets", event_id=life.main_event.pk)
    assert life.user.email in stages.page(club.owner, "list_organization_members", slug=club.slug)

    assert_account_emptied(life.user, delete_by_email_link(life.user, force=True))

    after = organizer_pages(shop, life.main_event, life.series_pass)
    # The person holds valid tickets and a pass of the shop.
    assert life.user.email in after["list_tickets"]
    assert life.user.email in after["list_series_pass_holders"]
    club_pages = organizer_pages(club)
    assert life.user.email not in club_pages["list_organization_members"]
    for name, text in [*after.items(), *club_pages.items()]:
        assert str(life.user.phone_number) not in text, name
        assert life.user.bio not in text, name


# ---- the steps after the commit ----


def _full_event_with_waiter(user: RevelUser) -> tuple[Event, RevelUser]:
    org = stages.organization()
    target = stages.rsvp_event(org, max_attendees=1, waitlist_open=True)
    stages.rsvp(user, target)
    waiter = person("waiter")
    joined = call(client_for(waiter), "POST", "join_waitlist", event_id=target.pk)
    assert joined.status_code == 200, joined.content
    Notification.objects.all().delete()
    target.refresh_from_db()
    assert target.attendee_count == 1
    return target, waiter


def _types(user: RevelUser) -> set[str]:
    return set(Notification.objects.filter(user=user).values_list("notification_type", flat=True))


def test_d29_the_count_the_waitlist_and_the_staff_notice_follow_the_deletion() -> None:
    user = stages.subject()
    target, waiter = _full_event_with_waiter(user)

    assert_account_gone(user, delete_by_email_link(user))

    target.refresh_from_db()
    assert target.attendee_count == 0
    assert not EventRSVP.objects.filter(event=target).exists()
    assert NotificationType.WAITLIST_SPOT_AVAILABLE in _types(waiter)
    owner = target.organization.owner
    notice = Notification.objects.get(user=owner, notification_type=NotificationType.RSVP_CANCELLED)
    assert notice.context["user_name"] == "Deleted user"


@pytest.mark.parametrize("broken", ["notifications.signals.rsvp.notify_org_staff", "waitlist"])
def test_d29_one_failing_step_does_not_stop_the_others(broken: str) -> None:
    user = stages.subject()
    target, waiter = _full_event_with_waiter(user)
    path = "notifications.signals.waitlist._check_and_notify_waitlist" if broken == "waitlist" else broken

    with patch(path, side_effect=RuntimeError("boom")) as step:
        deletion = delete_by_email_link(user)

    assert step.called
    assert deletion.response.status_code == 200, deletion.response.content
    assert not RevelUser.objects.filter(pk=user.pk).exists()
    target.refresh_from_db()
    assert target.attendee_count == 0
    if broken == "waitlist":
        assert NotificationType.RSVP_CANCELLED in _types(target.organization.owner)
    else:
        assert NotificationType.WAITLIST_SPOT_AVAILABLE in _types(waiter)


# ---- the fee records ----


def test_d30_the_fee_records_hold_the_amounts_and_stripe_ids_and_no_person() -> None:
    org = stages.organization()
    target = stages.event(org)
    user = stages.subject()
    ticket = stages.paid_ticket(user, stages.tier(target))
    stages.cancel_with_refund(ticket)
    ticket_payment = Payment.objects.get()
    membership_payment = stages.online_subscription(user, org).payments.get()

    assert_account_gone(user, delete_by_email_link(user))

    records = {record.source: record for record in PlatformFeeRecord.objects.all()}
    assert records.keys() == {PlatformFeeRecord.Source.TICKET, PlatformFeeRecord.Source.MEMBERSHIP}
    sold = records[PlatformFeeRecord.Source.TICKET]
    assert (sold.amount, sold.platform_fee, sold.stripe_payment_intent_id) == (
        Decimal("10.00"),
        ticket_payment.platform_fee,
        ticket_payment.stripe_payment_intent_id,
    )
    paid = records[PlatformFeeRecord.Source.MEMBERSHIP]
    assert (paid.pk, paid.amount, paid.platform_fee, paid.stripe_invoice_id) == (
        membership_payment.pk,
        Decimal("10.00"),
        Decimal("1.00"),
        "in_hive",
    )
    text = str(list(PlatformFeeRecord.objects.values())).casefold()
    for value in (str(user.pk), user.email, "Dorothea", "Quillfeather"):
        assert value.casefold() not in text, value


# ---- a deletion that fails ----


def _account_with_something_to_lose() -> RevelUser:
    org = stages.organization()
    user = stages.subject()
    stages.online_subscription(user, org)
    code = ReferralCode.objects.create(user=user, code="HIVE0002")
    referral = Referral.objects.create(referral_code=code, referred_user=person("invitee"))
    ReferralPayout.objects.create(
        referral=referral,
        period_start=timezone.now().date(),
        period_end=timezone.now().date(),
        net_platform_fees=Decimal("100.00"),
        payout_amount=Decimal("10.00"),
        currency="EUR",
        status=ReferralPayout.ReferralPayoutStatus.CALCULATED,
    )
    return user


def test_d32_a_database_error_is_tried_again_and_the_deletion_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(celery_app.conf, "task_eager_propagates", False)
    user = stages.subject()
    real = gdpr.purge_user_history
    calls: list[int] = []

    def fail_once(pk: t.Any) -> t.Any:
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("deadlock detected")
        return real(pk)

    with patch.object(gdpr, "purge_user_history", fail_once):
        deletion = delete_by_email_link(user)

    assert len(calls) == 2
    assert_account_gone(user, deletion)


def test_d32_a_final_failure_gives_the_account_back_without_a_message(
    monkeypatch: pytest.MonkeyPatch, outside: Outside
) -> None:
    monkeypatch.setattr(celery_app.conf, "task_eager_propagates", False)
    user = _account_with_something_to_lose()

    with patch.object(gdpr, "purge_user_history", side_effect=OperationalError("deadlock detected")) as step:
        mail.outbox.clear()
        deletion = delete_by_email_link(user, force=True)

    assert step.call_count == 5  # the first try and 4 more
    assert deletion.response.status_code == 200, deletion.response.content
    assert deletion.errors == ["account_deletion_failed"]
    row = RevelUser.objects.get(pk=user.pk)
    assert (row.is_active, row.deletion_requested_at, row.erased_at) == (True, None, None)
    assert (row.email, row.first_name, row.phone_number) == (user.email, "Dorothea", user.phone_number)
    assert client_for(row).get(reverse("api:me")).status_code == 200
    # The link and the notice of the ended membership; nothing about the failure.
    assert [str(m.subject) for m in mail.outbox if user.email in m.to] == [
        "Confirm Account Deletion",
        "Your Hive Collective membership has been cancelled",
    ]
    # What was ended before the failure stays ended.
    assert MembershipSubscription.objects.get().status == MembershipSubscription.SubscriptionStatus.CANCELLED
    assert [call_.args[0] for call_ in outside.subscription_cancel.call_args_list] == ["sub_hive"]
    assert not ReferralPayout.objects.exists()
    assert not ReferralCode.objects.exists()


# ---- a staff member deletes the account ----


def test_d33_the_staff_role_goes_and_the_work_of_the_person_stays() -> None:
    org = stages.organization()
    staff = stages.subject()
    stages.staff_member(org, staff, "check_in_attendees", "manage_members", "manage_subscriptions")
    target = stages.event(org)
    Event.objects.filter(pk=target.pk).update(
        check_in_starts_at=timezone.now() - timedelta(hours=1), check_in_ends_at=timezone.now() + timedelta(days=8)
    )
    guest = person("guest")
    ticket = stages.paid_ticket(guest, stages.tier(target))
    with TestCase.captureOnCommitCallbacks(execute=True):
        checked = call(client_for(staff), "POST", "check_in_ticket", None, event_id=target.pk, code=str(ticket.pk))
    assert checked.status_code == 200, checked.content
    applicant = person("applicant")
    asked = call(client_for(applicant), "POST", "create_membership_request", {"message": "Please"}, slug=org.slug)
    assert asked.status_code in (200, 201), asked.content
    membership_tier = MembershipTier.objects.create(organization=org, name="Workers")
    stages.approve(org, client_for(staff), asked.json()["id"], membership_tier)
    offline = stages.plan(org, MembershipSubscriptionPlan.PaymentMethod.OFFLINE)
    opened = call(
        client_for(staff),
        "POST",
        "create_subscription",
        {
            "user_id": str(applicant.pk),
            "plan_id": str(offline.pk),
            "initial_payment_amount": "10.00",
            "initial_payment_currency": "EUR",
        },
        slug=org.slug,
    )
    assert opened.status_code == 201, opened.content
    assert Ticket.objects.get(pk=ticket.pk).checked_in_by_id == staff.pk
    assert OrganizationMembershipRequest.objects.get().decided_by_id == staff.pk
    status = OrganizationMembershipRequest.objects.get().status
    assert MembershipPayment.objects.get().recorded_by_id == staff.pk
    assert "Quillfeather" in organizer_pages(org, target)["list_organization_staff"]

    assert_account_gone(staff, delete_by_email_link(staff))

    assert not OrganizationStaff.objects.filter(organization=org).exists()
    kept = Ticket.objects.get(pk=ticket.pk)
    assert (kept.status, kept.checked_in_by_id) == (Ticket.TicketStatus.CHECKED_IN, None)
    assert kept.checked_in_at is not None
    decided = OrganizationMembershipRequest.objects.get()
    assert (decided.status, decided.decided_by_id) == (status, None)
    recorded = MembershipPayment.objects.get()
    assert (recorded.amount, recorded.recorded_by_id) == (Decimal("10.00"), None)
    stages.assert_profile_not_in(organizer_pages(org, target), staff)


def _event_link(staff: RevelUser, org: Organization) -> t.Callable[[RevelUser], int]:
    target = stages.event(org)
    made = call(
        client_for(staff),
        "POST",
        "create_event_token",
        {"grants_invitation": True, "invitation_payload": {}, "max_uses": 5},
        event_id=target.pk,
    )
    assert made.status_code == 200, made.content
    token = made.json()["id"]
    return lambda who: int(call(client_for(who), "POST", "event_claim_invitation", token=token).status_code)


def _organization_link(staff: RevelUser, org: Organization) -> t.Callable[[RevelUser], int]:
    membership_tier = MembershipTier.objects.create(organization=org, name="Invited")
    made = call(
        client_for(staff),
        "POST",
        "create_organization_token",
        {"membership_tier_id": str(membership_tier.pk), "max_uses": 5},
        slug=org.slug,
    )
    assert made.status_code in (200, 201), made.content
    token = made.json()["id"]
    return lambda who: int(call(client_for(who), "POST", "organization_claim_invitation", token=token).status_code)


@not_built_yet
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_event_link, id="d33-event-link"),
        pytest.param(_organization_link, id="d33-organization-link"),
    ],
)
def test_d33_an_invite_link_of_a_former_staff_member_can_still_be_claimed(
    build: t.Callable[[RevelUser, Organization], t.Callable[[RevelUser], int]],
) -> None:
    org = stages.organization()
    staff = stages.subject()
    stages.staff_member(org, staff, "invite_to_event", "manage_members")
    claim = build(staff, org)
    assert claim(person("early")) == 200

    assert_account_gone(staff, delete_by_email_link(staff))

    status = claim(person("late"))
    assert status in (200, 400), status  # 400: no such link
    expect_when_built(status == 200, "an invite link outlives the account that made it")
