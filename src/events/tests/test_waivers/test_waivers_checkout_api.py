"""API tests for the invitation waivers on ticket checkout (``api:multi_tier_checkout``).

Checkout runs the full eligibility check before it builds the cart. So four waivers reach it:
``waives_questionnaire``, ``waives_membership_required`` and ``waives_apply_deadline``. The tests
run over the tier payment methods (free, online, offline, at the door) and one seated tier.
Not waived, by design: event capacity, the RSVP deadline (RSVP events only) and the tier-level member rules.
``waives_purchase`` has no reader (#1961): one strict xfail test states the intended behaviour.
Stripe is never called: online checkout only reserves the tickets and returns a ``reservation_id``.
"""

import datetime as dt
import typing as t
from decimal import Decimal

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import (
    Event,
    Organization,
    Ticket,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
)
from events.service.event_manager.enums import ReasonCode
from events.tests.cart_helpers import to_cart

from .conftest import (
    WaiverScenario,
    WaiverScenarioFactory,
    invite,
    make_event,
)

pytestmark = pytest.mark.django_db

TierKind = t.Literal["free", "online", "offline", "at_the_door", "seated"]
TIER_KINDS: tuple[TierKind, ...] = ("free", "online", "offline", "at_the_door", "seated")

#: Waivers that a ticket checkout honours. ``waives_apply_deadline`` still meets the questionnaire gate.
CHECKOUT_WAIVERS: tuple[str, ...] = ("waives_questionnaire", "waives_membership_required", "waives_apply_deadline")

#: What a successful checkout with a tier kind creates.
EXPECTED_STATUS: dict[str, Ticket.TicketStatus] = {
    "free": Ticket.TicketStatus.ACTIVE,
    "seated": Ticket.TicketStatus.ACTIVE,
    "offline": Ticket.TicketStatus.PENDING,
    "at_the_door": Ticket.TicketStatus.ACTIVE,
}


def _client_for(user: RevelUser) -> Client:
    """A Django test client that sends a JWT for ``user``."""
    client = Client()
    client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {RefreshToken.for_user(user).access_token}"  # type: ignore[attr-defined]
    return client


def _connect_stripe(organization: Organization) -> None:
    """Mark the organization as Stripe-connected, so online tiers can be sold."""
    organization.stripe_account_id = "acct_test123"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.save()


def _configure_tier(event: Event, kind: TierKind) -> TicketTier:
    """Turn the default tier of ``event`` into a tier of ``kind`` (a seated tier gets a venue with six seats)."""
    tier = event.ticket_tiers.get()
    methods = {
        "free": TicketTier.PaymentMethod.FREE,
        "seated": TicketTier.PaymentMethod.FREE,
        "online": TicketTier.PaymentMethod.ONLINE,
        "offline": TicketTier.PaymentMethod.OFFLINE,
        "at_the_door": TicketTier.PaymentMethod.AT_THE_DOOR,
    }
    tier.payment_method = methods[kind]
    tier.price = Decimal("0") if kind in ("free", "seated") else Decimal("25.00")
    if kind == "seated":
        venue = Venue.objects.create(organization=event.organization, name="Hall")
        sector = VenueSector.objects.create(venue=venue, name="Stalls")
        for i in range(1, 4):
            VenueSeat.objects.create(sector=sector, label=f"A{i}", row_label="A", number=str(i), adjacency_index=i - 1)
        event.venue = venue
        event.save(update_fields=["venue"])
        tier.venue = venue
        tier.sector = sector
        tier.seat_assignment_mode = TicketTier.SeatAssignmentMode.USER_CHOICE
    tier.save()
    return tier


def _checkout(user: RevelUser, event: Event, tier: TicketTier) -> t.Any:
    """POST a one-ticket cart for ``tier`` as ``user`` (a seated tier gets a seat)."""
    ticket: dict[str, t.Any] = {"guest_name": "Guest"}
    if tier.seat_assignment_mode == TicketTier.SeatAssignmentMode.USER_CHOICE:
        ticket["seat_id"] = str(VenueSeat.objects.filter(sector=tier.sector).order_by("label").first().id)  # type: ignore[union-attr]
    url = reverse("api:multi_tier_checkout", kwargs={"event_id": event.pk})
    return _client_for(user).post(url, data=to_cart(tier, tickets=[ticket]), content_type="application/json")


def _assert_checkout_ok(response: t.Any, event: Event, user: RevelUser, kind: TierKind) -> None:
    """Assert a successful checkout of ``kind``: tickets with the right status, or an online reservation."""
    assert response.status_code == 200, response.content
    body = response.json()
    if kind == "online":
        assert body["requires_payment"] is True
        assert body["reservation_id"]
        assert body["checkout_url"] is None
    else:
        assert body["requires_payment"] is False
        ticket = Ticket.objects.get(event=event, user=user)
        assert ticket.status == EXPECTED_STATUS[kind]


def _assert_refused(response: t.Any, event: Event, user: RevelUser, reason: str, *, invited: bool = False) -> None:
    """Assert the checkout was refused and created no ticket.

    A members-only event is hidden from a non-member who has no invitation, so it answers 404.
    Every other blocking rule answers 400 with its reason code.
    """
    if reason == ReasonCode.MEMBERS_ONLY and not invited:
        assert response.status_code == 404, response.content
    else:
        assert response.status_code == 400, response.content
        assert response.json()["reason_code"] == reason
    assert not Ticket.objects.filter(event=event, user=user).exists()


def _build(
    waiver_scenario: WaiverScenarioFactory, organization: Organization, waiver: str, kind: TierKind
) -> tuple[WaiverScenario, TicketTier]:
    """Build the ticket scenario of ``waiver`` and configure its tier as ``kind``."""
    _connect_stripe(organization)
    scenario = waiver_scenario(waiver, kind="ticket")
    return scenario, _configure_tier(scenario.event, kind)


def _honoured(waiver: str) -> dict[str, bool]:
    """Waiver flags for a successful checkout.

    ``waives_apply_deadline`` only lifts the deadline. The user must still pass the questionnaire gate,
    so the success path also sets ``waives_questionnaire``.
    """
    return {waiver: True, "waives_questionnaire": True}


@pytest.mark.parametrize("kind", TIER_KINDS)
@pytest.mark.parametrize("waiver", CHECKOUT_WAIVERS)
def test_checkout_honours_waiver_for_each_tier_kind(
    waiver_scenario: WaiverScenarioFactory, organization: Organization, waiver: str, kind: TierKind
) -> None:
    """An invitation with the waiver lets the user buy from every kind of tier."""
    scenario, tier = _build(waiver_scenario, organization, waiver, kind)
    invite(scenario.event, scenario.user, **_honoured(waiver))

    response = _checkout(scenario.user, scenario.event, tier)

    _assert_checkout_ok(response, scenario.event, scenario.user, kind)


@pytest.mark.parametrize("waiver", CHECKOUT_WAIVERS)
def test_checkout_refused_without_waiver(
    waiver_scenario: WaiverScenarioFactory, organization: Organization, waiver: str
) -> None:
    """Without an invitation the blocking rule refuses checkout with its reason code, and no ticket exists."""
    scenario, tier = _build(waiver_scenario, organization, waiver, "free")

    response = _checkout(scenario.user, scenario.event, tier)

    _assert_refused(response, scenario.event, scenario.user, scenario.reason_code)


@pytest.mark.parametrize("waiver", CHECKOUT_WAIVERS)
def test_checkout_refused_when_waiver_is_false(
    waiver_scenario: WaiverScenarioFactory, organization: Organization, waiver: str
) -> None:
    """An invitation with the waiver set to False does not lift the rule."""
    scenario, tier = _build(waiver_scenario, organization, waiver, "free")
    invite(scenario.event, scenario.user, **{waiver: False})

    response = _checkout(scenario.user, scenario.event, tier)

    _assert_refused(response, scenario.event, scenario.user, scenario.reason_code, invited=True)


def test_apply_deadline_waiver_alone_still_requires_the_questionnaire(
    waiver_scenario: WaiverScenarioFactory, organization: Organization
) -> None:
    """With only waives_apply_deadline, checkout is refused because the questionnaire is still missing."""
    scenario, tier = _build(waiver_scenario, organization, "waives_apply_deadline", "free")
    invite(scenario.event, scenario.user, waives_apply_deadline=True)

    response = _checkout(scenario.user, scenario.event, tier)

    assert scenario.honoured_reason_code is not None
    _assert_refused(response, scenario.event, scenario.user, scenario.honoured_reason_code)


def test_overrides_max_attendees_does_not_lift_ticket_capacity(
    waiver_scenario: WaiverScenarioFactory, organization: Organization
) -> None:
    """By design, overrides_max_attendees is for RSVPs only: a full ticket event refuses checkout anyway.

    See ``BatchTicketService.assert_event_capacity`` (batch_ticket_service/capacity.py) and the
    ``Event.max_attendees`` docs: ticket checkout has no override bypass.
    """
    scenario, tier = _build(waiver_scenario, organization, "overrides_max_attendees", "free")
    invite(scenario.event, scenario.user, overrides_max_attendees=True)

    response = _checkout(scenario.user, scenario.event, tier)

    assert response.status_code == 429, response.content
    assert not Ticket.objects.filter(event=scenario.event, user=scenario.user).exists()


def test_rsvp_deadline_waiver_has_no_effect_on_ticket_checkout(
    organization: Organization, revel_user_factory: RevelUserFactory
) -> None:
    """The RSVP deadline never applies to a ticket event: a user without any invitation can buy after it."""
    event = make_event(organization, "Past rsvp deadline", "ticket", rsvp_before=timezone.now() - dt.timedelta(hours=1))
    tier = _configure_tier(event, "free")
    user = revel_user_factory()

    response = _checkout(user, event, tier)

    _assert_checkout_ok(response, event, user, "free")


@pytest.fixture
def members_only_ticket_event(organization: Organization) -> Event:
    """A members-only ticket event with a free default tier."""
    return make_event(
        organization,
        "Members ticket event",
        "ticket",
        event_type=Event.EventType.MEMBERS_ONLY,
        visibility=Event.Visibility.MEMBERS_ONLY,
    )


@pytest.fixture
def invitee(revel_user_factory: RevelUserFactory, members_only_ticket_event: Event) -> RevelUser:
    """A non-member with an invitation that waives the membership requirement."""
    user = revel_user_factory()
    invite(members_only_ticket_event, user, waives_membership_required=True)
    return user


def _extra_tier(event: Event, name: str, **fields: t.Any) -> TicketTier:
    """Create a free tier on sale."""
    return TicketTier.objects.create(
        event=event, name=name, price=Decimal("0"), payment_method=TicketTier.PaymentMethod.FREE, **fields
    )


def test_membership_waiver_does_not_unlock_members_purchasable_tier(
    members_only_ticket_event: Event, invitee: RevelUser
) -> None:
    """By design the waiver opens the event only: a tier with purchasable_by=MEMBERS stays closed (403)."""
    tier = _extra_tier(members_only_ticket_event, "Members", purchasable_by=TicketTier.PurchasableBy.MEMBERS)

    response = _checkout(invitee, members_only_ticket_event, tier)

    assert response.status_code == 403, response.content
    assert not Ticket.objects.filter(event=members_only_ticket_event, user=invitee).exists()


def test_membership_waiver_does_not_unlock_members_only_visible_tier(
    members_only_ticket_event: Event, invitee: RevelUser
) -> None:
    """By design a MEMBERS_ONLY-visibility tier stays hidden from the waived invitee (404 on checkout)."""
    tier = _extra_tier(members_only_ticket_event, "Hidden", visibility=TicketTier.Visibility.MEMBERS_ONLY)

    response = _checkout(invitee, members_only_ticket_event, tier)

    assert response.status_code == 404, response.content
    assert not Ticket.objects.filter(event=members_only_ticket_event, user=invitee).exists()


def test_membership_waiver_allows_public_tier(members_only_ticket_event: Event, invitee: RevelUser) -> None:
    """The waived invitee can buy a tier that is open to the public."""
    tier = _configure_tier(members_only_ticket_event, "free")

    response = _checkout(invitee, members_only_ticket_event, tier)

    _assert_checkout_ok(response, members_only_ticket_event, invitee, "free")


def test_membership_waiver_allows_invitation_linked_tier(members_only_ticket_event: Event, invitee: RevelUser) -> None:
    """The waived invitee buys an invitation-linked tier when the invitation lists that tier."""
    tier = _extra_tier(
        members_only_ticket_event,
        "Invited",
        purchasable_by=TicketTier.PurchasableBy.INVITED,
        restrict_purchase_to_linked_invitations=True,
    )
    invitation = members_only_ticket_event.invitations.get(user=invitee)
    invitation.tiers.add(tier)

    response = _checkout(invitee, members_only_ticket_event, tier)

    _assert_checkout_ok(response, members_only_ticket_event, invitee, "free")


def test_membership_waiver_refused_for_tier_not_linked_to_invitation(
    members_only_ticket_event: Event, invitee: RevelUser
) -> None:
    """An invitation that does not list the linked-only tier cannot buy it (403)."""
    tier = _extra_tier(
        members_only_ticket_event,
        "Invited",
        purchasable_by=TicketTier.PurchasableBy.INVITED,
        restrict_purchase_to_linked_invitations=True,
    )

    response = _checkout(invitee, members_only_ticket_event, tier)

    assert response.status_code == 403, response.content
    assert not Ticket.objects.filter(event=members_only_ticket_event, user=invitee).exists()


@pytest.mark.xfail(strict=True, reason="#1961: waives_purchase has no reader yet")
def test_waives_purchase_gives_a_complimentary_ticket(
    organization: Organization, revel_user_factory: RevelUserFactory
) -> None:
    """Intended: an invitee with waives_purchase gets an ACTIVE ticket on an online paid tier, with no payment."""
    _connect_stripe(organization)
    event = make_event(organization, "Comp event", "ticket")
    tier = _configure_tier(event, "online")
    user = revel_user_factory()
    invite(event, user, waives_purchase=True)

    response = _checkout(user, event, tier)

    assert response.status_code == 200, response.content
    assert response.json()["requires_payment"] is False
    assert Ticket.objects.get(event=event, user=user).status == Ticket.TicketStatus.ACTIVE
