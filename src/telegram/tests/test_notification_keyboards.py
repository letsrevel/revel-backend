"""Tests for the Telegram inline keyboards attached to notifications.

``notifications/tests/test_channels.py`` stubs ``get_notification_keyboard`` out, so
the real builders were never executed. This module calls the real function once per
predicate family and round-trips the callback data the routers parse back.
"""

import typing as t
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from common.models import SiteSettings
from events.models import (
    Event,
    EventInvitationRequest,
    EventRSVP,
    Organization,
    OrganizationMembershipRequest,
    Ticket,
    TicketTier,
)
from notifications.enums import NotificationType
from notifications.models import Notification
from telegram.notification_keyboards import get_notification_keyboard

pytestmark = pytest.mark.django_db


@pytest.fixture
def notified_user(django_user_model: type[RevelUser]) -> RevelUser:
    """The recipient of the notifications built below."""
    return django_user_model.objects.create_user(username="kb@example.com", email="kb@example.com", password="pw")


@pytest.fixture
def kb_organization(notified_user: RevelUser) -> Organization:
    """Organization owning the event/requests below."""
    return Organization.objects.create(name="KB Org", slug="kb-org", owner=notified_user)


@pytest.fixture
def kb_event(kb_organization: Organization) -> Event:
    """A public, ticketed, future event."""
    start = timezone.now() + timedelta(days=7)
    return Event.objects.create(
        organization=kb_organization,
        name="KB Event",
        slug="kb-event",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        status=Event.EventStatus.OPEN,
        max_attendees=10,
        start=start,
        end=start + timedelta(hours=2),
        requires_ticket=True,
    )


def _notify(user: RevelUser, notification_type: NotificationType, context: dict[str, t.Any]) -> Notification:
    """Create a notification without going through context validation."""
    return Notification.objects.create(user=user, notification_type=notification_type, context=context)


def _callback_data(markup: t.Any) -> list[str | None]:
    """Flatten a markup's buttons into their callback_data values."""
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def _urls(markup: t.Any) -> list[str | None]:
    """Flatten a markup's buttons into their url values."""
    return [button.url for row in markup.inline_keyboard for button in row]


# --- Event notifications with eligibility ---


@pytest.mark.parametrize(
    "notification_type",
    [
        NotificationType.EVENT_OPEN,
        NotificationType.EVENT_UPDATED,
        NotificationType.EVENT_REMINDER,
        NotificationType.INVITATION_RECEIVED,
        NotificationType.WAITLIST_SPOT_AVAILABLE,
    ],
)
def test_event_notifications_get_an_eligibility_keyboard(
    notified_user: RevelUser, kb_event: Event, notification_type: NotificationType
) -> None:
    """Event-scoped types run the real eligibility check and return a keyboard."""
    notification = _notify(notified_user, notification_type, {"event_id": str(kb_event.pk)})

    markup = get_notification_keyboard(notification)

    assert markup is not None
    assert markup.inline_keyboard


def test_event_notification_without_event_id_has_no_keyboard(notified_user: RevelUser) -> None:
    """A missing event_id short-circuits before hitting the database."""
    notification = _notify(notified_user, NotificationType.EVENT_OPEN, {"event_name": "No id"})

    assert get_notification_keyboard(notification) is None


# --- People who already have a place ---

ELIGIBILITY_TYPES = [
    NotificationType.EVENT_OPEN,
    NotificationType.EVENT_UPDATED,
    NotificationType.EVENT_REMINDER,
    NotificationType.INVITATION_RECEIVED,
    NotificationType.WAITLIST_SPOT_AVAILABLE,
]

_RSVP_KINDS = {"yes": EventRSVP.RsvpStatus.YES, "maybe": EventRSVP.RsvpStatus.MAYBE, "no": EventRSVP.RsvpStatus.NO}
_TICKET_KINDS = {
    "active": Ticket.TicketStatus.ACTIVE,
    "pending": Ticket.TicketStatus.PENDING,
    "cancelled": Ticket.TicketStatus.CANCELLED,
}


@pytest.fixture
def guest(django_user_model: type[RevelUser]) -> RevelUser:
    """A recipient who does not own the organization: owners skip the capacity and access gates."""
    return django_user_model.objects.create_user(username="guest@example.com", email="guest@example.com")


def _set_mode(event: Event, *, requires_ticket: bool, max_attendees: int) -> None:
    """Switch the event between RSVP and ticket mode, with an open waitlist."""
    event.requires_ticket = requires_ticket
    event.waitlist_open = True
    event.max_attendees = max_attendees
    event.save()
    TicketTier.objects.filter(event=event).update(sales_paused=False)


def _respond(event: Event, user: RevelUser, kind: str) -> None:
    """Give the user an RSVP or a ticket of the given kind (``none`` gives nothing)."""
    if kind in _RSVP_KINDS:
        EventRSVP.objects.create(event=event, user=user, status=_RSVP_KINDS[kind])
    elif kind in _TICKET_KINDS:
        tier = TicketTier.objects.filter(event=event).first() or TicketTier.objects.create(event=event, name="GA")
        Ticket.objects.create(event=event, user=user, tier=tier, guest_name="Guest", status=_TICKET_KINDS[kind])


def _fill(event: Event) -> None:
    """Let somebody else take the only place."""
    other = RevelUser.objects.create_user(username="other@example.com", email="other@example.com", password="pw")
    _respond(event, other, "active" if event.requires_ticket else "yes")


def _buttons(user: RevelUser, event: Event, notification_type: NotificationType) -> list[tuple[t.Any, ...]]:
    """Every button of the notification's keyboard as (text, callback_data, web app URL)."""
    markup = get_notification_keyboard(_notify(user, notification_type, {"event_id": str(event.pk)}))
    assert markup is not None
    return [
        (button.text, button.callback_data, button.web_app.url if button.web_app else None)
        for row in markup.inline_keyboard
        for button in row
    ]


def _details(event: Event) -> tuple[str, None, str]:
    return ("🎉 Event details", None, f"{SiteSettings.get_solo().frontend_base_url}/events/{event.pk}")


def _cancel_rsvp(event: Event) -> list[tuple[str, str, None]]:
    return [("❌ Not Going", f"rsvp:{event.pk}:no", None), ("🤔 Maybe", f"rsvp:{event.pk}:maybe", None)]


@pytest.mark.parametrize("notification_type", ELIGIBILITY_TYPES)
@pytest.mark.parametrize(("kind", "requires_ticket"), [("yes", False), ("active", True), ("pending", True)])
def test_full_event_offers_no_waitlist_to_a_person_with_a_place(
    guest: RevelUser, kb_event: Event, notification_type: NotificationType, kind: str, requires_ticket: bool
) -> None:
    """The person's own place fills the event: they must not be offered the waitlist."""
    _set_mode(kb_event, requires_ticket=requires_ticket, max_attendees=1)
    _respond(kb_event, guest, kind)

    expected: list[tuple[t.Any, ...]] = [_details(kb_event)]
    if kind == "yes":
        expected += _cancel_rsvp(kb_event)
    assert _buttons(guest, kb_event, notification_type) == expected


def test_yes_rsvp_on_an_event_with_free_places_can_be_cancelled(guest: RevelUser, kb_event: Event) -> None:
    """No "Going" button for somebody who already said yes."""
    _set_mode(kb_event, requires_ticket=False, max_attendees=10)
    _respond(kb_event, guest, "yes")

    buttons = _buttons(guest, kb_event, NotificationType.EVENT_REMINDER)

    assert buttons == [_details(kb_event), *_cancel_rsvp(kb_event)]


@pytest.mark.parametrize("kinds", [("yes",), ("yes", "active")])
def test_place_on_a_ticketed_event_gets_details_only(guest: RevelUser, kb_event: Event, kinds: tuple[str, ...]) -> None:
    """A YES RSVP on a ticketed event has no RSVP actions."""
    _set_mode(kb_event, requires_ticket=True, max_attendees=10)
    for kind in kinds:
        _respond(kb_event, guest, kind)

    assert _buttons(guest, kb_event, NotificationType.EVENT_REMINDER) == [_details(kb_event)]


def test_ticket_on_an_rsvp_event_wins_over_the_yes_rsvp(guest: RevelUser, kb_event: Event) -> None:
    """A ticket holder gets no RSVP actions, whatever the event mode."""
    _set_mode(kb_event, requires_ticket=False, max_attendees=10)
    _respond(kb_event, guest, "yes")
    _respond(kb_event, guest, "active")

    assert _buttons(guest, kb_event, NotificationType.EVENT_REMINDER) == [_details(kb_event)]


@pytest.mark.parametrize(
    ("event_type", "callback_prefix"),
    [
        (Event.EventType.PRIVATE, "request_invitation"),
        (Event.EventType.MEMBERS_ONLY, "become_member"),
    ],
)
@pytest.mark.parametrize("kind", ["none", "yes", "active", "pending"])
def test_gated_event_asks_only_a_person_without_a_place(
    guest: RevelUser,
    kb_event: Event,
    event_type: Event.EventType,
    callback_prefix: str,
    kind: str,
) -> None:
    """A person with a place is not asked to request an invitation or to join."""
    kb_event.event_type = event_type
    kb_event.accept_invitation_requests = True
    _set_mode(kb_event, requires_ticket=kind != "yes", max_attendees=10)
    Organization.objects.filter(pk=kb_event.organization_id).update(
        visibility=Organization.Visibility.PUBLIC, accept_membership_requests=True
    )
    _respond(kb_event, guest, kind)

    callbacks = [button[1] for button in _buttons(guest, kb_event, NotificationType.EVENT_UPDATED)]

    assert any(c and c.startswith(f"{callback_prefix}:") for c in callbacks) is (kind == "none")


@pytest.mark.parametrize(
    ("kind", "requires_ticket"),
    [("none", False), ("maybe", False), ("no", False), ("none", True), ("cancelled", True)],
)
def test_full_event_still_offers_the_waitlist_without_a_place(
    guest: RevelUser, kb_event: Event, kind: str, requires_ticket: bool
) -> None:
    """MAYBE, NO and a cancelled ticket hold no place."""
    _set_mode(kb_event, requires_ticket=requires_ticket, max_attendees=1)
    _fill(kb_event)
    _respond(kb_event, guest, kind)

    assert _buttons(guest, kb_event, NotificationType.EVENT_REMINDER) == [
        _details(kb_event),
        ("⌛ Join Waitlist", f"join_waitlist:{kb_event.pk}", None),
    ]


@pytest.mark.parametrize(("kind", "requires_ticket", "queries"), [("active", True, 2), ("yes", False, 3)])
def test_keyboard_query_count_for_a_person_with_a_place(
    guest: RevelUser,
    kb_event: Event,
    django_assert_num_queries: t.Any,
    kind: str,
    requires_ticket: bool,
    queries: int,
) -> None:
    """The event and the ticket lookup, plus the RSVP lookup without a ticket: no eligibility check."""
    _set_mode(kb_event, requires_ticket=requires_ticket, max_attendees=1)
    _respond(kb_event, guest, kind)
    notification = _notify(guest, NotificationType.EVENT_REMINDER, {"event_id": str(kb_event.pk)})
    SiteSettings.get_solo()  # warm the solo cache

    with django_assert_num_queries(queries):
        get_notification_keyboard(notification)


# --- Organizer action notifications ---


def test_invitation_request_keyboard_round_trips_callback_data(notified_user: RevelUser, kb_event: Event) -> None:
    """Accept/Reject buttons carry the callback data the invitation router parses."""
    request = EventInvitationRequest.objects.create(event=kb_event, user=notified_user)
    notification = _notify(
        notified_user,
        NotificationType.INVITATION_REQUEST_CREATED,
        {"request_id": str(request.pk), "event_name": kb_event.name},
    )

    markup = get_notification_keyboard(notification)

    assert markup is not None
    assert _callback_data(markup) == [
        f"invitation_request_accept:{request.pk}",
        f"invitation_request_reject:{request.pk}",
    ]


def test_membership_request_keyboard_links_to_the_members_admin(
    notified_user: RevelUser, kb_organization: Organization
) -> None:
    """The membership request keyboard is a single deep link to the members admin."""
    request = OrganizationMembershipRequest.objects.create(organization=kb_organization, user=notified_user)
    notification = _notify(
        notified_user,
        NotificationType.MEMBERSHIP_REQUEST_CREATED,
        {"request_id": str(request.pk), "organization_name": kb_organization.name},
    )

    markup = get_notification_keyboard(notification)

    assert markup is not None
    base_url = SiteSettings.get_solo().frontend_base_url
    assert _urls(markup) == [f"{base_url}/org/{kb_organization.slug}/admin/members"]


def test_whitelist_request_keyboard_round_trips_callback_data(notified_user: RevelUser) -> None:
    """Approve/Reject buttons carry the callback data the whitelist router parses."""
    request_id = "6f1a3f6e-0f0a-4a0e-9c5f-9b2d0f1a3f6e"
    notification = _notify(
        notified_user,
        NotificationType.WHITELIST_REQUEST_CREATED,
        {"request_id": request_id, "organization_name": "KB Org"},
    )

    markup = get_notification_keyboard(notification)

    assert markup is not None
    assert _callback_data(markup) == [
        f"whitelist_request_approve:{request_id}",
        f"whitelist_request_reject:{request_id}",
    ]


def test_organizer_action_without_request_id_has_no_keyboard(notified_user: RevelUser) -> None:
    """A missing request_id short-circuits before hitting the database."""
    notification = _notify(notified_user, NotificationType.MEMBERSHIP_REQUEST_CREATED, {"organization_name": "KB Org"})

    assert get_notification_keyboard(notification) is None


# --- Simple event link notifications ---


@pytest.mark.parametrize(
    "notification_type",
    [
        NotificationType.TICKET_CREATED,
        NotificationType.STAFF_TICKET_CREATED,
        NotificationType.STAFF_TICKET_CANCELLED,
        NotificationType.STAFF_TICKET_REFUNDED,
    ],
)
def test_ticket_notification_gets_a_simple_event_link(
    notified_user: RevelUser, kb_event: Event, notification_type: NotificationType
) -> None:
    """Ticket/RSVP types (holder and staff) get a single "View Event" link."""
    notification = _notify(notified_user, notification_type, {"event_id": str(kb_event.pk)})

    markup = get_notification_keyboard(notification)

    assert markup is not None
    base_url = SiteSettings.get_solo().frontend_base_url
    assert _urls(markup) == [f"{base_url}/events/{kb_event.pk}"]


def test_ticket_notification_without_event_id_has_no_keyboard(notified_user: RevelUser) -> None:
    """A missing event_id short-circuits before hitting the database."""
    notification = _notify(notified_user, NotificationType.RSVP_CONFIRMATION, {"event_name": "No id"})

    assert get_notification_keyboard(notification) is None


# --- Membership notifications ---


def test_membership_notification_gets_an_organization_link(
    notified_user: RevelUser, kb_organization: Organization
) -> None:
    """Membership types get a single "View Organization" link."""
    notification = _notify(
        notified_user,
        NotificationType.MEMBERSHIP_GRANTED,
        {"organization_id": str(kb_organization.pk)},
    )

    markup = get_notification_keyboard(notification)

    assert markup is not None
    base_url = SiteSettings.get_solo().frontend_base_url
    assert _urls(markup) == [f"{base_url}/org/{kb_organization.slug}"]


def test_membership_notification_without_organization_id_has_no_keyboard(notified_user: RevelUser) -> None:
    """A missing organization_id short-circuits before hitting the database."""
    notification = _notify(notified_user, NotificationType.MEMBERSHIP_REMOVED, {"organization_name": "KB Org"})

    assert get_notification_keyboard(notification) is None


# --- Types with no keyboard at all ---


@pytest.mark.parametrize(
    "notification_type",
    [NotificationType.SYSTEM_ANNOUNCEMENT, NotificationType.ACCOUNT_BANNED],
)
def test_unmapped_notification_types_have_no_keyboard(
    notified_user: RevelUser, notification_type: NotificationType
) -> None:
    """Types outside every predicate family fall through to None."""
    notification = _notify(notified_user, notification_type, {"message": "hi"})

    assert get_notification_keyboard(notification) is None
