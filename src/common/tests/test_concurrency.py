"""Tests for the ETag / If-Match helpers and the ``version_exempt_fields`` opt-in (#1777)."""

import datetime

import pytest
from django.utils import timezone

from common.concurrency import check_if_match, etag_for, if_match_matches, version_of
from common.exceptions import PreconditionFailedError
from events.models import Event, Organization

pytestmark = pytest.mark.django_db


@pytest.fixture
def event(organization: Organization) -> Event:
    return Event.objects.create(
        organization=organization,
        name="Event",
        slug="event",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        start=timezone.now(),
        status="open",
    )


def test_etag_is_quoted_microseconds(event: Event) -> None:
    """The ETag is the quoted integer microseconds of updated_at in UTC."""
    event.updated_at = datetime.datetime(2026, 1, 1, 0, 0, 0, 123456, tzinfo=datetime.UTC)
    assert version_of(event) == "1767225600123456"
    assert etag_for(event) == '"1767225600123456"'


def test_etag_ignores_the_timezone_of_updated_at(event: Event) -> None:
    """The same instant in another zone gives the same version."""
    instant = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.UTC)
    event.updated_at = instant
    utc_version = version_of(event)
    event.updated_at = instant.astimezone(datetime.timezone(datetime.timedelta(hours=5)))
    assert version_of(event) == utc_version


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ('"{v}"', True),
        ("{v}", True),
        ('W/"{v}"', True),
        ('w/"{v}"', True),
        ('"other", "{v}"', True),
        ('"other" ,W/"{v}"', True),
        ("*", True),
        ('"other"', False),
        ('"other", "another"', False),
        ('"{v}x"', False),
        ('"{v}-gzip"', True),
        ('W/"{v}-zstd"', True),
        ('"{v}-br"', True),
        ('"{v}-deflate"', True),
        ('"{v}-gzip-gzip"', False),
        ('"{v}-other"', False),
        ('"1-gzip"', False),
        ("", False),
    ],
)
def test_if_match_matches(event: Event, template: str, expected: bool) -> None:
    assert if_match_matches(template.format(v=version_of(event)), event) is expected


def test_check_if_match_is_a_noop_without_header(event: Event) -> None:
    check_if_match(event, None)
    check_if_match(event, "")
    check_if_match(event, "   ")


def test_check_if_match_raises_on_mismatch(event: Event) -> None:
    check_if_match(event, etag_for(event))
    with pytest.raises(PreconditionFailedError):
        check_if_match(event, '"1"')


def test_opt_in_model_bumps_updated_at_for_unlisted_field(event: Event) -> None:
    """Event writes updated_at even when the caller forgets it in update_fields."""
    before = Event.objects.get(pk=event.pk).updated_at
    event.slug = "changed-slug"
    event.save(update_fields=["slug"])
    assert Event.objects.get(pk=event.pk).updated_at > before


def test_opt_in_model_keeps_updated_at_for_exempt_fields(event: Event) -> None:
    before = Event.objects.get(pk=event.pk).updated_at
    event.attendee_count = 5
    event.save(update_fields=["attendee_count"])
    refreshed = Event.objects.get(pk=event.pk)
    assert refreshed.attendee_count == 5
    assert refreshed.updated_at == before


def test_opt_in_model_bumps_when_exempt_and_other_fields_mix(event: Event) -> None:
    before = Event.objects.get(pk=event.pk).updated_at
    event.attendee_count = 5
    event.slug = "mixed"
    event.save(update_fields=["attendee_count", "slug"])
    assert Event.objects.get(pk=event.pk).updated_at > before


def test_model_without_opt_in_is_unchanged(organization: Organization) -> None:
    """A TimeStampedModel without the attribute does not add updated_at."""
    assert Organization.version_exempt_fields is None
    before = Organization.objects.get(pk=organization.pk).updated_at
    organization.description = "new"
    organization.save(update_fields=["description"])
    assert Organization.objects.get(pk=organization.pk).updated_at == before


def test_version_changes_after_bump(event: Event) -> None:
    old = etag_for(event)
    event.updated_at = timezone.now() + datetime.timedelta(seconds=1)
    assert etag_for(event) != old
