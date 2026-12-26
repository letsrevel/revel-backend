"""Phone numbers in the staff views of ticket and series-pass holders need ``manage_members``.

Every case makes the real call twice: as staff who may open the view, without and with ``manage_members``.
"""

import typing as t
from decimal import Decimal

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import (
    Event,
    EventSeries,
    HeldSeriesPass,
    OrganizationMember,
    OrganizationStaff,
    PermissionMap,
    PermissionsSchema,
    SeriesPass,
    Ticket,
    TicketTier,
    VenueSeat,
)

pytestmark = pytest.mark.django_db

PHONE = "+436601234567"
Status = HeldSeriesPass.HeldSeriesPassStatus


@pytest.fixture
def holder(event: Event, member_user: RevelUser) -> RevelUser:
    """A member of the organization (so a known holder) with a phone number and a picture."""
    member_user.phone_number = PHONE
    member_user.first_name = "Robin"
    member_user.profile_picture = "protected/profile-pictures/robin/pic.png"
    member_user.save(update_fields=["phone_number", "first_name", "profile_picture"])
    OrganizationMember.objects.create(organization=event.organization, user=member_user)
    return member_user


@pytest.fixture(params=[False, True], ids=["without_manage_members", "with_manage_members"])
def expected_phone(request: pytest.FixtureRequest, staff_member: OrganizationStaff) -> str | None:
    """Give the staff member the permissions of the views, and return the phone number they must see."""
    permissions = PermissionMap(manage_tickets=True, edit_event_series=True, manage_members=request.param)
    staff_member.permissions = PermissionsSchema(default=permissions).model_dump(mode="json")
    staff_member.save(update_fields=["permissions"])
    return PHONE if request.param else None


def _assert_user(user: dict[str, t.Any], holder: RevelUser, phone: str | None) -> None:
    """Only the phone number depends on the permission; the rest of the profile stays."""
    assert user["phone_number"] == phone
    assert user["email"] == holder.email
    assert user["first_name"] == "Robin"
    assert user["profile_picture_url"]


def _seated_ticket(event: Event, holder: RevelUser, seat: VenueSeat) -> Ticket:
    tier = TicketTier.objects.create(event=event, name="Stalls", price=Decimal("25.00"))
    return Ticket.objects.create(
        event=event,
        tier=tier,
        user=holder,
        guest_name="Robin",
        status=Ticket.TicketStatus.ACTIVE,
        seat=seat,
        sector=seat.sector,
    )


def _held_pass(event_series: EventSeries, holder: RevelUser, status: Status) -> HeldSeriesPass:
    series_pass = SeriesPass.objects.create(
        event_series=event_series,
        name="Season",
        price=Decimal("20.00"),
        pro_rata_discount=Decimal("0.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.OFFLINE,
    )
    return HeldSeriesPass.objects.create(series_pass=series_pass, user=holder, status=status, price_paid=20)


def test_ticket_list_and_single_ticket(
    organization_staff_client: Client,
    event: Event,
    event_ticket_tier: TicketTier,
    holder: RevelUser,
    expected_phone: str | None,
) -> None:
    ticket = Ticket.objects.create(
        event=event, tier=event_ticket_tier, user=holder, guest_name="Robin", status=Ticket.TicketStatus.ACTIVE
    )
    listed = organization_staff_client.get(reverse("api:list_tickets", args=[event.pk]))
    single = organization_staff_client.get(reverse("api:get_ticket", args=[event.pk, ticket.pk]))
    assert listed.status_code == single.status_code == 200, (listed.content, single.content)
    _assert_user(listed.json()["results"][0]["user"], holder, expected_phone)
    _assert_user(single.json()["user"], holder, expected_phone)


def test_event_override_does_not_grant_the_phone(
    organization_staff_client: Client,
    event: Event,
    event_ticket_tier: TicketTier,
    holder: RevelUser,
    staff_member: OrganizationStaff,
) -> None:
    """``manage_members`` is a permission of the organization, so a per-event override does not count."""
    staff_member.permissions = PermissionsSchema(
        default=PermissionMap(), event_overrides={event.id: PermissionMap(manage_members=True)}
    ).model_dump(mode="json")
    staff_member.save(update_fields=["permissions"])
    Ticket.objects.create(
        event=event, tier=event_ticket_tier, user=holder, guest_name="Robin", status=Ticket.TicketStatus.ACTIVE
    )
    listed = organization_staff_client.get(reverse("api:list_tickets", args=[event.pk]))
    _assert_user(listed.json()["results"][0]["user"], holder, None)


def test_box_office_sell(
    organization_staff_client: Client,
    seated_event: tuple[Event, list[VenueSeat]],
    holder: RevelUser,
    expected_phone: str | None,
) -> None:
    event, seats = seated_event
    tier = TicketTier.objects.create(event=event, name="Stalls", price=Decimal("25.00"))
    response = organization_staff_client.post(
        reverse("api:event_seating_sell", args=[event.pk]),
        data={
            "seat_id": str(seats[0].id),
            "tier_id": str(tier.id),
            "payment_method": "free",
            "user_id": str(holder.id),
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    _assert_user(response.json()["user"], holder, expected_phone)


def test_box_office_reseat(
    organization_staff_client: Client,
    seated_event: tuple[Event, list[VenueSeat]],
    holder: RevelUser,
    expected_phone: str | None,
) -> None:
    event, seats = seated_event
    ticket = _seated_ticket(event, holder, seats[0])
    response = organization_staff_client.post(
        reverse("api:event_seating_reseat", args=[event.pk]),
        data={"ticket_id": str(ticket.id), "target_seat_id": str(seats[1].id)},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    _assert_user(response.json()["user"], holder, expected_phone)


def test_series_pass_holders_list(
    organization_staff_client: Client, event_series: EventSeries, holder: RevelUser, expected_phone: str | None
) -> None:
    held_pass = _held_pass(event_series, holder, Status.ACTIVE)
    response = organization_staff_client.get(
        reverse("api:list_series_pass_holders", args=[event_series.pk, held_pass.series_pass_id])
    )
    assert response.status_code == 200, response.content
    _assert_user(response.json()["results"][0]["user"], holder, expected_phone)


@pytest.mark.parametrize(
    ("route", "status"),
    [("api:confirm_series_pass_payment", Status.PENDING), ("api:cancel_series_pass", Status.ACTIVE)],
)
def test_series_pass_confirm_and_cancel(
    organization_staff_client: Client,
    event: Event,
    event_series: EventSeries,
    event_ticket_tier: TicketTier,
    holder: RevelUser,
    expected_phone: str | None,
    route: str,
    status: Status,
) -> None:
    held_pass = _held_pass(event_series, holder, status)
    Ticket.objects.create(
        event=event,
        tier=event_ticket_tier,
        user=holder,
        held_pass=held_pass,
        guest_name="Robin",
        status=Ticket.TicketStatus.PENDING,
    )
    response = organization_staff_client.post(
        reverse(route, args=[event_series.pk, held_pass.pk]), data={}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    _assert_user(response.json()["user"], holder, expected_phone)
