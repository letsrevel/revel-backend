"""No "Event Updated" for drafts; the editor gets no notice of their own change (#1769)."""

import typing as t
from unittest.mock import patch

import pytest

from accounts.models import RevelUser
from events.models import Event, Organization, OrganizationStaff
from events.schema import EventCreateSchema, EventEditSchema
from events.service import event_update_service
from notifications.enums import NotificationType
from notifications.models import Notification

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_user(organization: Organization, member_user: RevelUser) -> RevelUser:
    OrganizationStaff.objects.create(organization=organization, user=member_user)
    return member_user


def _recipients(notification_type: NotificationType) -> set[t.Any]:
    return set(Notification.objects.filter(notification_type=notification_type).values_list("user_id", flat=True))


def test_draft_change_sends_no_event_updated(
    public_event: Event, regular_user: RevelUser, staff_user: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    Event.objects.filter(pk=public_event.pk).update(status=Event.EventStatus.DRAFT)
    public_event.refresh_from_db()
    Notification.objects.all().delete()

    with django_capture_on_commit_callbacks(execute=True):
        public_event.name = "Renamed draft"
        public_event.save()

    assert _recipients(NotificationType.EVENT_UPDATED) == set()


def test_change_without_a_known_editor_notifies_all_staff(
    public_event: Event, regular_user: RevelUser, staff_user: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """A save from the Django admin, a Celery task or a script has no editor: nobody is left out."""
    Notification.objects.all().delete()

    with django_capture_on_commit_callbacks(execute=True):
        public_event.name = "Renamed by a task"
        public_event.save()

    assert _recipients(NotificationType.EVENT_UPDATED) == {regular_user.pk, staff_user.pk}


def test_editor_gets_no_event_updated_but_other_staff_do(
    public_event: Event, regular_user: RevelUser, staff_user: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    Notification.objects.all().delete()

    with django_capture_on_commit_callbacks(execute=True):
        event_update_service.update_event(
            public_event, EventEditSchema.model_validate({"name": "Renamed"}), requested_by=regular_user
        )

    assert _recipients(NotificationType.EVENT_UPDATED) == {staff_user.pk}


def test_publisher_gets_no_new_event_but_other_staff_do(
    public_event: Event, regular_user: RevelUser, staff_user: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    # Publishing a public event needs an org that is at least unlisted (#1882).
    Organization.objects.filter(pk=public_event.organization_id).update(visibility=Organization.Visibility.PUBLIC)
    Event.objects.filter(pk=public_event.pk).update(status=Event.EventStatus.DRAFT)
    public_event.refresh_from_db()
    Notification.objects.all().delete()

    with patch("notifications.tasks.dispatch_notifications_batch.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            event_update_service.update_status(public_event, Event.EventStatus.OPEN, initiated_by=staff_user)

    assert _recipients(NotificationType.EVENT_OPEN) == {regular_user.pk}


def test_creator_of_an_open_event_gets_no_new_event(
    organization: Organization,
    regular_user: RevelUser,
    staff_user: RevelUser,
    public_event: Event,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    # Publishing a public event needs an org that is at least unlisted (#1882).
    Organization.objects.filter(pk=organization.pk).update(visibility=Organization.Visibility.PUBLIC)
    organization.refresh_from_db()
    Notification.objects.all().delete()
    payload = EventCreateSchema.model_validate(
        {
            "name": "Created open",
            "start": public_event.start,
            "status": Event.EventStatus.OPEN,
            "visibility": Event.Visibility.PUBLIC,
            "event_type": Event.EventType.PUBLIC,
        }
    )

    with patch("notifications.tasks.dispatch_notifications_batch.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            event_update_service.create_event(organization, payload, created_by=regular_user)

    assert _recipients(NotificationType.EVENT_OPEN) == {staff_user.pk}
