"""Admin pages for day memberships for other people (#2072)."""

import typing as t
from uuid import uuid4

import pytest
from django.conf import settings
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    DayMemberNoticeConfirmation,
    Event,
    Organization,
    Ticket,
    TicketDayMember,
    TicketTier,
)

pytestmark = pytest.mark.django_db

PERSON_NAME = "Priyanka Person"
PERSON_EMAIL = "priyanka.person@example.com"
DECLINED_HASH = "declinedhash0123456789"


@pytest.fixture(autouse=True)
def no_manifest_storage(settings: t.Any) -> None:
    """Admin pages load static files, and tests have no collectstatic manifest."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def tier(event: Event) -> TicketTier:
    return TicketTier.objects.create(event=event, name="Day Tier", price=0)


@pytest.fixture
def day_member(event: Event, tier: TicketTier, member_user: RevelUser) -> TicketDayMember:
    ticket = Ticket.objects.create(event=event, tier=tier, user=member_user, guest_name="")
    return TicketDayMember.objects.create(
        ticket=ticket,
        full_name=PERSON_NAME,
        email=PERSON_EMAIL,
        code=uuid4(),
        declined_email_hashes=[DECLINED_HASH],
    )


def _confirmation(organization: Organization, tier: TicketTier | None) -> DayMemberNoticeConfirmation:
    return DayMemberNoticeConfirmation.objects.create(
        organization=organization,
        tier=tier,
        tier_name="Confirmed Tier",
        user_email="staff.who.confirmed@example.com",
        version="2026-12",
        confirmed_at=timezone.now(),
    )


def _url(obj: object, view: str) -> str:
    meta = obj._meta  # type: ignore[attr-defined]
    args = [] if view in ("changelist", "add") else [obj.pk]  # type: ignore[attr-defined]
    return reverse(f"admin:{meta.app_label}_{meta.model_name}_{view}", args=args)


@pytest.mark.parametrize("view", ["changelist", "change"])
def test_day_member_pages_never_show_the_person(admin_client: Client, day_member: TicketDayMember, view: str) -> None:
    response = admin_client.get(_url(day_member, view))

    assert response.status_code == 200
    content = response.content.decode()
    assert str(day_member.ticket_id) in content
    for secret in (PERSON_NAME, PERSON_EMAIL, str(day_member.code), DECLINED_HASH):
        assert secret not in content


def test_confirmation_pages_show_the_evidence(
    admin_client: Client, organization: Organization, tier: TicketTier
) -> None:
    confirmation = _confirmation(organization, tier)

    response = admin_client.get(_url(confirmation, "changelist"), {"version__exact": "2026-12"})

    content = response.content.decode()
    for value in (organization.name, "Confirmed Tier", "2026-12", "staff.who.confirmed@example.com"):
        assert value in content
    assert admin_client.get(_url(confirmation, "change")).status_code == 200


def test_pages_cannot_add_change_or_delete(
    admin_client: Client, day_member: TicketDayMember, organization: Organization, tier: TicketTier
) -> None:
    for obj in (day_member, _confirmation(organization, tier)):
        assert admin_client.get(_url(obj, "add")).status_code == 403
        assert admin_client.post(_url(obj, "change"), {}).status_code == 403
        assert admin_client.post(_url(obj, "delete"), {"post": "yes"}).status_code == 403
        assert "delete_selected" not in admin_client.get(_url(obj, "changelist")).content.decode()
        assert type(obj).objects.filter(pk=obj.pk).exists()


def test_sidebar_links_both_pages() -> None:
    navigation = t.cast(dict[str, t.Any], settings.UNFOLD["SIDEBAR"])["navigation"]
    links = {str(item["link"]) for group in navigation for item in group["items"]}

    assert reverse("admin:events_ticketdaymember_changelist") in links
    assert reverse("admin:events_daymembernoticeconfirmation_changelist") in links


def test_admin_deletes_a_ticket_with_a_person(admin_client: Client, day_member: TicketDayMember) -> None:
    response = admin_client.post(_url(day_member.ticket, "delete"), {"post": "yes"})

    assert response.status_code == 302
    assert not TicketDayMember.objects.filter(pk=day_member.pk).exists()


def test_admin_deletes_a_tier_with_a_confirmation(
    admin_client: Client, organization: Organization, tier: TicketTier
) -> None:
    confirmation = _confirmation(organization, tier)

    response = admin_client.post(_url(tier, "delete"), {"post": "yes"})

    assert response.status_code == 302
    assert not TicketTier.objects.filter(pk=tier.pk).exists()
    confirmation.refresh_from_db()
    assert confirmation.tier is None


def test_admin_deletes_an_organization_with_both(
    admin_client: Client, organization: Organization, tier: TicketTier, day_member: TicketDayMember
) -> None:
    confirmation = _confirmation(organization, tier)
    # An organization with issued tickets is refused by design (#1797). A PENDING one still cascades to the row.
    Ticket.objects.filter(pk=day_member.ticket_id).update(status=Ticket.TicketStatus.PENDING)

    response = admin_client.post(_url(organization, "delete"), {"post": "yes"})

    assert response.status_code == 302
    assert not TicketDayMember.objects.filter(pk=day_member.pk).exists()
    assert not DayMemberNoticeConfirmation.objects.filter(pk=confirmation.pk).exists()
