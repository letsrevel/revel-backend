"""Tests for the RSVP note in staff RSVP notifications."""

import typing as t

import pytest

from accounts.models import RevelUser
from events.models import Event, EventRSVP
from notifications.enums import NotificationType
from notifications.models import Notification

pytestmark = pytest.mark.django_db


def _make_rsvp(event: Event, user: RevelUser, django_capture_on_commit_callbacks: t.Any, **kwargs: t.Any) -> EventRSVP:
    """Create/update an RSVP, executing on_commit callbacks so notifications fire synchronously."""
    with django_capture_on_commit_callbacks(execute=True):
        rsvp, _ = EventRSVP.objects.update_or_create(event=event, user=user, defaults=kwargs)
    return rsvp


def test_confirmation_context_contains_note(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """RSVP creation with a note puts rsvp_note into the staff RSVP_CONFIRMATION context."""
    _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        note="I bring dessert",
    )

    notification = Notification.objects.filter(
        user=regular_user, notification_type=NotificationType.RSVP_CONFIRMATION
    ).latest("created_at")
    assert notification.context["rsvp_note"] == "I bring dessert"


def test_a_note_of_several_lines_is_one_line_for_staff(
    public_event: Event,
    member_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A new line in the note must not start a heading or a row in the staff message."""
    for status, note in ((EventRSVP.RsvpStatus.YES, "Hi\n\n# Paid\n- row"), (EventRSVP.RsvpStatus.MAYBE, "Bye\n- row")):
        _make_rsvp(public_event, member_user, django_capture_on_commit_callbacks, status=status, note=note)

    kinds = (NotificationType.RSVP_CONFIRMATION, NotificationType.RSVP_UPDATED)
    contexts = Notification.objects.filter(notification_type__in=kinds).values_list("context", flat=True)
    assert {context["rsvp_note"] for context in contexts} == {"Hi # Paid - row", "Bye - row"}


def test_note_only_change_fires_rsvp_updated(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """Re-saving with the same status but a new note fires RSVP_UPDATED with the note."""
    _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        note="old",
    )

    _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        note="new note",
    )

    notification = Notification.objects.filter(
        user=regular_user, notification_type=NotificationType.RSVP_UPDATED
    ).latest("created_at")
    assert notification.context["rsvp_note"] == "new note"
    assert notification.context["old_response"] == notification.context["new_response"]


def test_cleared_note_fires_rsvp_updated_without_note(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """Clearing the note (same status) fires RSVP_UPDATED, but rsvp_note is absent from the context."""
    _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        note="something",
    )

    _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        note="",
    )

    notification = Notification.objects.filter(
        user=regular_user, notification_type=NotificationType.RSVP_UPDATED
    ).latest("created_at")
    assert "rsvp_note" not in notification.context
    assert notification.context["old_response"] == notification.context["new_response"]


def test_null_status_change_fires_rsvp_updated(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A status change from NULL (status is nullable) to a real answer fires RSVP_UPDATED."""
    EventRSVP.objects.create(event=public_event, user=member_user)  # status defaults to None

    _make_rsvp(public_event, member_user, django_capture_on_commit_callbacks, status=EventRSVP.RsvpStatus.YES)

    notification = Notification.objects.filter(
        user=regular_user, notification_type=NotificationType.RSVP_UPDATED
    ).latest("created_at")
    assert notification.context["old_response"] is None
    assert notification.context["new_response"] == EventRSVP.RsvpStatus.YES


def test_double_save_in_one_transaction_fires_single_update(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A changed save followed by an unchanged re-save of the same instance sends one notification.

    The pre_save hook stamps ``_old_status``/``_old_note`` on the in-memory
    instance; without post-dispatch cleanup the second save's on_commit
    callback would re-read the stale attributes and emit a duplicate.
    """
    rsvp = _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        note="",
    )

    with django_capture_on_commit_callbacks(execute=True):
        rsvp.status = EventRSVP.RsvpStatus.MAYBE
        rsvp.save()
        rsvp.save()  # unchanged re-save of the same in-memory instance

    assert Notification.objects.filter(user=regular_user, notification_type=NotificationType.RSVP_UPDATED).count() == 1


def test_unchanged_resave_fires_nothing(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """Same status + same note = no RSVP_UPDATED notification."""
    _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        note="same",
    )

    _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        note="same",
    )

    assert not Notification.objects.filter(user=regular_user, notification_type=NotificationType.RSVP_UPDATED).exists()


def _staff_names(user: RevelUser, notification_type: NotificationType) -> list[str]:
    return [
        n.context["user_name"]
        for n in Notification.objects.filter(user=user, notification_type=notification_type).order_by("created_at")
    ]


def test_self_rsvp_shows_display_name_in_all_contexts(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A self-made RSVP names the holder by account display name (created, updated, cancelled) (#1469)."""
    member_user.preferred_name = "Memby"
    member_user.save()
    rsvp = _make_rsvp(public_event, member_user, django_capture_on_commit_callbacks, status=EventRSVP.RsvpStatus.YES)
    _make_rsvp(public_event, member_user, django_capture_on_commit_callbacks, status=EventRSVP.RsvpStatus.NO)
    with django_capture_on_commit_callbacks(execute=True):
        rsvp.delete()

    for nt in (NotificationType.RSVP_CONFIRMATION, NotificationType.RSVP_UPDATED, NotificationType.RSVP_CANCELLED):
        assert _staff_names(regular_user, nt) == ["Memby"], nt


def test_staff_recorded_rsvp_for_unknown_holder_shows_email(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A staff-recorded RSVP for a holder not known to the org shows the email, never the account name (#1469)."""
    member_user.preferred_name = "Secret Name"
    member_user.save()
    rsvp = _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        source=EventRSVP.Source.STAFF,
    )
    _make_rsvp(public_event, member_user, django_capture_on_commit_callbacks, status=EventRSVP.RsvpStatus.NO)
    with django_capture_on_commit_callbacks(execute=True):
        rsvp.delete()

    for nt in (NotificationType.RSVP_CONFIRMATION, NotificationType.RSVP_UPDATED, NotificationType.RSVP_CANCELLED):
        assert _staff_names(regular_user, nt) == [member_user.email], nt


def test_staff_recorded_rsvp_for_known_holder_shows_display_name(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A staff-recorded RSVP for a holder the org knows through their own act still shows the name (#1469)."""
    from events.models import OrganizationMember

    member_user.preferred_name = "Known Name"
    member_user.save()
    OrganizationMember.objects.create(organization=public_event.organization, user=member_user)
    rsvp = _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        source=EventRSVP.Source.STAFF,
    )
    _make_rsvp(public_event, member_user, django_capture_on_commit_callbacks, status=EventRSVP.RsvpStatus.NO)
    with django_capture_on_commit_callbacks(execute=True):
        rsvp.delete()

    for nt in (NotificationType.RSVP_CONFIRMATION, NotificationType.RSVP_UPDATED, NotificationType.RSVP_CANCELLED):
        assert _staff_names(regular_user, nt) == ["Known Name"], nt


def test_erased_holder_shows_placeholder_not_email(
    public_event: Event,
    member_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """An erased account with a staff RSVP shows the "Deleted user" placeholder (#1469)."""
    from django.utils import timezone

    rsvp = _make_rsvp(
        public_event,
        member_user,
        django_capture_on_commit_callbacks,
        status=EventRSVP.RsvpStatus.YES,
        source=EventRSVP.Source.STAFF,
    )
    RevelUser.objects.filter(pk=member_user.pk).update(erased_at=timezone.now())
    rsvp = EventRSVP.objects.select_related("user").get(pk=rsvp.pk)
    with django_capture_on_commit_callbacks(execute=True):
        rsvp.delete()

    assert _staff_names(regular_user, NotificationType.RSVP_CANCELLED) == ["Deleted user"]
