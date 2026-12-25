"""A BANNED member and a blacklisted person get the same answer on every way into an organization."""

import typing as t
from decimal import Decimal

import pytest
from django.test.client import Client
from django.urls import reverse
from ninja.errors import HttpError

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import (
    Blacklist,
    EventInvitation,
    EventRSVP,
    EventSeries,
    EventToken,
    EventWaitList,
    HeldSeriesPass,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationStaff,
    OrganizationToken,
    SeriesPass,
    SeriesPassTierLink,
    Ticket,
    TicketTier,
    WhitelistRequest,
)
from events.service.guest import claim_invitation_link
from events.service.series_pass_purchase import SeriesPassPurchaseService
from events.tests.access_helpers import (
    call,
    cart,
    client_for,
    give_ticket,
    make_event,
    make_free_tier,
    set_member_status,
)

pytestmark = pytest.mark.django_db

Shut = t.Callable[[RevelUser], None]


@pytest.fixture
def tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.get(organization=organization, name="General membership")


@pytest.fixture(params=["member_page", "blacklist"])
def shut_out(request: pytest.FixtureRequest, organization: Organization, organization_owner_user: RevelUser) -> Shut:
    """Shut a person out through the member page (status only, no entry) or a blacklist entry."""

    def by_member_page(user: RevelUser) -> None:
        OrganizationMember.objects.get_or_create(organization=organization, user=user)
        set_member_status(organization_owner_user, organization, user, "banned")
        assert not Blacklist.objects.filter(organization=organization).exists()

    def by_blacklist(user: RevelUser) -> None:
        Blacklist.objects.create(organization=organization, user=user, created_by=organization_owner_user)

    return by_member_page if request.param == "member_page" else by_blacklist


def _assert_blacklisted(response: t.Any) -> None:
    assert response.status_code == 400, response.content
    assert response.json()["reason_code"] == "blacklisted"
    assert response.json()["next_step"] is None


def test_ticket_holder_reads_the_event_but_buys_no_more(
    organization: Organization, nonmember_user: RevelUser, shut_out: Shut
) -> None:
    event = make_event(organization, requires_ticket=True, max_tickets_per_user=None)
    ticket_tier = make_free_tier(event)
    give_ticket(ticket_tier, nonmember_user)
    client = client_for(nonmember_user)
    shut_out(nonmember_user)

    assert call(client, "GET", "get_event", event_id=event.pk).status_code == 200
    _assert_blacklisted(call(client, "POST", "multi_tier_checkout", cart(ticket_tier), event_id=event.pk))
    assert Ticket.objects.filter(event=event, user=nonmember_user).count() == 1


def test_ticket_holder_cannot_rsvp(organization: Organization, nonmember_user: RevelUser, shut_out: Shut) -> None:
    event = make_event(organization)
    give_ticket(make_free_tier(event), nonmember_user)
    shut_out(nonmember_user)

    _assert_blacklisted(call(client_for(nonmember_user), "POST", "rsvp_event", event_id=event.pk, answer="yes"))
    assert not EventRSVP.objects.filter(event=event).exists()


def test_ticket_holder_cannot_join_the_waitlist(
    organization: Organization, nonmember_user: RevelUser, member_user: RevelUser, shut_out: Shut
) -> None:
    event = make_event(organization, max_attendees=1, waitlist_open=True)
    EventRSVP.objects.create(event=event, user=member_user, status=EventRSVP.RsvpStatus.YES)
    give_ticket(make_free_tier(event), nonmember_user)
    shut_out(nonmember_user)

    _assert_blacklisted(call(client_for(nonmember_user), "POST", "join_waitlist", event_id=event.pk))
    assert not EventWaitList.objects.filter(event=event).exists()


@pytest.fixture
def season_pass(organization: Organization) -> SeriesPass:
    series = EventSeries.objects.create(organization=organization, name="Season", slug="season")
    series_pass = SeriesPass.objects.create(
        event_series=series,
        name="Pass",
        price=Decimal("0"),
        pro_rata_discount=Decimal("0"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
    )
    for _ in range(2):
        event = make_event(organization, requires_ticket=True, event_series=series)
        SeriesPassTierLink.objects.create(series_pass=series_pass, event=event, tier=make_free_tier(event))
    return series_pass


def test_pass_is_not_found(season_pass: SeriesPass, nonmember_user: RevelUser, shut_out: Shut) -> None:
    shut_out(nonmember_user)

    response = call(client_for(nonmember_user), "POST", "checkout_series_pass", pass_id=season_pass.pk)

    assert response.status_code == 404
    assert not HeldSeriesPass.objects.exists()


def test_pass_purchase_service_refuses(season_pass: SeriesPass, nonmember_user: RevelUser, shut_out: Shut) -> None:
    """The service has its own check for callers that do not run the route's visibility check."""
    shut_out(nonmember_user)

    with pytest.raises(HttpError) as exc_info:
        SeriesPassPurchaseService(season_pass, nonmember_user).purchase()

    assert exc_info.value.status_code == 403
    assert not HeldSeriesPass.objects.exists()


def test_event_link_is_refused_and_keeps_its_use(
    organization: Organization, organization_owner_user: RevelUser, nonmember_user: RevelUser, shut_out: Shut
) -> None:
    event = make_event(organization, visibility="private", event_type="private")
    token = EventToken.objects.create(event=event, issuer=organization_owner_user, grants_invitation=True, max_uses=1)
    shut_out(nonmember_user)

    response = call(client_for(nonmember_user), "POST", "event_claim_invitation", token=token.pk)

    assert response.status_code == 400
    assert response.json()["message"] == "The token is invalid or expired."
    token.refresh_from_db()
    assert token.uses == 0
    assert not EventInvitation.objects.exists()


def test_guest_event_link_is_refused_and_keeps_its_use(
    organization: Organization, organization_owner_user: RevelUser, revel_user_factory: RevelUserFactory
) -> None:
    event = make_event(organization, event_type="private", can_attend_without_login=True)
    token = EventToken.objects.create(event=event, issuer=organization_owner_user, grants_invitation=True, max_uses=1)
    Blacklist.objects.create(organization=organization, email="g@example.com", created_by=organization_owner_user)

    response = call(
        Client(HTTP_X_EVENT_TOKEN=token.pk),
        "POST",
        "guest_rsvp",
        {"email": "g@example.com", "first_name": "G", "last_name": "H"},
        event_id=event.pk,
        answer="yes",
    )

    _assert_blacklisted(response)
    # The refused request rolls back whatever it wrote, so check the claim step on its own too.
    guest = revel_user_factory(email="g@example.com", guest=True)
    claim_invitation_link(guest, event, token)
    token.refresh_from_db()
    assert token.uses == 0
    assert not EventInvitation.objects.exists()


@pytest.mark.parametrize("staff_link", [False, True])
def test_organization_link_is_refused_and_keeps_its_use(
    organization: Organization,
    organization_owner_user: RevelUser,
    nonmember_user: RevelUser,
    tier: MembershipTier,
    shut_out: Shut,
    staff_link: bool,
) -> None:
    token = OrganizationToken.objects.create(
        organization=organization,
        issuer=organization_owner_user,
        grants_membership=True,
        grants_staff_status=staff_link,
        membership_tier=tier,
    )
    shut_out(nonmember_user)

    response = call(client_for(nonmember_user), "POST", "organization_claim_invitation", token=token.pk)

    assert response.status_code == 400
    assert "message" in response.json()
    token.refresh_from_db()
    assert token.uses == 0
    assert not OrganizationStaff.objects.filter(user=nonmember_user).exists()


@pytest.fixture
def name_match(organization: Organization, organization_owner_user: RevelUser, nonmember_user: RevelUser) -> Blacklist:
    """A blacklist entry with only a name, the same name as ``nonmember_user``."""
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save(update_fields=["visibility", "accept_membership_requests"])
    nonmember_user.first_name, nonmember_user.last_name = "Zebulon", "Quackenbush"
    nonmember_user.save()
    return Blacklist.objects.create(
        organization=organization, first_name="Zebulon", last_name="Quackenbush", created_by=organization_owner_user
    )


def test_open_link_gives_the_same_name_check_as_the_application(
    organization: Organization,
    organization_owner_user: RevelUser,
    nonmember_user: RevelUser,
    tier: MembershipTier,
    name_match: Blacklist,
) -> None:
    token = OrganizationToken.objects.create(
        organization=organization, issuer=organization_owner_user, grants_membership=True, membership_tier=tier
    )
    client = client_for(nonmember_user)

    def claim() -> t.Any:
        return call(client, "POST", "organization_claim_invitation", token=token.pk)

    def assert_same_as_application() -> None:
        link = claim()
        application = client.get(reverse("api:get_join_eligibility", kwargs={"slug": organization.slug}))
        assert (link.status_code, application.status_code) == (400, 200)
        assert link.json()["allowed"] is False
        for key in ("reason_code", "next_step"):
            assert link.json()[key] == application.json()[key]
        token.refresh_from_db()
        assert token.uses == 0
        assert not OrganizationMember.objects.filter(user=nonmember_user).exists()

    assert_same_as_application()

    request_response = call(client, "POST", "create_whitelist_request", {"message": "Hi"}, slug=organization.slug)
    assert request_response.status_code == 201
    assert claim().json()["next_step"] == "wait_for_whitelist_approval"
    assert_same_as_application()

    WhitelistRequest.objects.update(status=WhitelistRequest.Status.REJECTED)
    assert_same_as_application()

    WhitelistRequest.objects.update(status=WhitelistRequest.Status.APPROVED)
    assert claim().status_code == 200
    assert OrganizationMember.objects.get(user=nonmember_user).status == OrganizationMember.MembershipStatus.ACTIVE


@pytest.mark.parametrize("kind", ["personal", "staff"])
def test_personal_and_staff_links_have_no_name_check(
    organization: Organization,
    organization_owner_user: RevelUser,
    nonmember_user: RevelUser,
    tier: MembershipTier,
    name_match: Blacklist,
    kind: str,
) -> None:
    extra: dict[str, t.Any] = {"invitee": nonmember_user} if kind == "personal" else {"grants_staff_status": True}
    token = OrganizationToken.objects.create(
        organization=organization, issuer=organization_owner_user, grants_membership=True, membership_tier=tier, **extra
    )

    response = call(client_for(nonmember_user), "POST", "organization_claim_invitation", token=token.pk)

    assert response.status_code == 200, response.content
    assert OrganizationMember.objects.filter(user=nonmember_user).exists()
