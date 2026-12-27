"""Small builders, one for each stage an account can be in when its owner deletes it."""

import io
import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import stripe
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.models import RevelUser
from api.tests.helpers.http import send_mail_to_real_addresses
from api.tests.helpers.viewers import person, staff_with
from events.models import (
    DiscountCode,
    Event,
    EventSeries,
    HeldSeriesPass,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationStaff,
    SeriesPass,
    Ticket,
    TicketTier,
)
from events.tests import payment_step_helpers as steps
from events.tests.access_helpers import call, client_for
from events.tests.cart_helpers import to_cart

STRIPE_ACCOUNT = "acct_test"


def subject() -> RevelUser:
    """The person who deletes the account, with values that are easy to find again."""
    send_mail_to_real_addresses()
    return person(
        "dorothea",
        first_name="Dorothea",
        last_name="Quillfeather",
        preferred_name="Dotty Quillfeather",
        phone_number="+436609871234",
        bio="Keeps bees in Ottakring",
    )


# The member register is the organization's own record: it keeps the name and the address.
_REGISTER_PAGES = ("list_member_register", "export_member_register")


def assert_profile_not_in(pages: dict[str, str], user: RevelUser) -> None:
    """No page but the member register shows the name, the address, the phone number or the bio of ``user``."""
    values = ("Dorothea", "Quillfeather", user.email, str(user.phone_number), user.bio)
    found = [
        (name, value)
        for name, text in pages.items()
        for value in values
        if name not in _REGISTER_PAGES and value.casefold() in text.casefold()
    ]
    assert found == [], found


def organization(name: str = "Hive Collective") -> Organization:
    """A public organization that takes online payments, membership requests and contact messages."""
    send_mail_to_real_addresses()
    org = Organization.objects.create(name=name, slug=name.lower().replace(" ", "-"), owner=person("owner"))
    steps.make_stripe_ready(org, STRIPE_ACCOUNT)
    Organization.objects.filter(pk=org.pk).update(
        contact_email="inbox@example.org",
        contact_email_verified=True,
        contact_method=Organization.ContactMethod.FORM,
        accept_membership_requests=True,
    )
    org.refresh_from_db()
    return org


def event(org: Organization, **fields: t.Any) -> Event:
    """An open, public, ticketed event next week, with no tier.

    It opens without the notices to everybody who may attend: they take about a second for each event.
    """
    created = steps.make_event(org, status=Event.EventStatus.DRAFT, **fields)
    Event.objects.filter(pk=created.pk).update(status=Event.EventStatus.OPEN)
    created.refresh_from_db()
    return created


def rsvp_event(org: Organization, **fields: t.Any) -> Event:
    """An open event next week that takes RSVPs."""
    return event(org, requires_ticket=False, **fields)


def end_event(target: Event, ago: timedelta) -> None:
    """Move the event so that it ended ``ago`` before now."""
    end = timezone.now() - ago
    Event.objects.filter(pk=target.pk).update(start=end - timedelta(hours=3), end=end)


def tier(target: Event, payment_method: str = TicketTier.PaymentMethod.ONLINE, **fields: t.Any) -> TicketTier:
    """A tier of 10 EUR."""
    return steps.make_tier(target, payment_method, **fields)


def rsvp(user: RevelUser, target: Event, answer: str = "yes") -> None:
    """Answer the RSVP of ``target``."""
    response = call(client_for(user), "POST", "rsvp_event", None, event_id=target.pk, answer=answer)
    assert response.status_code == 200, response.content


def checkout(user: RevelUser, target: TicketTier, **extra: t.Any) -> t.Any:
    """Ask for one ticket of ``target``; return the answer."""
    payload = to_cart(target, {"tickets": [{"guest_name": user.get_full_name()}], **extra})
    with TestCase.captureOnCommitCallbacks(execute=True):
        return steps.post_json(client_for(user), "multi_tier_checkout", payload, event_id=target.event_id)


def open_session(user: RevelUser, target: TicketTier, **extra: t.Any) -> str:
    """Reserve a ticket and open its payment session; return the Stripe session id."""
    response = checkout(user, target, **extra)
    assert response.status_code == 200, response.content
    step = steps.session_step(user, response.json()["reservation_id"])
    assert step.status_code == 200, step.content
    return str(step.json()["checkout_url"]).rsplit("/", 1)[-1]


def paid_ticket(user: RevelUser, target: TicketTier) -> Ticket:
    """A ticket that ``user`` paid online."""
    session_id = open_session(user, target)
    assert steps.pay(session_id, 1000).status_code == 200
    ticket = Ticket.objects.get(user=user, tier=target)
    assert ticket.status == Ticket.TicketStatus.ACTIVE
    return ticket


def cancel_with_refund(ticket: Ticket) -> None:
    """The organizer cancels the ticket and refunds it in full."""
    owner = ticket.event.organization.owner
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = call(
            client_for(owner),
            "POST",
            "cancel_ticket",
            {"refund_amount": "10.00"},
            event_id=ticket.event_id,
            ticket_id=ticket.pk,
        )
    assert response.status_code == 200, response.content


def stripe_event(event_type: str, obj: dict[str, t.Any], event_id: str) -> None:
    """Deliver a Stripe event of the connected account to the webhook; only the signature check is faked."""
    delivery = stripe.Event.construct_from(
        {"id": event_id, "type": event_type, "account": STRIPE_ACCOUNT, "data": {"object": obj}}, "sk_test"
    )
    with patch("events.controllers.stripe_webhook.stripe_webhooks.verify_webhook", return_value=delivery):
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = Client().post(
                reverse("api:handle_webhook"), data="{}", content_type="application/json", HTTP_STRIPE_SIGNATURE="test"
            )
    assert response.status_code == 200, response.content


def pay_subscription_invoice(name: str, *, amount: int, fee: int) -> None:
    """Deliver ``invoice.paid`` for the first month of the subscription ``sub_<name>``; amounts in cents."""
    start = int(timezone.now().timestamp())
    invoice = {
        "id": f"in_{name}",
        "object": "invoice",
        "billing_reason": "subscription_create",
        "amount_paid": amount,
        "amount_due": amount,
        "currency": "eur",
        "parent": {"subscription_details": {"subscription": f"sub_{name}", "metadata": {}}},
        "payments": {
            "data": [
                {
                    "payment": {
                        "type": "payment_intent",
                        "payment_intent": {"id": f"pi_{name}", "application_fee_amount": fee},
                    }
                }
            ]
        },
        "lines": {"data": [{"amount": amount, "period": {"start": start, "end": start + 30 * 24 * 3600}}]},
    }
    stripe_event("invoice.paid", invoice, f"evt_invoice_{name}")


def discount(org: Organization) -> DiscountCode:
    """A code of 10 percent that can be used once."""
    return DiscountCode.objects.create(
        organization=org,
        code="ONCE10",
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
        max_uses=1,
    )


def active_pass(user: RevelUser, org: Organization) -> tuple[SeriesPass, HeldSeriesPass]:
    """A series pass that ``user`` bought and paid online."""
    series = EventSeries.objects.create(organization=org, name="Season of bees", slug="season-of-bees")
    series_pass, _events = steps.make_series_pass(series)
    response = steps.reserve_pass(user, series_pass)
    assert response.status_code == 200, response.content
    step = steps.pass_session_step(user, response.json()["reservation_id"])
    assert step.status_code == 200, step.content
    session_id = str(step.json()["checkout_url"]).rsplit("/", 1)[-1]
    assert steps.pay(session_id, 3000).status_code == 200
    held = HeldSeriesPass.objects.get(user=user)
    assert held.status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
    return series_pass, held


def member(user: RevelUser, org: Organization) -> MembershipTier:
    """``user`` asks to join and the owner approves."""
    membership_tier = MembershipTier.objects.create(organization=org, name="Workers")
    response = call(client_for(user), "POST", "create_membership_request", {"message": "Please"}, slug=org.slug)
    assert response.status_code in (200, 201), response.content
    approve(org, client_for(org.owner), response.json()["id"], membership_tier)
    return membership_tier


def approve(org: Organization, staff: Client, request_id: str, membership_tier: MembershipTier) -> None:
    """Approve a membership request."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = call(
            staff,
            "POST",
            "approve_membership_request",
            {"tier_id": str(membership_tier.pk)},
            slug=org.slug,
            request_id=request_id,
        )
    assert response.status_code == 204, response.content


def plan(org: Organization, payment_method: str) -> MembershipSubscriptionPlan:
    """A monthly plan of 10 EUR on a new tier."""
    membership_tier = MembershipTier.objects.create(organization=org, name=f"{payment_method} keepers")
    return MembershipSubscriptionPlan.objects.create(
        tier=membership_tier,
        name="Monthly",
        price=Decimal("10"),
        currency="EUR",
        payment_method=payment_method,
    )


def online_subscription(user: RevelUser, org: Organization) -> MembershipSubscription:
    """A running Stripe subscription with one paid invoice that carries a platform fee."""
    subscription = MembershipSubscription.objects.create(
        user=user,
        plan=plan(org, MembershipSubscriptionPlan.PaymentMethod.ONLINE),
        organization=org,
        status=MembershipSubscription.SubscriptionStatus.PENDING,
        stripe_subscription_id="sub_hive",
    )
    pay_subscription_invoice("hive", amount=1000, fee=100)
    subscription.refresh_from_db()
    assert subscription.status == MembershipSubscription.SubscriptionStatus.ACTIVE
    assert subscription.payments.count() == 1
    return subscription


def register_entry(org: Organization, user: RevelUser, full_name: str) -> MembershipRecord:
    """An entry of the member register that staff wrote, not yet linked to an account."""
    membership_tier = MembershipTier.objects.create(organization=org, name="Registered")
    response = call(
        client_for(org.owner),
        "POST",
        "create_member_register_record",
        {
            "full_name": full_name,
            "email": user.email,
            "tier_id": str(membership_tier.pk),
            "valid_from": (timezone.now() - timedelta(days=30)).isoformat(),
        },
        slug=org.slug,
    )
    assert response.status_code == 201, response.content
    return MembershipRecord.objects.get(pk=response.json()["id"])


def claim_entry(user: RevelUser, record: MembershipRecord) -> None:
    """Staff invite the entry, and ``user`` claims it."""
    org = record.organization
    with TestCase.captureOnCommitCallbacks(execute=True):
        invited = call(
            client_for(org.owner), "POST", "invite_member_register_record", slug=org.slug, record_id=record.pk
        )
    assert invited.status_code == 200, invited.content
    record.refresh_from_db()
    # The person may already be linked by the verified address; then there is nothing to claim.
    if record.user_id is None:
        claimed = call(client_for(user), "POST", "claim_member_register_invite", token=record.invite_token)
        assert claimed.status_code == 200, claimed.content
        record.refresh_from_db()
    assert record.user_id == user.pk


def staff_member(org: Organization, user: RevelUser, *permissions: str) -> None:
    """Make ``user`` a staff member with exactly ``permissions``."""
    template = staff_with(org, *permissions)
    OrganizationStaff.objects.filter(organization=org, user=template).update(user=user)


def png() -> bytes:
    """A small picture."""
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), (120, 30, 200)).save(buffer, format="PNG")
    return buffer.getvalue()


def page(user: RevelUser, url_name: str, **url_kwargs: t.Any) -> str:
    """The text of a page that ``user`` opens."""
    response = client_for(user).get(reverse(f"api:{url_name}", kwargs=url_kwargs))
    assert response.status_code == 200, response.content
    return str(response.content.decode())


def upload_picture(user: RevelUser) -> None:
    """``user`` uploads a profile picture."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = client_for(user).post(
            reverse("api:upload-profile-picture"),
            {"profile_picture": SimpleUploadedFile("me.png", png(), content_type="image/png")},
        )
    assert response.status_code == 200, response.content
    user.refresh_from_db()
    assert user.profile_picture
