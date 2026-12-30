"""Django admin: a rename of a ticket clears the typed pronouns (#2117), as the rename in the app does."""

import pytest
from django.contrib.admin.sites import site
from django.test import RequestFactory

from accounts.models import RevelUser
from events.admin.base import TicketInline
from events.models import Event, Organization, Ticket, TicketTier
from events.tests.test_service.group_ticket_helpers import make_event, make_tier

pytestmark = pytest.mark.django_db

RENAMES = pytest.mark.parametrize(("name", "kept"), [("Bo", ""), ("ana  ROSSI", "they/them")])


@pytest.fixture
def ticket(organization: Organization, member_user: RevelUser) -> Ticket:
    event = make_event(organization)
    tier = make_tier(event, TicketTier.PaymentMethod.FREE, price=0, size=1)
    return Ticket.objects.create(
        event=event, tier=tier, user=member_user, guest_name="Ana Rossi", guest_pronouns="they/them", note="Hi"
    )


@pytest.fixture
def request_(rf: RequestFactory, django_user_model: type[RevelUser]) -> object:
    request = rf.post("/")
    request.user = django_user_model.objects.create_superuser(username="root", email="root@example.com", password="x")
    return request


@RENAMES
def test_ticket_page(ticket: Ticket, request_: object, name: str, kept: str) -> None:
    admin = site._registry[Ticket]
    form = admin.get_form(request_, ticket, change=True)(instance=ticket)  # type: ignore[arg-type]
    ticket.guest_name = name

    admin.save_model(request_, ticket, form, change=True)  # type: ignore[arg-type]

    ticket.refresh_from_db()
    assert (ticket.guest_name, ticket.guest_pronouns, ticket.note) == (name, kept, "Hi")


@RENAMES
def test_ticket_row_of_the_event_page(ticket: Ticket, request_: object, name: str, kept: str) -> None:
    inline = TicketInline(Event, site)
    formset = inline.get_formset(request_, ticket.event)(instance=ticket.event)  # type: ignore[arg-type]
    (form,) = formset.forms
    assert "guest_name" in form.fields and not {"note", "guest_pronouns"} & form.fields.keys()
    form.instance.guest_name = name
    form.save = lambda commit=True: form.instance
    form.save_m2m = lambda: None

    formset.save_existing(form, form.instance)

    ticket.refresh_from_db()
    assert (ticket.guest_name, ticket.guest_pronouns, ticket.note) == (name, kept, "Hi")
