"""The input limits of the buyer's note and the typed pronouns of a ticket, and who reads them (#2116, #2117)."""

import typing as t

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from pydantic import ValidationError

from accounts.models import RevelUser
from events import schema
from events.models import Event, Ticket, TicketTier
from mcp_server.tests.conftest import make_token
from oauth.models import OAuthApplication
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)

pytestmark = pytest.mark.django_db

NOTE = "We come late, please keep two chairs."
TYPED = "they/them"


def _ticket(event: Event, user: RevelUser, **kwargs: t.Any) -> Ticket:
    tier = TicketTier.objects.filter(event=event).first() or TicketTier.objects.create(event=event, name="T", price=0)
    return Ticket.objects.create(event=event, tier=tier, user=user, note=NOTE, guest_pronouns=TYPED, **kwargs)


def _get(client: Client, name: str, **kwargs: t.Any) -> t.Any:
    response = client.get(reverse(f"api:{name}", kwargs=kwargs))
    assert response.status_code == 200, response.content
    return response.json()


def test_list_shows_both_and_the_door_route_neither(
    organization_owner_client: Client, event: Event, public_user: RevelUser
) -> None:
    ticket = _ticket(event, public_user)

    (row,) = _get(organization_owner_client, "list_tickets", event_id=event.pk)["results"]
    door = _get(organization_owner_client, "get_ticket", event_id=event.pk, ticket_id=ticket.pk)

    assert (row["note"], row["guest_pronouns"]) == (NOTE, TYPED)
    assert (door["note"], door["guest_pronouns"]) == (None, None)


@pytest.mark.usefixtures("oauth_provider")
def test_app_token_reads_neither(
    event: Event,
    public_user: RevelUser,
    organization_owner_user: RevelUser,
    oauth_app: OAuthApplication,  # noqa: F811
) -> None:
    _ticket(event, public_user)
    organization_owner_user.email_verified = True
    organization_owner_user.save(update_fields=["email_verified"])
    token = make_token(organization_owner_user, oauth_app, resource=[])

    page = _get(Client(HTTP_AUTHORIZATION=f"Bearer {token}"), "list_tickets", event_id=event.pk)

    (row,) = page["results"]
    assert (row["note"], row["guest_pronouns"]) == (None, None)


def test_unconfirmed_guest_shows_the_typed_pronouns_and_not_the_profile(
    organization_owner_client: Client, event: Event, public_user: RevelUser
) -> None:
    RevelUser.objects.filter(pk=public_user.pk).update(guest=True, pronouns="she/her", first_name="Hidden")
    _ticket(event, public_user, unconfirmed_guest=True, guest_name="Typed")

    (row,) = _get(organization_owner_client, "list_tickets", event_id=event.pk)["results"]

    assert row["guest_pronouns"] == TYPED
    assert (row["user"]["known"], row["user"]["pronouns"], row["user"]["first_name"]) == (False, None, None)


def test_list_queries_do_not_grow_with_the_notes(
    organization_owner_client: Client, event: Event, public_user: RevelUser, member_user: RevelUser
) -> None:
    def count() -> int:
        with CaptureQueriesContext(connection) as queries:
            _get(organization_owner_client, "list_tickets", event_id=event.pk)
        return len(queries)

    _ticket(event, public_user)
    one = count()
    for user in (member_user, public_user, member_user):
        _ticket(event, user)

    assert count() == one


def test_buyer_does_not_get_the_fields_in_their_own_ticket() -> None:
    for name in ("UserTicketSchema", "CheckInResponseSchema"):
        assert not {"note", "guest_pronouns"} & getattr(schema, name).model_fields.keys()


def test_checkout_note_is_stripped_and_takes_200_characters() -> None:
    cart = {"items": [{"tier_id": "7b0c3f6e-4a4b-4f0e-9d53-0a4f3f1f7c11", "tickets": [{}]}]}
    guest = {**cart, "email": "guest@example.com"}

    for model, body in ((schema.MultiTierCheckoutPayload, cart), (schema.GuestMultiTierCheckoutPayload, guest)):
        assert model.model_validate({**body, "note": f"  {'😀' * 200}\n"}).note == "😀" * 200
        assert model.model_validate(body).note == ""  # an old client
        with pytest.raises(ValidationError, match="at most 200 characters"):
            model.model_validate({**body, "note": "x" * 201})


def test_guest_pronouns_are_optional_with_the_limit_of_the_profile() -> None:
    guest = {"email": "guest@example.com"}

    assert schema.GuestRSVPRequestSchema.model_validate(guest).pronouns == ""
    assert schema.GuestRSVPRequestSchema.model_validate({**guest, "pronouns": " they/them "}).pronouns == TYPED
    with pytest.raises(ValidationError, match="at most 100 characters"):
        schema.GuestRSVPRequestSchema.model_validate({**guest, "pronouns": "x" * 101})


def test_rsvp_note_keeps_its_limit_of_500() -> None:
    assert schema.RSVPNoteSchema.model_validate({"note": "x" * 500}).note == "x" * 500
