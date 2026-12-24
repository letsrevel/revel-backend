"""A members-only series pass gives a new ticket only to a holder who is an ACTIVE member at that moment."""

import typing as t
from decimal import Decimal

import pytest

from accounts.models import RevelUser
from events.models import (
    Event,
    EventSeries,
    HeldSeriesPass,
    Organization,
    OrganizationMember,
    OrganizationStaff,
    SeriesPass,
    Ticket,
    TicketTier,
)
from events.tasks.series_pass import reconcile_series_pass_tickets
from events.tests.access_helpers import call, client_for, make_event, make_free_tier, set_member_status
from events.tests.test_series_pass.covered_events import cover

pytestmark = pytest.mark.django_db


def _make_pass(
    event_series: EventSeries,
    purchasable_by: TicketTier.PurchasableBy = TicketTier.PurchasableBy.MEMBERS,
    payment_method: TicketTier.PaymentMethod = TicketTier.PaymentMethod.FREE,
) -> SeriesPass:
    """A pass covering two upcoming events (a purchase needs at least two)."""
    series_pass = SeriesPass.objects.create(
        event_series=event_series,
        name="Members Season",
        price=Decimal("0.00") if payment_method == TicketTier.PaymentMethod.FREE else Decimal("20.00"),
        pro_rata_discount=Decimal("0.00"),
        currency="EUR",
        payment_method=payment_method,
        purchasable_by=purchasable_by,
    )
    for i in range(2):
        cover(series_pass, f"initial-{i}", days=i + 1)
    return series_pass


def _buy(series_pass: SeriesPass, user: RevelUser) -> HeldSeriesPass:
    response = call(client_for(user), "POST", "checkout_series_pass", pass_id=series_pass.pk)
    assert response.status_code == 200, response.content
    return HeldSeriesPass.objects.get(series_pass=series_pass, user=user)


def _link_new_event(series_pass: SeriesPass, capture: t.Any) -> Event:
    """Add an event to the pass on the organizer's route and run the extension dispatched on commit."""
    series = series_pass.event_series
    event = make_event(series.organization, event_series=series, requires_ticket=True)
    tier = make_free_tier(event)
    with capture(execute=True):
        response = call(
            client_for(series.organization.owner),
            "POST",
            "add_series_pass_tier_links",
            [{"event_id": str(event.pk), "tier_id": str(tier.pk)}],
            series_id=series.pk,
            pass_id=series_pass.pk,
        )
    assert response.status_code == 200, response.content
    return event


def _statuses(held_pass: HeldSeriesPass) -> list[str]:
    return list(Ticket.objects.filter(held_pass=held_pass).values_list("status", flat=True))


def _has_ticket(held_pass: HeldSeriesPass, event: Event) -> bool:
    return Ticket.objects.filter(held_pass=held_pass, event=event).exists()


@pytest.fixture
def member(organization: Organization, member_user: RevelUser) -> OrganizationMember:
    return OrganizationMember.objects.create(organization=organization, user=member_user)


def _stop_membership(organization: Organization, user: RevelUser, change: str) -> None:
    if change == "removed":
        response = call(
            client_for(organization.owner),
            "DELETE",
            "remove_organization_member",
            slug=organization.slug,
            user_id=user.pk,
        )
        assert response.status_code in (200, 204), response.content
        assert not OrganizationMember.objects.filter(organization=organization, user=user).exists()
    else:
        set_member_status(organization.owner, organization, user, change)


@pytest.mark.parametrize("change", ["paused", "cancelled", "banned", "removed"])
def test_former_member_gets_no_ticket_for_a_new_event(
    change: str,
    organization: Organization,
    event_series: EventSeries,
    member: OrganizationMember,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    series_pass = _make_pass(event_series)
    held_pass = _buy(series_pass, member.user)
    _stop_membership(organization, member.user, change)

    event = _link_new_event(series_pass, django_capture_on_commit_callbacks)

    assert not _has_ticket(held_pass, event)
    assert _statuses(held_pass) == [Ticket.TicketStatus.ACTIVE] * 2


def test_banned_member_with_a_public_pass_gets_no_ticket_for_a_new_event(
    organization: Organization,
    event_series: EventSeries,
    member: OrganizationMember,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    series_pass = _make_pass(event_series, purchasable_by=TicketTier.PurchasableBy.PUBLIC)
    held_pass = _buy(series_pass, member.user)
    set_member_status(organization.owner, organization, member.user, "banned")

    event = _link_new_event(series_pass, django_capture_on_commit_callbacks)

    assert not _has_ticket(held_pass, event)
    assert reconcile_series_pass_tickets() == 0
    assert _statuses(held_pass) == [Ticket.TicketStatus.ACTIVE] * 2


def test_active_member_gets_the_ticket(
    event_series: EventSeries, member: OrganizationMember, django_capture_on_commit_callbacks: t.Any
) -> None:
    series_pass = _make_pass(event_series)
    held_pass = _buy(series_pass, member.user)

    event = _link_new_event(series_pass, django_capture_on_commit_callbacks)

    assert _has_ticket(held_pass, event)


@pytest.mark.parametrize("change", ["paused", "cancelled"])
def test_sweep_gives_the_ticket_once_the_member_is_active_again(
    change: str,
    organization: Organization,
    event_series: EventSeries,
    member: OrganizationMember,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    series_pass = _make_pass(event_series)
    held_pass = _buy(series_pass, member.user)
    set_member_status(organization.owner, organization, member.user, change)
    event = _link_new_event(series_pass, django_capture_on_commit_callbacks)
    assert not _has_ticket(held_pass, event)

    set_member_status(organization.owner, organization, member.user, "active")

    assert reconcile_series_pass_tickets() == 1
    assert _has_ticket(held_pass, event)


def test_sweep_skips_a_former_member(
    organization: Organization, event_series: EventSeries, member: OrganizationMember
) -> None:
    series_pass = _make_pass(event_series)
    held_pass = _buy(series_pass, member.user)
    set_member_status(organization.owner, organization, member.user, "cancelled")
    event, _ = cover(series_pass, "undispatched", days=5)  # a link with no extension run

    assert reconcile_series_pass_tickets() == 0
    assert not _has_ticket(held_pass, event)


def test_staff_who_is_not_a_member_gets_the_ticket(
    organization: Organization,
    event_series: EventSeries,
    organization_staff_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    OrganizationStaff.objects.create(organization=organization, user=organization_staff_user)
    series_pass = _make_pass(event_series)
    held_pass = _buy(series_pass, organization_staff_user)

    event = _link_new_event(series_pass, django_capture_on_commit_callbacks)

    assert _has_ticket(held_pass, event)


def test_former_member_with_a_public_pass_gets_the_ticket(
    organization: Organization,
    event_series: EventSeries,
    member: OrganizationMember,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    series_pass = _make_pass(event_series, purchasable_by=TicketTier.PurchasableBy.PUBLIC)
    held_pass = _buy(series_pass, member.user)
    set_member_status(organization.owner, organization, member.user, "cancelled")

    event = _link_new_event(series_pass, django_capture_on_commit_callbacks)

    assert _has_ticket(held_pass, event)


def test_offline_confirmation_backfills_nothing_for_a_former_member(
    organization: Organization,
    event_series: EventSeries,
    member: OrganizationMember,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    series_pass = _make_pass(event_series, payment_method=TicketTier.PaymentMethod.OFFLINE)
    held_pass = _buy(series_pass, member.user)
    assert held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.PENDING
    event = _link_new_event(series_pass, django_capture_on_commit_callbacks)
    set_member_status(organization.owner, organization, member.user, "cancelled")

    response = call(
        client_for(organization.owner),
        "POST",
        "confirm_series_pass_payment",
        series_id=event_series.pk,
        held_pass_id=held_pass.pk,
    )

    assert response.status_code == 200, response.content
    held_pass.refresh_from_db()
    assert held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
    assert _statuses(held_pass) == [Ticket.TicketStatus.ACTIVE] * 2
    assert not _has_ticket(held_pass, event)
