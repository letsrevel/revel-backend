"""Tests for the ``bootstrap_demo_personas`` management command."""

import typing as t
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Model
from django.utils import timezone

from accounts.models import RevelUser
from common.models import TagAssignment
from events.management.commands.demo_persona_helpers import PERSONAS, Persona, owner_email
from events.models import (
    Event,
    EventRSVP,
    EventSeries,
    Organization,
    OrganizationMember,
    Ticket,
    TicketTier,
)
from notifications.enums import DeliveryChannel
from notifications.models import Notification
from questionnaires.models import Questionnaire

pytestmark = pytest.mark.django_db

COUNTED_MODELS: tuple[type[Model], ...] = (
    Organization,
    RevelUser,
    Event,
    TicketTier,
    Ticket,
    EventRSVP,
    OrganizationMember,
    Questionnaire,
    EventSeries,
    TagAssignment,
)


@pytest.fixture(autouse=True)
def demo_mode(settings: t.Any, tmp_path: t.Any) -> None:
    """Enable DEMO_MODE and keep the seeded artwork out of the repo's media directory."""
    settings.DEMO_MODE = True
    settings.MEDIA_ROOT = tmp_path


def _run() -> str:
    out = StringIO()
    call_command("bootstrap_demo_personas", stdout=out)
    return out.getvalue()


def _counts() -> dict[str, int]:
    return {model.__name__: model._default_manager.count() for model in COUNTED_MODELS}


def _tag_names(instance: Organization | Event | EventSeries) -> set[str]:
    assignments = TagAssignment.objects.filter(
        content_type=ContentType.objects.get_for_model(instance), object_id=instance.pk
    )
    return set(assignments.values_list("tag__name", flat=True))


def test_refuses_to_run_outside_demo_mode(settings: t.Any) -> None:
    settings.DEMO_MODE = False
    before = _counts()

    with pytest.raises(CommandError, match="DEMO_MODE"):
        _run()

    assert _counts() == before


@pytest.mark.parametrize("persona", PERSONAS, ids=lambda persona: persona.key)
def test_persona_contract(persona: Persona) -> None:
    """Every persona: a working owner login, key tags, upcoming and past events, attendees."""
    persona.seed()

    org = Organization.objects.get(slug=persona.org_slug)
    owner = org.owner
    assert owner.email == owner.username == f"{persona.key}.owner@example.com"
    assert owner.check_password("password123")
    assert owner.email_verified

    events = list(Event.objects.filter(organization=org, is_template=False))
    now = timezone.now()
    upcoming = [event for event in events if event.start > now]
    past = [event for event in events if event.start <= now]
    assert 2 <= len(upcoming) <= 4
    assert 1 <= len(past) <= 2
    assert all(event.status == Event.EventStatus.OPEN for event in upcoming)
    assert all(event.status == Event.EventStatus.CLOSED for event in past)

    assert persona.key in _tag_names(org)
    tagged_rows: list[Event | EventSeries] = [
        *Event.objects.filter(organization=org),
        *EventSeries.objects.filter(organization=org),
    ]
    for tagged in tagged_rows:
        assert persona.key in _tag_names(tagged), tagged

    assert (
        Ticket.objects.filter(event__organization=org).exists()
        or EventRSVP.objects.filter(event__organization=org).exists()
    )


def test_second_run_changes_nothing() -> None:
    _run()
    first = _counts()
    sold = dict(TicketTier.objects.values_list("pk", "quantity_sold"))

    output = _run()

    assert all(owner_email(persona.key) in output for persona in PERSONAS)
    assert _counts() == first
    assert dict(TicketTier.objects.values_list("pk", "quantity_sold")) == sold
    assert output.count("skipped, exists") == len(PERSONAS)


def test_leaves_existing_rows_alone() -> None:
    owner = RevelUser.objects.create_user(
        username="alice.owner@example.com", email="alice.owner@example.com", password="pass"
    )
    org = Organization.objects.create(name="Legacy Org", slug="legacy-org", owner=owner)
    org_row = Organization.objects.filter(pk=org.pk).values()
    user_row = RevelUser.objects.filter(pk=owner.pk).values()
    before = (list(org_row), list(user_row))

    _run()

    assert (list(org_row.all()), list(user_row.all())) == before
    assert not org.events.exists()
    assert not org.members.exists()


def test_users_tiers_and_counters_are_consistent() -> None:
    before = set(RevelUser.objects.values_list("pk", flat=True))

    _run()

    created = RevelUser.objects.exclude(pk__in=before)
    assert created.exists()
    assert all(user.email.endswith("@example.com") for user in created)
    assert not TicketTier.objects.filter(payment_method=TicketTier.PaymentMethod.ONLINE).exists()
    assert not TicketTier.objects.filter(sales_paused=True).exists()
    assert Ticket.objects.exists()
    for tier in TicketTier.objects.all():
        assert tier.quantity_sold == tier.tickets.filter(status__in=Ticket.ATTENDING_STATUSES).count(), tier


def test_sends_no_email(django_capture_on_commit_callbacks: t.Any) -> None:
    """A reseed issues many tickets at once: nothing goes out by email, also not the mandatory types."""
    with django_capture_on_commit_callbacks(execute=True):
        _run()

    assert Notification.objects.exists()  # the callbacks ran
    by_email = Notification.objects.filter(deliveries__channel=DeliveryChannel.EMAIL)
    assert set(by_email.values_list("notification_type", flat=True)) == set()
    assert not Ticket.objects.filter(status__in=Ticket.ATTENDING_STATUSES, ticket_number__isnull=True).exists()


def test_attaches_real_artwork() -> None:
    _run()

    for persona in PERSONAS:
        org = Organization.objects.get(slug=persona.org_slug)
        assert org.logo.name and default_storage.exists(org.logo.name)
        assert org.cover_art.name and default_storage.exists(org.cover_art.name)
        for event in org.events.all():
            assert event.cover_art.name and default_storage.exists(event.cover_art.name), event
            assert event.cover_art_social.name, event


def test_reset_events_reseeds_the_personas() -> None:
    """A real reset deletes the persona rows (venue, seats, series, tickets) and seeds them again."""
    _run()
    first = _counts()
    old_ids = set(Organization.objects.values_list("pk", flat=True))

    def without_bootstrap_events(name: str, *args: t.Any, **options: t.Any) -> None:
        if name != "bootstrap_events":
            call_command(name, *args, **options)

    with patch("events.management.commands.reset_events.call_command", side_effect=without_bootstrap_events):
        call_command("reset_events", "--no-input", stdout=StringIO())

    assert _counts() == first
    assert not old_ids & set(Organization.objects.values_list("pk", flat=True))


@pytest.mark.parametrize("demo", [True, False])
def test_bootstrap_runs_the_personas_only_in_demo_mode(settings: t.Any, demo: bool) -> None:
    settings.DEMO_MODE = demo

    with patch("common.management.commands.bootstrap.call_command") as mocked_call:
        call_command("bootstrap", stdout=StringIO())

    called = [call.args[0] for call in mocked_call.call_args_list]
    assert "bootstrap_events" in called
    assert ("bootstrap_demo_personas" in called) is demo
