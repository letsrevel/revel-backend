"""An RSVP decides on the state of the locked event row, not on the event that was loaded before."""

import datetime as dt

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Event, EventRSVP, Organization, OrganizationStaff
from events.service.event_manager.enums import Reasons
from events.service.event_manager.manager import EventManager
from events.service.event_manager.types import UserIsIneligibleError

pytestmark = pytest.mark.django_db

_REASONS = {"cancelled": Reasons.EVENT_IS_NOT_OPEN, "finished": Reasons.EVENT_HAS_FINISHED}


def _actor(role: str, organization: Organization, factory: RevelUserFactory) -> RevelUser:
    if role == "owner":
        return organization.owner
    user = factory()
    if role == "staff":
        OrganizationStaff.objects.create(organization=organization, user=user)
    return user


def _stale_manager(event: Event, user: RevelUser, state: str) -> EventManager:
    """Load the event while it runs, then stop it behind the back of the manager."""
    event.status = Event.EventStatus.OPEN
    event.visibility = Event.Visibility.PUBLIC
    event.start = timezone.now() + dt.timedelta(days=1)
    event.end = event.start + dt.timedelta(hours=2)
    event.requires_ticket = False
    event.save()
    manager = EventManager(user, Event.objects.get(pk=event.pk))
    now = timezone.now()
    change = (
        {"status": Event.EventStatus.CANCELLED}
        if state == "cancelled"
        else {"start": now - dt.timedelta(hours=3), "end": now - dt.timedelta(minutes=1)}
    )
    Event.objects.filter(pk=event.pk).update(**change)
    return manager


@pytest.mark.parametrize("state", ["cancelled", "finished"])
@pytest.mark.parametrize("role", ["owner", "staff", "person"])
def test_a_yes_is_refused_after_the_event_stopped(
    event: Event, organization: Organization, revel_user_factory: RevelUserFactory, role: str, state: str
) -> None:
    """A cancel or a finish that came after the load counts."""
    actor = _actor(role, organization, revel_user_factory)
    manager = _stale_manager(event, actor, state)

    with pytest.raises(UserIsIneligibleError) as refused:
        manager.rsvp(EventRSVP.RsvpStatus.YES)

    assert refused.value.eligibility.reason_code == _REASONS[state].code
    assert not EventRSVP.objects.filter(event=event, user=actor).exists()


@pytest.mark.parametrize("state", ["cancelled", "finished"])
@pytest.mark.parametrize("role", ["owner", "staff"])
def test_owner_and_staff_can_say_no_after_the_event_stopped(
    event: Event, organization: Organization, revel_user_factory: RevelUserFactory, role: str, state: str
) -> None:
    """A no takes no place."""
    actor = _actor(role, organization, revel_user_factory)

    _stale_manager(event, actor, state).rsvp(EventRSVP.RsvpStatus.NO)

    assert EventRSVP.objects.get(event=event, user=actor).status == EventRSVP.RsvpStatus.NO
