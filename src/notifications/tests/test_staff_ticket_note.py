"""The buyer's note reaches the staff notification once per purchase (#2116)."""

import typing as t
import uuid
from unittest.mock import MagicMock

import pytest
import stripe
from django.template.loader import render_to_string

from accounts.models import RevelUser
from common.sanitizers import render_markdown
from common.utils import render_plain_text
from events.models import Event, Organization, Payment, Ticket, TicketTier
from events.schema import TicketPurchaseItem
from events.service import ticket_service
from events.service.batch_ticket_service import BatchTicketService
from events.service.stripe_webhooks import StripeEventHandler
from events.tests.test_service.group_ticket_helpers import make_event, make_tier
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.registry import get_template
from notifications.tests.test_template_registry_rendering import _sample_context

pytestmark = pytest.mark.django_db

SESSION_ID = "cs_note"


@pytest.fixture
def note_event(organization: Organization) -> Event:
    """An open event that can sell online."""
    event = make_event(organization)
    event.accept_rsvp_notes = True
    event.save(update_fields=["accept_rsvp_notes"])
    return event


@pytest.fixture
def owner(organization: Organization) -> RevelUser:
    """The organization owner, who gets the staff notification."""
    return organization.owner


def _tier(event: Event, method: TicketTier.PaymentMethod, size: int = 1) -> TicketTier:
    kwargs: dict[str, t.Any] = {"price": 0} if method == TicketTier.PaymentMethod.FREE else {}
    return make_tier(event, method, size=size, **kwargs)


def _buy(
    event: Event, tier: TicketTier, user: RevelUser, count: int, note: str
) -> list[Ticket] | tuple[list[Ticket], t.Any]:
    items = [TicketPurchaseItem(guest_name=f"P{i}") for i in range(count)]
    result = BatchTicketService(event, tier, user, note=note).create_batch(items=items)
    assert not isinstance(result, str)
    return result


def _buy_online(event: Event, tier: TicketTier, user: RevelUser, count: int, note: str) -> list[Ticket]:
    """Reserve online tickets and bind their payments to the session; the webhook is not run."""
    result = _buy(event, tier, user, count, note)
    assert isinstance(result, tuple)
    tickets, reservation_id = result
    Payment.objects.filter(reservation_id=reservation_id).update(stripe_session_id=SESSION_ID)
    return tickets


def _pay(capture: t.Any) -> None:
    session = {"id": SESSION_ID, "payment_status": "paid", "payment_intent": "pi_note"}
    webhook = MagicMock(spec=stripe.Event)
    webhook.__iter__.return_value = iter({"type": "checkout.session.completed", "data": {"object": session}}.items())
    webhook.data = MagicMock(object=session)
    with capture(execute=True):
        StripeEventHandler(webhook).handle_checkout_session_completed(webhook)


def _contexts(notification_type: NotificationType, user: RevelUser) -> list[dict[str, t.Any]]:
    return list(
        Notification.objects.filter(notification_type=notification_type, user=user).values_list("context", flat=True)
    )


def _notes(staff: RevelUser) -> list[str | None]:
    return [c.get("ticket_note") for c in _contexts(NotificationType.STAFF_TICKET_CREATED, staff)]


@pytest.mark.parametrize("method", [TicketTier.PaymentMethod.FREE, TicketTier.PaymentMethod.OFFLINE])
def test_batch_carries_note_once_and_never_to_buyer(
    note_event: Event,
    member_user: RevelUser,
    owner: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
    method: TicketTier.PaymentMethod,
) -> None:
    tier = _tier(note_event, method, size=1)

    with django_capture_on_commit_callbacks(execute=True):
        _buy(note_event, tier, member_user, 2, "Row 1 please")

    assert sorted(_notes(owner), key=str) == [None, "Row 1 please"]
    buyer = _contexts(NotificationType.TICKET_CREATED, member_user)
    assert len(buyer) == 2
    assert not any("ticket_note" in c for c in buyer)


def test_no_note_gives_no_key(
    note_event: Event,
    member_user: RevelUser,
    owner: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    tier = _tier(note_event, TicketTier.PaymentMethod.FREE, size=1)

    with django_capture_on_commit_callbacks(execute=True):
        _buy(note_event, tier, member_user, 2, "")

    contexts = _contexts(NotificationType.STAFF_TICKET_CREATED, owner)
    assert len(contexts) == 2
    assert not any("ticket_note" in c for c in contexts)


def test_group_ticket_and_a_second_one_carry_note_once(
    note_event: Event,
    member_user: RevelUser,
    owner: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    tier = _tier(note_event, TicketTier.PaymentMethod.FREE, size=2)

    with django_capture_on_commit_callbacks(execute=True):
        _buy(note_event, tier, member_user, 4, "Two tables")

    assert sorted(_notes(owner), key=str) == [None, "Two tables"]


def test_newlines_in_note_are_collapsed(
    note_event: Event,
    member_user: RevelUser,
    owner: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    tier = _tier(note_event, TicketTier.PaymentMethod.FREE, size=1)

    with django_capture_on_commit_callbacks(execute=True):
        _buy(note_event, tier, member_user, 1, "Hi\n\n- Status:   paid")

    assert _notes(owner) == ["Hi - Status: paid"]


@pytest.mark.parametrize("size,count", [(1, 2), (2, 4)])
def test_online_purchase_carries_note_once(
    note_event: Event,
    member_user: RevelUser,
    owner: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
    size: int,
    count: int,
) -> None:
    tier = _tier(note_event, TicketTier.PaymentMethod.ONLINE, size=size)
    _buy_online(note_event, tier, member_user, count, "Row 1 please")

    _pay(django_capture_on_commit_callbacks)

    assert sorted(_notes(owner), key=str) == [None, "Row 1 please"]
    assert not any("ticket_note" in c for c in _contexts(NotificationType.TICKET_CREATED, member_user))


def test_online_note_survives_a_cancelled_first_ticket(
    note_event: Event,
    member_user: RevelUser,
    owner: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    tier = _tier(note_event, TicketTier.PaymentMethod.ONLINE, size=1)
    _buy_online(note_event, tier, member_user, 2, "Row 1 please")
    # The webhook takes the payments in pk order: cancel the ticket of the first one.
    first = Payment.objects.filter(stripe_session_id=SESSION_ID).order_by("pk")[0]
    Ticket.objects.filter(pk=first.ticket_id).update(status=Ticket.TicketStatus.CANCELLED)

    _pay(django_capture_on_commit_callbacks)

    assert _notes(owner) == ["Row 1 please"]


def test_online_note_survives_a_first_ticket_that_staff_confirmed(
    note_event: Event,
    member_user: RevelUser,
    owner: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A ticket that is active already sends no notification at the payment, so another one carries the note."""
    tier = _tier(note_event, TicketTier.PaymentMethod.ONLINE, size=1)
    _buy_online(note_event, tier, member_user, 2, "Row 1 please")
    TicketTier.objects.filter(pk=tier.pk).update(payment_method=TicketTier.PaymentMethod.OFFLINE)
    # The webhook takes the payments in pk order: confirm the ticket of the first one.
    first = Payment.objects.filter(stripe_session_id=SESSION_ID).order_by("pk")[0]
    with django_capture_on_commit_callbacks(execute=True):
        ticket_service.confirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=first.ticket_id))

    _pay(django_capture_on_commit_callbacks)

    assert sorted(_notes(owner), key=str) == [None, "Row 1 please"]


def test_online_note_is_not_put_on_a_group_companion(
    note_event: Event,
    member_user: RevelUser,
    owner: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    tier = _tier(note_event, TicketTier.PaymentMethod.ONLINE, size=2)
    tickets = _buy_online(note_event, tier, member_user, 2, "Row 1 please")
    companion = next(tk for tk in tickets if tk.is_group_companion)
    # The webhook takes the payments in pk order: put the companion's payment first.
    Payment.objects.filter(ticket_id=companion.pk).update(id=uuid.UUID(int=1))

    _pay(django_capture_on_commit_callbacks)

    assert _notes(owner) == ["Row 1 please"]


def test_manual_confirmation_does_not_repeat_note(
    note_event: Event,
    member_user: RevelUser,
    owner: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    tier = _tier(note_event, TicketTier.PaymentMethod.OFFLINE, size=1)
    with django_capture_on_commit_callbacks(execute=True):
        result = _buy(note_event, tier, member_user, 1, "Row 1 please")
    assert isinstance(result, list)
    ticket = Ticket.objects.select_related("tier").get(pk=result[0].pk)

    with django_capture_on_commit_callbacks(execute=True):
        ticket_service.confirm_ticket_payment(ticket)

    assert sorted(_notes(owner), key=str) == [None, "Row 1 please"]


TEMPLATES = [
    "in_app/staff_ticket_created.md",
    "telegram/staff_ticket_created.md",
    "email/staff_ticket_created.html",
    "email/staff_ticket_created.txt",
]


def _render(template: str, context: dict[str, t.Any]) -> str:
    name = f"notifications/{template}"
    render = render_plain_text if template.endswith(".txt") else render_to_string
    return render(name, {"context": context})


@pytest.mark.parametrize("template", TEMPLATES)
def test_template_renders_note(template: str) -> None:
    body = _render(template, {"ticket_note": "<b>Row 1</b>"})

    assert "Note:" in body
    if template.endswith(".txt"):
        assert "<b>Row 1</b>" in body  # plain text is not escaped
    else:
        assert "&lt;b&gt;Row 1&lt;/b&gt;" in body
        assert "<b>Row 1" not in body


@pytest.mark.parametrize("template", TEMPLATES)
def test_template_without_note_has_no_note_line(template: str) -> None:
    assert "Note:" not in _render(template, {})


@pytest.mark.parametrize("channel", ["get_in_app_body", "get_telegram_body"])
@pytest.mark.parametrize(
    ("kind", "key"),
    [
        (NotificationType.STAFF_TICKET_CREATED, "ticket_note"),
        (NotificationType.RSVP_CONFIRMATION, "rsvp_note"),
        (NotificationType.RSVP_UPDATED, "rsvp_note"),
    ],
)
def test_note_is_shown_as_typed(member_user: RevelUser, kind: NotificationType, key: str, channel: str) -> None:
    context = {
        **_sample_context(kind),
        "event_id": str(uuid.uuid4()),
        "organization_id": str(uuid.uuid4()),
        "ticket_id": str(uuid.uuid4()),
        "event_start": "2030-01-01T10:00:00+00:00",
        key: "**Row 1** [x](https://example.com)",
    }
    notification = Notification.objects.create(user=member_user, notification_type=kind, context=context)

    html = render_markdown(getattr(get_template(kind), channel)(notification))

    assert "**Row 1** [x](" in html
    assert "<strong>Row 1" not in html and 'href="https://example.com' not in html
