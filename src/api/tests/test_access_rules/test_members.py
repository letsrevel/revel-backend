"""What a membership opens: its status, its level, how a person joins, and how a paid plan runs."""

import contextlib
import itertools
import typing as t
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import stripe
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import (
    act,
    assert_accepted,
    assert_active_tickets,
    assert_no_place,
    assert_refused,
    buy,
    review,
    rsvp,
    run_job,
)
from api.tests.helpers.http import mailed_token
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    TicketTier,
)
from events.tests.payment_step_helpers import pay

pytestmark = pytest.mark.django_db

Status = OrganizationMember.MembershipStatus
_EXPIRY_JOB = "events.expire_subscriptions_past_grace"
_NOT_FOR_YOU = "You are not allowed to purchase from this tier."


def _evening(organizer: Organizer, event_fields: dict[str, t.Any] | None = None, **tier: t.Any) -> TicketTier:
    """A ticketed event with one free tier; ``tier`` fields override."""
    event = organizer.event(requires_ticket=True, **(event_fields or {}))
    return organizer.tier(event, **tier)


def _members_only(organizer: Organizer) -> TicketTier:
    return _evening(organizer, {"event_type": "members-only"})


def _members_tier(organizer: Organizer) -> TicketTier:
    return _evening(organizer, purchasable_by="members")


def _member_with(organizer: Organizer, status: str) -> RevelUser:
    user = person("mia")
    OrganizationMember.objects.create(organization=organizer.organization, user=user, status=status)
    return user


def _assert_not_for_you(response: t.Any) -> None:
    assert response.status_code == 403, response.content
    assert response.json()["detail"] == _NOT_FOR_YOU


def _assert_ticket(user: RevelUser, tier: TicketTier) -> None:
    assert_accepted(buy(user, tier))
    assert_active_tickets(user, tier.event)


# ---- membership status and level ----


@pytest.mark.parametrize("step", ["rsvp", "checkout"])
def test_a07_paused_member_is_refused_at_a_members_only_event(organizer: Organizer, step: str) -> None:
    """A paused member cannot join a members-only event. An active member can."""
    requires_ticket = step == "checkout"
    event = organizer.event(event_type="members-only", requires_ticket=requires_ticket)
    tier = organizer.tier(event) if requires_ticket else None
    paused, active = person("pia"), person("ada")
    for user in (paused, active):
        organizer.add_member(user)
    organizer.set_member(paused, status="paused")

    def join(user: RevelUser) -> t.Any:
        return buy(user, tier) if tier else rsvp(user, event)

    assert_refused(join(paused), "membership_inactive")
    assert_no_place(paused, event)
    assert_accepted(join(active))
    if requires_ticket:
        assert_active_tickets(active, event)


def test_a08_paused_member_buys_a_members_visible_tier_open_to_all(organizer: Organizer) -> None:
    """A paused member still sees a members tier that anyone may buy, and buys it."""
    tier = _evening(organizer, visibility="members-only")
    paused, active = person("pia"), person("ada")
    for user in (paused, active):
        organizer.add_member(user)
    organizer.set_member(paused, status="paused")

    _assert_ticket(paused, tier)
    _assert_ticket(active, tier)


@pytest.mark.parametrize("status", [Status.PAUSED, Status.CANCELLED, Status.AWAITING_PAYMENT])
def test_a09_inactive_member_buys_a_non_member_tier(organizer: Organizer, status: str) -> None:
    """Only an active member is refused at a tier for non-members."""
    tier = _evening(organizer, purchasable_by="non_members")
    inactive, active = _member_with(organizer, status), _member_with(organizer, Status.ACTIVE)

    assert_refused(buy(active, tier), "members_excluded", "choose_another_tier")
    assert_no_place(active, tier.event)
    _assert_ticket(inactive, tier)


@pytest.mark.parametrize("status", ["paused", "cancelled"])
def test_a10_inactive_member_cannot_buy_from_a_members_tier(organizer: Organizer, status: str) -> None:
    """A paused or cancelled member cannot buy a ticket for members."""
    tier = _members_tier(organizer)
    inactive, active = person("ida"), person("ada")
    for user in (inactive, active):
        organizer.add_member(user)
    organizer.set_member(inactive, status=status)

    _assert_not_for_you(buy(inactive, tier))
    assert_no_place(inactive, tier.event)
    _assert_ticket(active, tier)


def test_a11_member_of_another_level_is_told_to_upgrade(organizer: Organizer) -> None:
    """A ticket for one membership level is refused to another level, until staff move the member up."""
    basic, gold = organizer.membership_tier("Basic"), organizer.membership_tier("Gold")
    tier = _evening(organizer, purchasable_by="members", restricted_to_membership_tiers_ids=[str(gold.pk)])
    ana, ben = person("ana"), person("ben")
    organizer.add_member(ana, basic)
    organizer.add_member(ben, gold)

    assert_refused(buy(ana, tier), "membership_tier_required", "upgrade_membership")
    assert_no_place(ana, tier.event)
    _assert_ticket(ben, tier)

    organizer.set_member(ana, tier_id=str(gold.pk))
    _assert_ticket(ana, tier)


# ---- joining, then buying ----


def test_a60_questionnaire_approval_opens_the_members_tier(organizer: Organizer) -> None:
    """A person buys from the members tier once staff approve the membership questionnaire."""
    screening = organizer.questionnaire(questionnaire_type="membership", name="Join us")
    level = organizer.membership_tier("Screened", membership_questionnaire_id=str(screening.pk))
    tier = _members_tier(organizer)
    ana = person("ana")

    inner = screening.questionnaire_id
    submission = {"questionnaire_id": str(inner), "status": "ready"}
    assert_accepted(
        act(
            ana,
            "POST",
            "submit_membership_questionnaire",
            submission,
            slug=organizer.slug,
            questionnaire_id=inner,
        )
    )
    application = {"tier_id": str(level.pk)}
    assert_accepted(act(ana, "POST", "apply_for_membership", application, slug=organizer.slug))
    _assert_not_for_you(buy(ana, tier))
    assert_no_place(ana, tier.event)

    review(screening, ana, "approved")

    assert OrganizationMember.objects.get(user=ana).tier == level
    _assert_ticket(ana, tier)


@pytest.mark.parametrize("step", ["rsvp", "checkout"])
def test_a61_waiting_application_is_told_to_wait_at_a_members_only_event(organizer: Organizer, step: str) -> None:
    """A waiting application is refused with "pending". After the approval the same person gets in."""
    level = organizer.membership_tier("Approved", requires_membership_approval=True)
    requires_ticket = step == "checkout"
    event = organizer.event(event_type="members-only", requires_ticket=requires_ticket)
    tier = organizer.tier(event) if requires_ticket else None
    ana = person("ana")
    assert_accepted(act(ana, "POST", "apply_for_membership", {"tier_id": str(level.pk)}, slug=organizer.slug))

    def join() -> t.Any:
        return buy(ana, tier) if tier else rsvp(ana, event)

    assert_refused(join(), "membership_application_pending", "wait_for_membership_approval")
    assert_no_place(ana, event)

    application = OrganizationMembershipRequest.objects.get(user=ana)
    approved = act(
        organizer.owner,
        "POST",
        "approve_membership_request",
        {},
        slug=organizer.slug,
        request_id=application.pk,
    )
    assert approved.status_code == 204, approved.content

    assert_accepted(join())
    if requires_ticket:
        assert_active_tickets(ana, event)


# ---- day membership ----


def _day_member(organizer: Organizer) -> RevelUser:
    """A person who holds a day membership now, and no membership."""
    day = organizer.membership_tier("Day", kind="temporary")
    user = person("dana")
    MembershipRecord.objects.create(
        organization=organizer.organization,
        user=user,
        full_name=user.get_full_name(),
        kind=MembershipRecord.Kind.TEMPORARY,
        tier=day,
        tier_name=day.name,
        valid_from=timezone.now() - timedelta(hours=1),
        valid_until=timezone.now() + timedelta(days=30),
        source=MembershipRecord.Source.MANUAL,
    )
    return user


@pytest.mark.parametrize("way", ["members_tier", "members_only_event"])
def test_a63_day_member_gets_no_member_access(organizer: Organizer, way: str) -> None:
    """A day membership opens no members tier and no members-only event."""
    tier = _members_tier(organizer) if way == "members_tier" else _members_only(organizer)
    day_member, active = _day_member(organizer), person("ada")
    organizer.add_member(active)

    if way == "members_tier":
        _assert_not_for_you(buy(day_member, tier))
    else:
        assert_refused(buy(day_member, tier), "members_only", "become_member")
    assert_no_place(day_member, tier.event)
    _assert_ticket(active, tier)


def test_a64_day_member_buys_a_non_member_tier(organizer: Organizer) -> None:
    """A day member counts as a non-member."""
    tier = _evening(organizer, purchasable_by="non_members")
    day_member, active = _day_member(organizer), person("ada")
    organizer.add_member(active)

    assert_refused(buy(active, tier), "members_excluded", "choose_another_tier")
    assert_no_place(active, tier.event)
    _assert_ticket(day_member, tier)


# ---- the member register ----


def _register_entry(organizer: Organizer, email: str, **fields: t.Any) -> str:
    """An entry in the member register for a person without an account; return its id."""
    level = organizer.membership_tier(f"Register {MembershipTier.objects.count()}")
    payload = {
        "full_name": "Rita Register",
        "email": email,
        "tier_id": str(level.pk),
        "valid_from": (timezone.now() - timedelta(days=30)).isoformat(),
        **fields,
    }
    return str(organizer.do("POST", "create_member_register_record", payload, slug=organizer.slug)["id"])


def _verify_email(user: RevelUser) -> None:
    """The person asks for the verification mail and opens its link."""
    assert_accepted(act(None, "POST", "resend-verification-email", {"email": user.email}))
    assert_accepted(act(None, "POST", "verify-email", {"token": mailed_token(user.email)}))


def _linked(record_id: str) -> RevelUser | None:
    return MembershipRecord.objects.get(pk=record_id).user


@pytest.mark.parametrize("way", ["members_tier", "members_only_event"])
def test_a65_verified_email_links_the_register_entry_and_opens_access(organizer: Organizer, way: str) -> None:
    """A person in the register gets member access when they verify their email address."""
    tier = _members_tier(organizer) if way == "members_tier" else _members_only(organizer)
    rita = person("rita", email_verified=False)
    record = _register_entry(organizer, rita.email)

    if way == "members_tier":
        _assert_not_for_you(buy(rita, tier))
    else:
        assert_refused(buy(rita, tier), "members_only", "become_member")
    assert_no_place(rita, tier.event)

    _verify_email(rita)

    assert _linked(record) == rita
    _assert_ticket(rita, tier)


def test_a66_ended_register_entry_opens_nothing(organizer: Organizer) -> None:
    """An entry that has ended gives no access after the verification. An open entry does."""
    tier = _members_tier(organizer)
    ended, current = person("ella", email_verified=False), person("cora", email_verified=False)
    _register_entry(organizer, ended.email, valid_until=(timezone.now() - timedelta(days=1)).isoformat())
    _register_entry(organizer, current.email)

    _verify_email(ended)
    _verify_email(current)

    _assert_not_for_you(buy(ended, tier))
    assert_no_place(ended, tier.event)
    _assert_ticket(current, tier)


def test_a67_banned_email_is_not_linked_and_finds_no_event(organizer: Organizer) -> None:
    """A banned email address is not linked to its register entry, and the event is not found."""
    tier = _members_only(organizer)
    banned, clean = person("bea", email_verified=False), person("cora", email_verified=False)
    banned_record = _register_entry(organizer, banned.email)
    clean_record = _register_entry(organizer, clean.email)
    organizer.ban(banned.email)

    _verify_email(banned)
    _verify_email(clean)

    assert _linked(banned_record) is None
    assert act(banned, "GET", "get_event", event_id=tier.event_id).status_code == 404
    assert buy(banned, tier).status_code == 404
    assert_no_place(banned, tier.event)
    assert _linked(clean_record) == clean
    assert act(clean, "GET", "get_event", event_id=tier.event_id).status_code == 200
    _assert_ticket(clean, tier)


# ---- paid membership plans ----


def _plan(organizer: Organizer, **fields: t.Any) -> str:
    """A monthly plan of 10 EUR on its own membership level; return its id."""
    level = organizer.membership_tier(f"Paid {MembershipTier.objects.count()}")
    payload = {"name": "Monthly", "price": "10", "currency": "EUR", **fields}
    created = organizer.do("POST", "create_subscription_plan", payload, slug=organizer.slug, tier_id=level.pk)
    return str(created["id"])


def _subscribe(organizer: Organizer, user: RevelUser, plan_id: str) -> MembershipSubscription:
    payload = {"plan_id": plan_id}
    assert_accepted(act(user, "POST", "subscribe_to_membership_plan", payload, org_id=organizer.organization.pk))
    return MembershipSubscription.objects.get(user=user)


def _record_payment(organizer: Organizer, subscription: MembershipSubscription) -> None:
    payload = {"amount": "10", "currency": "EUR"}
    organizer.do("POST", "record_subscription_payment", payload, slug=organizer.slug, sub_id=subscription.pk)


def _paying_member(organizer: Organizer, plan_id: str, name: str = "pam") -> tuple[RevelUser, MembershipSubscription]:
    """A person whose first offline payment is recorded."""
    user = person(name)
    subscription = _subscribe(organizer, user, plan_id)
    _record_payment(organizer, subscription)
    return user, subscription


def _end_period(subscription: MembershipSubscription, days_ago: int) -> None:
    """Move the paid period into the past."""
    end = timezone.now() - timedelta(days=days_ago, hours=1)
    MembershipSubscription.objects.filter(pk=subscription.pk).update(
        current_period_start=end - timedelta(days=30), current_period_end=end
    )


def test_a69_offline_plan_opens_the_members_tier_at_the_first_payment(organizer: Organizer) -> None:
    """A person who awaits payment cannot buy a members ticket. After the recorded payment they can."""
    tier = _members_tier(organizer)
    pam = person("pam")
    subscription = _subscribe(organizer, pam, _plan(organizer))

    _assert_not_for_you(buy(pam, tier))
    assert_no_place(pam, tier.event)

    _record_payment(organizer, subscription)

    _assert_ticket(pam, tier)


def test_a70_member_keeps_access_in_the_grace_period(organizer: Organizer) -> None:
    """A member whose payment is late buys a members ticket during the grace period."""
    Organization.objects.filter(pk=organizer.organization.pk).update(membership_grace_period_days=14)
    tier = _members_tier(organizer)
    pam, subscription = _paying_member(organizer, _plan(organizer))
    _end_period(subscription, days_ago=2)

    run_job(_EXPIRY_JOB)
    run_job(_EXPIRY_JOB)

    subscription.refresh_from_db()
    assert subscription.status == MembershipSubscription.SubscriptionStatus.PAST_DUE
    _assert_ticket(pam, tier)


def test_a71_member_loses_access_after_the_grace_period(organizer: Organizer) -> None:
    """After the grace period and the daily job, a late member cannot buy a members ticket."""
    Organization.objects.filter(pk=organizer.organization.pk).update(membership_grace_period_days=14)
    tier = _members_tier(organizer)
    plan_id = _plan(organizer)
    late, late_subscription = _paying_member(organizer, plan_id, "lea")
    in_grace, grace_subscription = _paying_member(organizer, plan_id, "gus")
    _end_period(late_subscription, days_ago=15)
    _end_period(grace_subscription, days_ago=2)

    run_job(_EXPIRY_JOB)
    run_job(_EXPIRY_JOB)

    _assert_not_for_you(buy(late, tier))
    assert_no_place(late, tier.event)
    _assert_ticket(in_grace, tier)


def test_a72_cancelled_member_keeps_access_until_the_job_after_the_period(organizer: Organizer) -> None:
    """A cancellation at period end closes the members tier only when the job runs after the period."""
    in_period, before_job, after_job = (_members_tier(organizer) for _ in range(3))
    pam, subscription = _paying_member(organizer, _plan(organizer))
    organizer.do("POST", "cancel_subscription", {"immediate": False}, slug=organizer.slug, sub_id=subscription.pk)

    run_job(_EXPIRY_JOB)
    _assert_ticket(pam, in_period)

    _end_period(subscription, days_ago=0)
    _assert_ticket(pam, before_job)

    run_job(_EXPIRY_JOB)
    _assert_not_for_you(buy(pam, after_job))
    assert_no_place(pam, after_job.event)


def _invoice_event(subscription_id: str, *, paid: bool) -> None:
    """Deliver the result of the first invoice to the webhook; only the signature check is faked."""
    now = int(timezone.now().timestamp())
    end = now + 30 * 24 * 3600
    invoice = {
        "id": f"in_{subscription_id}",
        "subscription": subscription_id,
        "payment_intent": f"pi_{subscription_id}",
        "amount_due": 1000,
        "amount_paid": 1000 if paid else 0,
        "application_fee_amount": 0,
        "currency": "eur",
        "lines": {"data": [{"period": {"start": now, "end": end}}]},
    }
    kind = "invoice.paid" if paid else "invoice.payment_failed"
    event = stripe.Event.construct_from(
        {"id": f"evt_{kind}_{subscription_id}", "type": kind, "account": "acct_test", "data": {"object": invoice}},
        "sk_test",
    )
    with patch("events.controllers.stripe_webhook.stripe_webhooks.verify_webhook", return_value=event):
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = Client().post(
                reverse("api:handle_webhook"),
                data="{}",
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE="test",
            )
    assert response.status_code == 200, response.content


def _finish_online_checkout(organizer: Organizer, user: RevelUser, plan_id: str, name: str) -> str:
    """The person subscribes and completes the payment page; return the id of the payment subscription."""
    subscription = _subscribe(organizer, user, plan_id)
    subscription_id = f"sub_{name}"
    completed = pay(
        subscription.stripe_checkout_session_id,
        1000,
        session_fields={
            "mode": "subscription",
            "subscription": subscription_id,
            "metadata": {"membership_subscription_id": str(subscription.pk)},
        },
    )
    assert completed.status_code == 200, completed.content
    return subscription_id


@contextlib.contextmanager
def _online_plan_payments() -> Iterator[None]:
    """Fake the calls of the payment service that only an online plan makes."""
    price = stripe.Price.construct_from(
        {
            "id": "price_test",
            "active": True,
            "unit_amount": 1000,
            "currency": "eur",
            "recurring": {"interval": "month", "interval_count": 1},
        },
        "sk_test",
    )
    customers = (SimpleNamespace(id=f"cus_test_{number}") for number in itertools.count())
    with (
        patch("stripe.Product.create", return_value=stripe.Product.construct_from({"id": "prod_test"}, "sk_test")),
        patch("stripe.Price.create", return_value=price),
        patch("stripe.Price.retrieve", return_value=price),
        patch("stripe.Customer.create", side_effect=lambda **kwargs: next(customers)),
    ):
        yield


@pytest.mark.parametrize("way", ["members_tier", "members_only_event"])
def test_a73_failed_first_online_invoice_opens_nothing(organizer: Organizer, way: str) -> None:
    """When the first online invoice fails, the person gets no member access. A paid invoice gives it."""
    organizer.take_online_payments()
    tier = _members_tier(organizer) if way == "members_tier" else _members_only(organizer)
    with _online_plan_payments():
        plan_id = _plan(organizer, payment_method="online")
        failed, paid = person("fay"), person("pam")
        failed_id = _finish_online_checkout(organizer, failed, plan_id, "fay")
        paid_id = _finish_online_checkout(organizer, paid, plan_id, "pam")

    _invoice_event(failed_id, paid=False)
    _invoice_event(paid_id, paid=True)

    if way == "members_tier":
        _assert_not_for_you(buy(failed, tier))
    else:
        assert_refused(buy(failed, tier), "members_only", "become_member")
    assert_no_place(failed, tier.event)
    _assert_ticket(paid, tier)
