"""A staff RSVP on an event deleted after it was loaded answers 404, and writes nothing (#1824)."""

import pytest
from django.http import Http404

from accounts.models import RevelUser
from events.models import Event, EventRSVP
from events.service import rsvp_admin_service

pytestmark = pytest.mark.django_db


def test_upsert_rsvp_on_a_deleted_event_answers_404(event: Event, nonmember_user: RevelUser) -> None:
    """The caller keeps the stale instance; the event lock finds the row gone."""
    Event.objects.filter(pk=event.pk).delete()

    with pytest.raises(Http404):
        rsvp_admin_service.upsert_rsvp(event, nonmember_user, "no", "")

    assert EventRSVP.objects.count() == 0
