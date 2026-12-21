"""A copy of a ticket tier paused by a membership tier delete stays paused (#1837)."""

import typing as t
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from events.models import Event, EventSeries, MembershipTier, Organization, TicketTier
from events.schema import TicketTierUpdateSchema
from events.service import organization_service, recurrence_service, ticket_service
from events.service.duplication import duplicate_event

pytestmark = pytest.mark.django_db


@pytest.fixture
def membership_tier(organization: Organization) -> MembershipTier:
    """A membership tier that restricts one ticket tier."""
    return MembershipTier.objects.create(organization=organization, name="Gold 1837")


@pytest.fixture
def source_event(organization: Organization) -> Event:
    """A draft event with a ticketed tier."""
    start = timezone.now() + timedelta(days=10)
    return Event.objects.create(
        organization=organization,
        name="Source 1837",
        start=start,
        end=start + timedelta(hours=2),
        status=Event.EventStatus.DRAFT,
        visibility=Event.Visibility.PUBLIC,
        event_type=Event.EventType.PUBLIC,
        requires_ticket=True,
    )


@pytest.fixture
def members_tier(source_event: Event, membership_tier: MembershipTier) -> TicketTier:
    """A free ticket tier restricted only to ``membership_tier``."""
    tier = TicketTier.objects.get(event=source_event, name="General Admission")
    tier.purchasable_by = TicketTier.PurchasableBy.MEMBERS
    tier.save(update_fields=["purchasable_by"])
    tier.restricted_to_membership_tiers.set([membership_tier])
    return tier


def _copy_tier(event: Event) -> TicketTier:
    return TicketTier.objects.get(event=event)


def _duplicate(event: Event, name: str) -> Event:
    return duplicate_event(event, name, event.start + timedelta(days=7))


def test_copy_of_a_tier_paused_by_a_tier_delete_stays_paused(
    source_event: Event, members_tier: TicketTier, membership_tier: MembershipTier
) -> None:
    """The copy keeps the pause and the marker, and so does a copy of the copy."""
    organization_service.delete_membership_tier(membership_tier)
    members_tier.refresh_from_db()
    assert members_tier.sales_paused is True
    assert members_tier.paused_by_tier_delete is True

    copy = _duplicate(source_event, "Copy 1")
    copy_tier = _copy_tier(copy)
    assert copy_tier.sales_paused is True
    assert copy_tier.paused_by_tier_delete is True

    copy_of_copy = _duplicate(copy, "Copy 2")
    second = _copy_tier(copy_of_copy)
    assert second.sales_paused is True
    assert second.paused_by_tier_delete is True


@patch("notifications.service.notification_helpers.notify_series_events_generated")
def test_series_occurrence_keeps_the_pause_from_a_tier_delete(
    mock_notify: t.Any,
    active_series_with_tier: EventSeries,
    organization: Organization,
) -> None:
    """A recurring occurrence, even auto-published, starts paused when the template tier was paused by a delete."""
    membership_tier = MembershipTier.objects.create(organization=organization, name="Series Gold 1837")
    template = t.cast(Event, active_series_with_tier.template_event)
    tier = TicketTier.objects.get(event=template)
    tier.purchasable_by = TicketTier.PurchasableBy.MEMBERS
    tier.save(update_fields=["purchasable_by"])
    tier.restricted_to_membership_tiers.set([membership_tier])

    organization_service.delete_membership_tier(membership_tier)

    dt = timezone.make_aware(datetime(2026, 4, 13, 10, 0))
    event = recurrence_service.materialize_occurrence(active_series_with_tier, dt, index=1, publish=True)

    copy_tier = _copy_tier(event)
    assert copy_tier.sales_paused is True
    assert copy_tier.paused_by_tier_delete is True


def test_organizer_pause_does_not_carry_to_the_copy(source_event: Event) -> None:
    """A plain organizer pause still resets on the copy."""
    tier = TicketTier.objects.get(event=source_event)
    tier.sales_paused = True
    tier.save(update_fields=["sales_paused"])

    copy_tier = _copy_tier(_duplicate(source_event, "Copy"))

    assert copy_tier.sales_paused is False
    assert copy_tier.paused_by_tier_delete is False


def test_organizer_paused_tier_gets_the_marker_when_its_restriction_goes(
    members_tier: TicketTier, membership_tier: MembershipTier
) -> None:
    """A tier the organizer already paused also lost its only restriction, so it is marked."""
    members_tier.sales_paused = True
    members_tier.save(update_fields=["sales_paused"])

    organization_service.delete_membership_tier(membership_tier)

    members_tier.refresh_from_db()
    assert members_tier.sales_paused is True
    assert members_tier.paused_by_tier_delete is True


def test_resuming_clears_the_marker_so_a_copy_is_not_paused(
    source_event: Event, members_tier: TicketTier, membership_tier: MembershipTier
) -> None:
    """Once the organizer resumes the tier, the pause is theirs: the marker goes and a copy starts on sale."""
    organization_service.delete_membership_tier(membership_tier)
    members_tier.refresh_from_db()

    ticket_service.update_ticket_tier(members_tier, TicketTierUpdateSchema(sales_paused=False))  # type: ignore[call-arg]

    members_tier.refresh_from_db()
    assert members_tier.sales_paused is False
    assert members_tier.paused_by_tier_delete is False
    assert _copy_tier(_duplicate(source_event, "Copy")).sales_paused is False


@pytest.mark.parametrize("update_fields", [["sales_paused"], None], ids=["partial-save", "full-save"])
def test_a_resume_from_any_path_clears_the_marker(
    source_event: Event,
    members_tier: TicketTier,
    membership_tier: MembershipTier,
    update_fields: list[str] | None,
) -> None:
    """A resume outside the API (the Django admin saves the edited fields) clears the marker too.

    Otherwise a later organizer pause would keep the copy paused, against "an organizer pause starts fresh".
    """
    organization_service.delete_membership_tier(membership_tier)
    members_tier.refresh_from_db()

    members_tier.sales_paused = False
    members_tier.save(update_fields=update_fields)
    ticket_service.update_ticket_tier(members_tier, TicketTierUpdateSchema(sales_paused=True))  # type: ignore[call-arg]

    members_tier.refresh_from_db()
    assert members_tier.sales_paused is True
    assert members_tier.paused_by_tier_delete is False
    assert _copy_tier(_duplicate(source_event, "Copy")).sales_paused is False


def test_a_save_that_does_not_write_the_pause_keeps_the_marker(
    members_tier: TicketTier, membership_tier: MembershipTier
) -> None:
    """Only a save that writes ``sales_paused`` decides about the marker; an unrelated partial save leaves it."""
    organization_service.delete_membership_tier(membership_tier)
    members_tier.refresh_from_db()

    members_tier.name = "Renamed"
    members_tier.sales_paused = False  # changed in memory only: this save does not write it
    members_tier.save(update_fields=["name"])
    assert members_tier.paused_by_tier_delete is True

    members_tier.refresh_from_db()
    assert members_tier.sales_paused is True
    assert members_tier.paused_by_tier_delete is True


@pytest.mark.django_db(transaction=True)
def test_a_tier_delete_committed_during_the_copy_never_gives_an_open_unrestricted_copy(
    source_event: Event, members_tier: TicketTier, membership_tier: MembershipTier
) -> None:
    """The copy reads the pause state and the restriction set in one statement (#1837, review finding).

    ``transaction=True``: the delete must commit on its own connection in the middle of the copy, as in production.
    It commits right before the first separate query on the restriction table (the default manager's prefetch).
    Before the fix the copy took ``sales_paused=False`` from the tier query and the emptied set from that later
    query, and committed a tier on sale to every member. Now both come from the tier query: the copy links the
    deleted tier and its foreign key fails at commit, so nothing is written.
    """
    import threading

    from django.db import IntegrityError, connection

    errors: list[BaseException] = []
    fired: list[bool] = []

    def delete_in_another_connection() -> None:
        try:
            organization_service.delete_membership_tier(membership_tier)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)
        finally:
            connection.close()

    def commit_delete_first(execute: t.Any, sql: str, params: t.Any, many: bool, context: t.Any) -> t.Any:
        separate_read = "restricted_to_membership_tiers" in sql and "ARRAY_AGG" not in sql.upper()
        if not fired and sql.lstrip().upper().startswith("SELECT") and separate_read:
            fired.append(True)
            thread = threading.Thread(target=delete_in_another_connection)
            thread.start()
            thread.join(timeout=30)
            assert not thread.is_alive(), "the delete hung"
        return execute(sql, params, many, context)

    with connection.execute_wrapper(commit_delete_first):
        try:
            _duplicate(source_event, "Copy")
        except IntegrityError:
            pass  # the copy linked the deleted tier and its commit failed: nothing written

    assert fired, "the delete never ran inside the copy"
    assert errors == []
    assert not MembershipTier.objects.filter(name=membership_tier.name).exists()
    for copy in TicketTier.objects.filter(event__name="Copy"):  # a written copy must not sell to every member
        assert copy.sales_paused or copy.restricted_to_membership_tiers.exists()


def test_save_accepts_an_iterator_of_update_fields(members_tier: TicketTier) -> None:
    members_tier.name = "Renamed 1837"

    members_tier.save(update_fields=iter(["name"]))

    assert TicketTier.objects.get(pk=members_tier.pk).name == "Renamed 1837"


def test_save_of_a_deferred_instance_does_not_write_a_stale_pause(
    members_tier: TicketTier, membership_tier: MembershipTier
) -> None:
    """A save that does not write ``sales_paused`` must not read it: a read would load it and write it back (#1572)."""
    organization_service.delete_membership_tier(membership_tier)
    loaded = TicketTier.objects.only("id", "name", "event_id").get(pk=members_tier.pk)
    # The organizer resumes the sales after the instance was loaded.
    TicketTier.objects.filter(pk=members_tier.pk).update(sales_paused=False, paused_by_tier_delete=False)

    loaded.name = "Renamed deferred"
    with CaptureQueriesContext(connection) as ctx:
        loaded.save()

    # The save neither loads the pause fields nor writes them: a read between load and save could be stale.
    assert not any("sales_paused" in q["sql"] for q in ctx.captured_queries), [q["sql"] for q in ctx.captured_queries]
    assert {"sales_paused", "paused_by_tier_delete"} <= loaded.get_deferred_fields()

    fresh = TicketTier.objects.get(pk=members_tier.pk)
    assert fresh.name == "Renamed deferred"
    assert fresh.sales_paused is False
    assert fresh.paused_by_tier_delete is False


def test_a_resume_from_a_stale_instance_clears_the_stored_marker(
    members_tier: TicketTier, membership_tier: MembershipTier
) -> None:
    """The instance was loaded before the delete (marker False in memory, True in the database)."""
    stale = TicketTier.objects.get(pk=members_tier.pk)
    organization_service.delete_membership_tier(membership_tier)

    stale.sales_paused = False
    stale.save(update_fields=["sales_paused"])

    stale.refresh_from_db()
    assert stale.sales_paused is False
    assert stale.paused_by_tier_delete is False
