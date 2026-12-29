"""Guest checkout with tickets for other people, through the routes (#2072)."""

import json
import typing as t
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock

import jwt
import pytest
import structlog
from celery.app.task import Task
from django.core import mail
from django.core.cache import cache
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from django_celery_results.models import TaskResult
from freezegun import freeze_time
from ninja_jwt.tokens import RefreshToken

from accounts.jwt import create_token
from accounts.models import RevelUser
from accounts.service.account import convert_guest
from common.keys import signing_key
from common.models import EmailLog, SiteSettings
from events.models import (
    DiscountCode,
    Event,
    MembershipTier,
    Organization,
    Ticket,
    TicketDayMember,
    TicketTier,
)
from events.service import day_member_copy, day_member_notice, day_member_service, ticket_service

pytestmark = pytest.mark.django_db

Capture = t.Callable[..., AbstractContextManager[list[t.Any]]]
PM = TicketTier.PaymentMethod
BUYER = "guest.buyer@example.com"
OWN = "Gustav Own"
ADA, BEA, CID = "Ada Quaglia", "Bea Zanzibar", "Cid Wombat"
PEOPLE = (ADA, BEA, CID)
NO_CONFIRMATION_WAYS = ["free", "offline", "door", "code"]


def _email(name: str) -> str:
    return f"{name.replace(' ', '.').lower()}@example.org"


def _person(name: str) -> dict[str, t.Any]:
    return {"day_member": {"full_name": name, "email": _email(name)}}


@pytest.fixture(autouse=True)
def site() -> None:
    settings_row = SiteSettings.get_solo()
    settings_row.live_emails = True
    settings_row.save()


@pytest.fixture
def party(organization: Organization, next_week: datetime) -> Event:
    organization.stripe_account_id = "acct_test"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.save()
    event = Event.objects.create(
        organization=organization,
        name="Party",
        slug="party",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        status=Event.EventStatus.OPEN,
        start=next_week,
        end=next_week + timedelta(days=1),
        max_attendees=100,
        can_attend_without_login=True,
        requires_ticket=True,
        max_tickets_per_user=None,
    )
    event.ticket_tiers.update(sales_paused=False)
    return event


def _tiers(party: Event, owner: RevelUser, way: str) -> list[TicketTier]:
    """Two tiers that take other people, paid in the same way."""
    method = {"free": PM.FREE, "offline": PM.OFFLINE, "door": PM.AT_THE_DOOR}.get(way, PM.ONLINE)
    granted = MembershipTier.objects.create(
        organization=party.organization, name="Day", kind=MembershipTier.Kind.TEMPORARY
    )
    tiers = []
    for name in ("Early", "Late"):
        tier = TicketTier.objects.create(
            event=party,
            name=name,
            price=Decimal("0") if method == PM.FREE else Decimal("10.00"),
            currency="EUR",
            payment_method=method,
            grants_membership_tier=granted,
            max_tickets_per_user=10,
        )
        day_member_notice.confirm_for_tier(tier, owner, day_member_copy.NOTICE_VERSION)
        tiers.append(tier)
    if way == "code":
        DiscountCode.objects.create(
            code="FREE100",
            organization=party.organization,
            discount_type=DiscountCode.DiscountType.PERCENTAGE,
            discount_value=Decimal("100"),
            currency="EUR",
            max_uses_per_user=10,
        )
    return tiers


@pytest.fixture
def make_tiers(party: Event, organization_owner_user: RevelUser) -> t.Callable[[str], list[TicketTier]]:
    return lambda way: _tiers(party, organization_owner_user, way)


def _mixed_cart(tiers: list[TicketTier]) -> list[dict[str, t.Any]]:
    """Own and other tickets in the first tier, two other people in the second."""
    return [
        {"tier_id": str(tiers[0].pk), "tickets": [_person(ADA), {"guest_name": OWN}]},
        {"tier_id": str(tiers[1].pk), "tickets": [_person(BEA), _person(CID)]},
    ]


def _post(url: str, body: dict[str, t.Any]) -> t.Any:
    return Client().post(url, data=json.dumps(body), content_type="application/json")


def _checkout(
    party: Event, items: list[dict[str, t.Any]], capture: Capture, email: str = BUYER, **extra: t.Any
) -> t.Any:
    url = reverse("api:guest_multi_tier_checkout", kwargs={"event_id": party.pk})
    body = {"email": email, "first_name": "Gustav", "last_name": "Guest", "items": items, **extra}
    with capture(execute=True):
        return _post(url, body)


def _confirm(token: str, capture: Capture) -> t.Any:
    with capture(execute=True):
        return _post(reverse("api:confirm_guest_action"), {"token": token})


def _claims(token: str) -> dict[str, t.Any]:
    return jwt.decode(token, options={"verify_signature": False})


def _sent_token() -> str:
    return str(mail.outbox[-1].body).split("confirm-action?token=")[1].split()[0]


def _request(party: Event, items: list[dict[str, t.Any]], capture: Capture, way: str = "free") -> str:
    """A checkout that waits for its confirmation link; returns the token of the email."""
    extra = {"discount_code": "FREE100"} if way == "code" else {}
    response = _checkout(party, items, capture, **extra)
    assert response.status_code == 200, response.content
    assert response.json()["requires_payment"] is False
    assert not Ticket.objects.filter(user__email=BUYER, status__in=["active", "pending"], day_member__isnull=False)
    return _sent_token()


def _issued() -> list[tuple[str, str, str]]:
    """(tier, person or "", holder name) of each ticket."""
    rows = {row.ticket_id: row.full_name for row in TicketDayMember.objects.all()}
    return sorted(
        (ticket.tier.name, rows.get(ticket.pk, ""), ticket.guest_name)
        for ticket in Ticket.objects.select_related("tier")
    )


EXPECTED = [("Early", "", OWN), ("Early", ADA, ""), ("Late", BEA, ""), ("Late", CID, "")]


def _page_link_emails() -> list[mail.EmailMessage]:
    return [m for m in mail.outbox if "day-member-tickets?token=" in str(m.body)]


@pytest.mark.parametrize("way", NO_CONFIRMATION_WAYS)
def test_journey_of_a_cart_that_is_confirmed_by_email(
    party: Event,
    make_tiers: t.Callable[[str], list[TicketTier]],
    django_capture_on_commit_callbacks: Capture,
    way: str,
) -> None:
    tiers = make_tiers(way)
    token = _request(party, _mixed_cart(tiers), django_capture_on_commit_callbacks, way)
    key = _claims(token)["persons_key"]

    response = _confirm(token, django_capture_on_commit_callbacks)

    assert response.status_code == 200, response.content
    assert _issued() == EXPECTED
    emails = dict(TicketDayMember.objects.values_list("full_name", "email"))
    assert emails == {name: _email(name) for name in PEOPLE}
    assert cache.get(f"day-member-guest-cart:{key}") is None
    assert not MembershipTier.objects.get(organization=party.organization, name="Day").records.filter(
        ticket__day_member__isnull=False
    )
    pending = list(Ticket.objects.filter(status=Ticket.TicketStatus.PENDING).select_related("tier"))
    assert bool(pending) == (way == "offline")
    assert len(_page_link_emails()) == (0 if pending else 1)
    with django_capture_on_commit_callbacks(execute=True):
        for ticket in pending:
            ticket_service.confirm_ticket_payment(ticket)
    assert len(_page_link_emails()) == 1
    for name in PEOPLE:
        assert [m.to for m in mail.outbox if m.to == [_email(name)]] == [[_email(name)]]


def test_paid_online_cart_stores_the_persons_at_once(
    party: Event, make_tiers: t.Callable[[str], list[TicketTier]], django_capture_on_commit_callbacks: Capture
) -> None:
    with mock.patch.object(cache, "set", wraps=cache.set) as cache_set:
        response = _checkout(party, _mixed_cart(make_tiers("online")), django_capture_on_commit_callbacks)

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["requires_payment"] is True and body["reservation_id"] and body["tickets"] == []
    assert _issued() == EXPECTED
    assert not [c for c in cache_set.call_args_list if str(c.args[0]).startswith("day-member-guest-cart:")]


@pytest.mark.parametrize("way", ["free", "code"])
def test_nothing_of_the_person_leaves_the_cache(
    party: Event,
    make_tiers: t.Callable[[str], list[TicketTier]],
    django_capture_on_commit_callbacks: Capture,
    way: str,
) -> None:
    tiers = make_tiers(way)
    real = Task.apply_async
    with (
        structlog.testing.capture_logs() as logs,
        mock.patch.object(Task, "apply_async", autospec=True, side_effect=real) as dispatched,
    ):
        token = _request(party, _mixed_cart(tiers), django_capture_on_commit_callbacks, way)
        confirmation = list(mail.outbox)
        response = _confirm(token, django_capture_on_commit_callbacks)
    assert response.status_code == 200, response.content

    assert dispatched.call_count >= 3
    others = [m for m in mail.outbox if m.to[0] == BUYER]
    assert len(confirmation) == 1 and len(others) >= 2  # the confirmation link and the page link
    dumped = {
        "token": json.dumps(_claims(token)),
        "url": token,
        "buyer_emails": repr([(m.subject, m.body, getattr(m, "alternatives", None)) for m in others]),
        "email_log": repr([(e.to, e.subject, e.body, e.html) for e in EmailLog.objects.all()]),
        "task_results": repr(list(TaskResult.objects.values())),
        "celery": repr([c.args[1:] + (c.kwargs,) for c in dispatched.call_args_list]),
        "logs": repr(logs),
    }
    assert EmailLog.objects.exists() and "guest_ticket_token_created" in dumped["logs"]
    for where, text in dumped.items():
        for value in (*PEOPLE, *map(_email, PEOPLE), "Quaglia", "Zanzibar", "Wombat", "quaglia"):
            assert value.casefold() not in text.casefold(), f"{value} is in {where}"


def test_token_of_ten_persons_fits_the_link(
    party: Event, make_tiers: t.Callable[[str], list[TicketTier]], django_capture_on_commit_callbacks: Capture
) -> None:
    tier = make_tiers("free")[0]
    names = [f"Person {chr(65 + i)}{'x' * 80}" for i in range(10)]
    items = [{"tier_id": str(tier.pk), "tickets": [_person(name) for name in names]}]

    token = _request(party, items, django_capture_on_commit_callbacks)

    assert len(token) < 1500  # far under _GUEST_TOKEN_MAX_CHARS (4096), whatever the length of the names
    assert _claims(token)["groups"][0]["persons"] == list(range(10))
    assert _confirm(token, django_capture_on_commit_callbacks).status_code == 200
    assert sorted(TicketDayMember.objects.values_list("full_name", flat=True)) == sorted(names)


def test_token_without_persons_is_as_before(
    party: Event, make_tiers: t.Callable[[str], list[TicketTier]], django_capture_on_commit_callbacks: Capture
) -> None:
    tier = make_tiers("free")[0]
    items = [{"tier_id": str(tier.pk), "tickets": [{"guest_name": OWN}]}]

    token = _request(party, items, django_capture_on_commit_callbacks)

    claims = _claims(token)
    assert "persons_key" not in claims and "persons" not in claims["groups"][0]
    assert _confirm(token, django_capture_on_commit_callbacks).status_code == 200
    assert not TicketDayMember.objects.exists() and not _page_link_emails()


def _assert_nothing_taken(response: t.Any) -> None:
    assert response.status_code == 400, response.content
    assert "start the purchase again" in response.json()["detail"]
    assert not Ticket.objects.exists()
    assert not TicketDayMember.objects.exists()
    assert not DiscountCode.objects.filter(times_used__gt=0).exists()


@pytest.mark.parametrize("lost", ["evicted", "another_cart"])
def test_lost_persons_refuse_before_anything_is_taken(
    party: Event,
    make_tiers: t.Callable[[str], list[TicketTier]],
    django_capture_on_commit_callbacks: Capture,
    lost: str,
) -> None:
    tiers = make_tiers("code")
    token = _request(party, _mixed_cart(tiers), django_capture_on_commit_callbacks, "code")
    claims = _claims(token)
    if lost == "evicted":
        cache.delete(f"day-member-guest-cart:{claims['persons_key']}")
        forged = token
    else:
        one = [{"tier_id": str(tiers[0].pk), "tickets": [_person("Dee Other")]}]
        other = _request(party, one, django_capture_on_commit_callbacks, "code")
        claims["persons_key"] = _claims(other)["persons_key"]
        forged = create_token(claims, signing_key(), jwt.get_unverified_header(token)["alg"])

    _assert_nothing_taken(_confirm(forged, django_capture_on_commit_callbacks))
    # The token was not used up: the same refusal again, not "already used".
    _assert_nothing_taken(_confirm(forged, django_capture_on_commit_callbacks))


def test_link_that_is_over_an_hour_old_takes_nothing(
    party: Event, make_tiers: t.Callable[[str], list[TicketTier]], django_capture_on_commit_callbacks: Capture
) -> None:
    token = _request(party, _mixed_cart(make_tiers("free")), django_capture_on_commit_callbacks)

    with freeze_time(timezone.now() + timedelta(hours=1, seconds=5)):
        response = _confirm(token, django_capture_on_commit_callbacks)

    assert response.status_code == 400, response.content
    assert not Ticket.objects.exists()


def test_refused_confirmation_keeps_the_persons_for_a_retry_and_a_second_click_adds_nothing(
    party: Event, make_tiers: t.Callable[[str], list[TicketTier]], django_capture_on_commit_callbacks: Capture
) -> None:
    tiers = make_tiers("free")
    token = _request(party, _mixed_cart(tiers), django_capture_on_commit_callbacks)
    buyer = RevelUser.objects.get(email=BUYER)
    held = Ticket.objects.bulk_create(
        [Ticket(event=party, user=buyer, tier=tiers[0], status=Ticket.TicketStatus.ACTIVE, guest_name="")]
    )[0]
    day_member_service.set_person(held, "Held Before", _email(BEA))

    refused = _confirm(token, django_capture_on_commit_callbacks)

    assert refused.status_code == 400, refused.content
    body = refused.json()
    assert (body["code"], body["tier_id"], body["index"]) == ("day_member_duplicate", str(tiers[1].pk), 0)
    assert Ticket.objects.count() == 1
    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.CANCELLED)

    assert _confirm(token, django_capture_on_commit_callbacks).status_code == 200
    again = _confirm(token, django_capture_on_commit_callbacks)

    assert again.status_code == 401, again.content  # the token is used up, as for every guest cart
    assert Ticket.objects.exclude(pk=held.pk).count() == 4


def test_limit_reached_before_the_confirmation_is_429(
    party: Event,
    make_tiers: t.Callable[[str], list[TicketTier]],
    django_capture_on_commit_callbacks: Capture,
    settings: t.Any,
) -> None:
    token = _request(party, _mixed_cart(make_tiers("free")), django_capture_on_commit_callbacks)
    settings.DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY = 0

    response = _confirm(token, django_capture_on_commit_callbacks)

    assert response.status_code == 429, response.content
    assert response.json()["code"] == "day_member_limit"
    assert not Ticket.objects.exists()
    settings.DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY = 20
    assert _confirm(token, django_capture_on_commit_callbacks).status_code == 200


@pytest.mark.parametrize("way", ["free", "offline", "door"])
def test_request_answers_the_same_for_an_email_with_held_tickets(
    party: Event,
    make_tiers: t.Callable[[str], list[TicketTier]],
    django_capture_on_commit_callbacks: Capture,
    way: str,
) -> None:
    tiers = make_tiers(way)
    held_buyer = RevelUser.objects.create(username=BUYER, email=BUYER, guest=True)
    own, other, declined = Ticket.objects.bulk_create(
        [
            Ticket(event=party, user=held_buyer, tier=tiers[0], status=Ticket.TicketStatus.ACTIVE, guest_name="")
            for _ in range(3)
        ]
    )
    day_member_service.set_person(other, BEA, _email(BEA))
    row, _changed = day_member_service.set_person(declined, CID, _email(CID))
    day_member_service.erase(row, TicketDayMember.ErasedReason.PERSON)
    assert day_member_service.is_declined(held_buyer.pk, party.pk, _email(CID))
    items = _mixed_cart(tiers)  # an own ticket, and both stored addresses

    held = _checkout(party, items, django_capture_on_commit_callbacks)
    fresh = _checkout(party, items, django_capture_on_commit_callbacks, email="fresh@example.com")

    assert held.status_code == fresh.status_code == 200, held.content
    assert held.json().keys() == fresh.json().keys() and held.json()["message"] == fresh.json()["message"]


@pytest.mark.parametrize("way", ["online", "code"])
def test_online_tier_request_shows_no_stored_person(
    party: Event,
    make_tiers: t.Callable[[str], list[TicketTier]],
    django_capture_on_commit_callbacks: Capture,
    way: str,
) -> None:
    """An ONLINE tier keeps today's limits on held tickets, but stored and declined addresses do not show."""
    tier = make_tiers(way)[0]
    held_buyer = RevelUser.objects.create(username=BUYER, email=BUYER, guest=True)
    other, declined = Ticket.objects.bulk_create(
        [
            Ticket(event=party, user=held_buyer, tier=tier, status=Ticket.TicketStatus.ACTIVE, guest_name="")
            for _ in range(2)
        ]
    )
    day_member_service.set_person(other, BEA, _email(BEA))
    row, _changed = day_member_service.set_person(declined, CID, _email(CID))
    day_member_service.erase(row, TicketDayMember.ErasedReason.PERSON)
    extra = {"discount_code": "FREE100"} if way == "code" else {}

    def _ask(name: str) -> t.Any:
        items = [{"tier_id": str(tier.pk), "tickets": [_person(name)]}]
        return _checkout(party, items, django_capture_on_commit_callbacks, **extra)

    stored = _ask(BEA)
    refused = _ask(CID)

    assert stored.status_code == 200, stored.content
    assert (refused.status_code, refused.json()["code"]) == (429, "day_member_limit")


def test_tickets_stay_in_the_dashboard_of_a_converted_account(
    party: Event, make_tiers: t.Callable[[str], list[TicketTier]], django_capture_on_commit_callbacks: Capture
) -> None:
    token = _request(party, _mixed_cart(make_tiers("free")), django_capture_on_commit_callbacks)
    assert _confirm(token, django_capture_on_commit_callbacks).status_code == 200
    buyer = RevelUser.objects.get(email=BUYER)

    with django_capture_on_commit_callbacks(execute=True):
        assert convert_guest(buyer)
    client = Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(buyer).access_token}")  # type: ignore[attr-defined]
    response = client.get(reverse("api:dashboard_tickets"))

    assert response.status_code == 200, response.content
    persons = [row["day_member"] for row in response.json()["results"] if row["day_member"]]
    assert sorted((p["full_name"], p["email"]) for p in persons) == [(name, _email(name)) for name in PEOPLE]
