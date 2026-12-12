"""Guest RSVP answers 404, not 500, when the event is deleted before the eligibility read (#1864)."""

import typing as t
from unittest.mock import patch

import jwt
import pytest
from django.conf import settings
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.token_blacklist.models import BlacklistedToken

from accounts.models import RevelUser
from events.models import Event, EventRSVP
from events.service import guest as guest_service

pytestmark = pytest.mark.django_db


def test_guest_rsvp_request_for_a_deleted_event_raises_404(guest_event: Event) -> None:
    """The route loaded the event; it is gone when the manager reads it. No email goes out."""
    Event.objects.filter(pk=guest_event.pk).delete()

    with patch("events.tasks.send_guest_rsvp_confirmation") as send:
        with pytest.raises(Http404):
            guest_service.handle_guest_rsvp(guest_event, EventRSVP.RsvpStatus.YES, "late@example.com", "Late", "Guest")

    send.delay.assert_not_called()
    assert EventRSVP.objects.count() == 0


def test_guest_rsvp_confirmation_for_an_event_deleted_after_the_load_answers_404(
    guest_event: Event, existing_guest_user: RevelUser
) -> None:
    """The event is deleted after the confirm step loaded it. No RSVP, and the token stays valid."""
    token = guest_service.create_guest_rsvp_token(existing_guest_user, guest_event.id, "yes")
    real_get_object_or_404 = get_object_or_404

    def load_then_delete(klass: t.Any, *args: t.Any, **kwargs: t.Any) -> t.Any:
        obj = real_get_object_or_404(klass, *args, **kwargs)
        if klass is Event:
            Event.objects.filter(pk=guest_event.pk).delete()
        return obj

    with patch.object(guest_service, "get_object_or_404", side_effect=load_then_delete):
        response = Client().post(
            reverse("api:confirm_guest_action"), data={"token": token}, content_type="application/json"
        )

    assert response.status_code == 404
    assert "detail" in response.json()
    assert EventRSVP.objects.count() == 0
    jti = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.JWT_ALGORITHM], audience=settings.JWT_AUDIENCE)[
        "jti"
    ]
    assert not BlacklistedToken.objects.filter(token__jti=jti).exists()
