"""Tests for the event service."""

from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from django.contrib.gis.geos import Point
from django.db.models import QuerySet
from django.utils import timezone
from freezegun import freeze_time
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.filters import CalendarParamsSchema
from events.models import (
    AdditionalResource,
    Event,
    EventInvitation,
    EventInvitationRequest,
    EventToken,
    Organization,
    OrganizationQuestionnaire,
    PotluckItem,
    TicketTier,
)
from events.models.mixins import LocationMixin
from events.schema import EventTokenUpdateSchema, InvitationBaseSchema
from events.service import event_service
from events.service.duplication import duplicate_event
from events.utils.schedule import EventScheduleSession

pytestmark = pytest.mark.django_db


def test_order_by_distance_with_point() -> None:
    """Test that the queryset is annotated and ordered when a point is provided."""
    # Arrange
    point = Point(1, 1, srid=4326)
    queryset: Mock = Mock(spec=["annotate", "order_by"])
    annotated_queryset: Mock = Mock(spec=["order_by"])
    queryset.annotate.return_value = annotated_queryset

    # Act
    result_queryset: "QuerySet[LocationMixin]" = event_service.order_by_distance(point, queryset, "start", "id")

    # Assert
    queryset.annotate.assert_called_once()
    annotated_queryset.order_by.assert_called_once_with("distance", "start", "id")
    assert result_queryset == annotated_queryset.order_by.return_value


def test_order_by_distance_with_none_point() -> None:
    """Test that the queryset is ordered by the tie-break fields only when point is None."""
    # Arrange
    point = None
    queryset: Mock = Mock(spec=["annotate", "order_by"])

    # Act
    result_queryset: "QuerySet[LocationMixin]" = event_service.order_by_distance(point, queryset, "start", "id")

    # Assert
    queryset.annotate.assert_not_called()
    queryset.order_by.assert_called_once_with("start", "id")
    assert result_queryset == queryset.order_by.return_value


@pytest.mark.parametrize("point", [Point(1, 1, srid=4326), None])
def test_order_by_distance_requires_a_tie_break(point: Point | None) -> None:
    """An empty tie-break cannot end with a unique field, so pages would be unstable: refuse it."""
    queryset: Mock = Mock(spec=["annotate", "order_by"])

    with pytest.raises(ValueError, match="tie-break"):
        event_service.order_by_distance(point, queryset)

    queryset.annotate.assert_not_called()
    queryset.order_by.assert_not_called()


def test_create_event_token_creates_token(event: Event, organization_owner_user: RevelUser) -> None:
    """Test that the function creates an EventToken."""
    # Act
    token = event_service.create_event_token(event=event, issuer=organization_owner_user)

    # Assert
    assert EventToken.objects.filter(id=token.id).exists()


def test_create_event_token_with_invitation(
    event: Event, organization_owner_user: RevelUser, event_ticket_tier: TicketTier
) -> None:
    """Test that the function creates an EventToken with an invitation."""
    # Arrange
    invitation = InvitationBaseSchema(waives_questionnaire=True, overrides_max_attendees=False)

    # Act
    token = event_service.create_event_token(
        event=event,
        issuer=organization_owner_user,
        invitation_payload=invitation.model_dump(mode="json"),
        ticket_tier_ids=[event_ticket_tier.id],
    )

    assert token.invitation_payload is not None
    assert token.ticket_tiers.first() == event_ticket_tier


def test_create_event_token_rejects_tier_from_other_event(
    event: Event, public_event: Event, organization_owner_user: RevelUser
) -> None:
    """create_event_token raises a 404 HttpError when a tier belongs to another event."""
    foreign_tier = TicketTier.objects.create(event=public_event, name="Foreign")
    with pytest.raises(HttpError) as exc_info:
        event_service.create_event_token(
            event=event,
            issuer=organization_owner_user,
            ticket_tier_ids=[foreign_tier.id],
        )

    assert exc_info.value.status_code == 404
    assert str(foreign_tier.id) in str(exc_info.value)


def test_update_event_schedule_replaces_blob(event: Event) -> None:
    """update_event_schedule fully replaces the schedule blob and persists it."""
    sessions = [
        EventScheduleSession(title="Arrival", offset_minutes=0),
        EventScheduleSession(title="Workshop", offset_minutes=60, duration_minutes=90, is_required=True),
    ]
    result = event_service.update_event_schedule(event, sessions)
    result.refresh_from_db()
    assert len(result.schedule) == 2
    assert result.schedule[0]["title"] == "Arrival"
    assert result.schedule[1]["is_required"] is True


def test_update_event_token_updates_scalar_fields(event: Event, organization_owner_user: RevelUser) -> None:
    """update_event_token updates scalar fields via a targeted .update()."""
    token = event_service.create_event_token(event=event, issuer=organization_owner_user, max_uses=5)
    payload = EventTokenUpdateSchema(name="Renamed", max_uses=42)

    updated = event_service.update_event_token(token, payload)

    assert updated.name == "Renamed"
    assert updated.max_uses == 42
    # Database row reflects the targeted update too.
    token.refresh_from_db()
    assert token.name == "Renamed"
    assert token.max_uses == 42


def test_update_event_token_preserves_uses_via_targeted_update(
    event: Event, organization_owner_user: RevelUser
) -> None:
    """update_event_token must NOT overwrite the `uses` counter (concurrency dodge)."""
    token = event_service.create_event_token(event=event, issuer=organization_owner_user, max_uses=10)
    # Simulate a concurrent uses increment performed by claim_invitation.
    EventToken.objects.filter(pk=token.pk).update(uses=7)

    payload = EventTokenUpdateSchema(name="New name")
    updated = event_service.update_event_token(token, payload)

    # The stale `token.uses == 0` in memory must not have clobbered the DB.
    assert updated.uses == 7


def test_update_event_token_replaces_tier_set(
    event: Event, organization_owner_user: RevelUser, event_ticket_tier: TicketTier
) -> None:
    """update_event_token replaces the M2M tier set when ticket_tier_ids is provided."""
    other_tier = TicketTier.objects.create(event=event, name="Other")
    token = event_service.create_event_token(
        event=event,
        issuer=organization_owner_user,
        ticket_tier_ids=[event_ticket_tier.id],
    )
    payload = EventTokenUpdateSchema(ticket_tier_ids=[other_tier.id])

    updated = event_service.update_event_token(token, payload)

    linked = set(updated.ticket_tiers.values_list("id", flat=True))
    assert linked == {other_tier.id}


def test_update_event_token_rejects_tier_from_other_event(
    event: Event,
    public_event: Event,
    organization_owner_user: RevelUser,
) -> None:
    """update_event_token raises a 404 HttpError for foreign tiers."""
    token = event_service.create_event_token(event=event, issuer=organization_owner_user)
    foreign_tier = TicketTier.objects.create(event=public_event, name="Foreign")
    payload = EventTokenUpdateSchema(ticket_tier_ids=[foreign_tier.id])

    with pytest.raises(HttpError) as exc_info:
        event_service.update_event_token(token, payload)

    assert exc_info.value.status_code == 404
    assert str(foreign_tier.id) in str(exc_info.value)


def test_get_event_token_returns_token(event: Event, organization_owner_user: RevelUser) -> None:
    """Test that the function returns an EventToken."""
    # Arrange
    event_service.create_event_token(event=event, issuer=organization_owner_user)


def test_get_event_token_returns_none_for_invalid_token() -> None:
    """Test that the function returns None for an invalid token."""
    # Act
    token = event_service.get_event_token("invalid-token")

    # Assert
    assert token is None


def test_claim_invitation_returns_invitation(
    event: Event, organization_owner_user: RevelUser, public_user: RevelUser
) -> None:
    """Test that the function returns an EventInvitation."""
    # Arrange
    invitation_schema = InvitationBaseSchema(waives_questionnaire=True, overrides_max_attendees=False)
    token = event_service.create_event_token(
        event=event,
        issuer=organization_owner_user,
        grants_invitation=True,
        invitation_payload=invitation_schema.model_dump(mode="json"),
    )

    # Act
    invitation = event_service.claim_invitation(public_user, token.id)

    # Assert
    assert invitation is not None
    assert invitation.user == public_user
    assert invitation.event == event


def test_claim_invitation_increments_uses(
    event: Event, organization_owner_user: RevelUser, public_user: RevelUser
) -> None:
    """Test that the function increments the uses count."""
    # Arrange
    invitation_schema = InvitationBaseSchema(waives_questionnaire=True, overrides_max_attendees=False)
    token = event_service.create_event_token(
        event=event,
        issuer=organization_owner_user,
        grants_invitation=True,
        invitation_payload=invitation_schema.model_dump(mode="json"),
    )
    assert token.uses == 0

    # Act
    event_service.claim_invitation(public_user, token.id)

    # Assert
    token.refresh_from_db()
    assert token.uses == 1


def test_claim_invitation_with_max_uses(
    event: Event, organization_owner_user: RevelUser, public_user: RevelUser
) -> None:
    """Test that the function returns None when max_uses is reached."""
    # Arrange
    invitation_schema = InvitationBaseSchema(waives_questionnaire=True, overrides_max_attendees=False)
    token = event_service.create_event_token(
        event=event,
        issuer=organization_owner_user,
        invitation_payload=invitation_schema.model_dump(mode="json"),
        max_uses=1,
    )
    event_service.claim_invitation(public_user, token.id)

    # Act
    invitation = event_service.claim_invitation(public_user, token.id)

    # Assert
    assert invitation is None


def test_approve_invitation_request_creates_invitation(
    event_invitation_request: EventInvitationRequest, organization_staff_user: RevelUser
) -> None:
    """Test that an invitation is created when a request is approved."""
    # Arrange
    assert not EventInvitation.objects.filter(
        event=event_invitation_request.event, user=event_invitation_request.user
    ).exists()

    # Act
    event_service.approve_invitation_request(event_invitation_request, organization_staff_user)

    # Assert
    assert EventInvitation.objects.filter(
        event=event_invitation_request.event, user=event_invitation_request.user
    ).exists()
    assert event_invitation_request.status == EventInvitationRequest.InvitationRequestStatus.APPROVED
    assert event_invitation_request.decided_by == organization_staff_user


def test_reject_invitation_request_does_not_create_invitation(
    event_invitation_request: EventInvitationRequest, organization_staff_user: RevelUser
) -> None:
    """Test that an invitation is not created when a request is rejected."""
    # Arrange
    assert not EventInvitation.objects.filter(
        event=event_invitation_request.event, user=event_invitation_request.user
    ).exists()

    # Act
    event_service.reject_invitation_request(event_invitation_request, organization_staff_user)

    # Assert
    assert not EventInvitation.objects.filter(
        event=event_invitation_request.event, user=event_invitation_request.user
    ).exists()
    assert event_invitation_request.status == EventInvitationRequest.InvitationRequestStatus.REJECTED
    assert event_invitation_request.decided_by == organization_staff_user


class TestCalculateCalendarDateRange:
    """Tests for calculate_calendar_date_range service function."""

    def test_week_view_with_year(self) -> None:
        """Test week view with explicit year."""
        start, end = event_service.calculate_calendar_date_range(week=1, year=2025)

        # Week 1 of 2025: Jan 4 is Saturday, so Week 1 starts Monday Dec 30, 2024
        assert start == datetime(2024, 12, 30, 0, 0, 0, tzinfo=ZoneInfo("UTC"))
        assert end == datetime(2025, 1, 6, 0, 0, 0, tzinfo=ZoneInfo("UTC"))

    def test_week_view_without_year_uses_current_year(self) -> None:
        """Test week view defaults to current year when year is not provided."""
        with freeze_time("2025-11-27"):
            start, end = event_service.calculate_calendar_date_range(week=48)

            # Week 48 of 2025
            assert start.year == 2025
            assert end.year == 2025
            assert (end - start).days == 7

    def test_week_view_preserves_validated_year_across_rollover(self) -> None:
        """Keep the validated ISO year when the clock crosses into January."""
        with freeze_time("2026-12-31 23:59:59"):
            params = CalendarParamsSchema.model_validate({"week": 53})

        with freeze_time("2027-01-01 00:00:00"):
            start, end = event_service.calculate_calendar_date_range(**params.model_dump())

        assert start == datetime(2026, 12, 28, tzinfo=ZoneInfo("UTC"))
        assert end == datetime(2027, 1, 4, tzinfo=ZoneInfo("UTC"))

    def test_week_52_spans_correctly(self) -> None:
        """Test that week 52 calculation works correctly."""
        start, end = event_service.calculate_calendar_date_range(week=52, year=2025)

        assert start.year == 2025
        assert start.month == 12
        assert (end - start).days == 7

    def test_month_view_with_year(self) -> None:
        """Test month view with explicit year."""
        start, end = event_service.calculate_calendar_date_range(month=12, year=2025)

        assert start == datetime(2025, 12, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))
        assert end == datetime(2026, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))

    def test_month_view_without_year_uses_current_year(self) -> None:
        """Test month view defaults to current year when year is not provided."""
        with freeze_time("2025-11-27"):
            start, end = event_service.calculate_calendar_date_range(month=6)

            assert start == datetime(2025, 6, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))
            assert end == datetime(2025, 7, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))

    def test_december_month_view_spans_to_next_year(self) -> None:
        """Test that December correctly spans into next year."""
        start, end = event_service.calculate_calendar_date_range(month=12, year=2025)

        assert start == datetime(2025, 12, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))
        assert end == datetime(2026, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))

    def test_january_month_view(self) -> None:
        """Test January month view."""
        start, end = event_service.calculate_calendar_date_range(month=1, year=2025)

        assert start == datetime(2025, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))
        assert end == datetime(2025, 2, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))

    def test_year_view(self) -> None:
        """Test year view."""
        start, end = event_service.calculate_calendar_date_range(year=2025)

        assert start == datetime(2025, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))
        assert end == datetime(2026, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))

    def test_default_to_current_month(self) -> None:
        """Test that no parameters defaults to current month."""
        with freeze_time("2025-11-27"):
            start, end = event_service.calculate_calendar_date_range()

            assert start == datetime(2025, 11, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))
            assert end == datetime(2025, 12, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))

    def test_default_to_current_month_in_december(self) -> None:
        """Test that default in December spans into next year."""
        with freeze_time("2025-12-25"):
            start, end = event_service.calculate_calendar_date_range()

            assert start == datetime(2025, 12, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))
            assert end == datetime(2026, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("UTC"))

    def test_week_takes_priority_over_month(self) -> None:
        """Test that week parameter takes priority over month."""
        start, end = event_service.calculate_calendar_date_range(week=1, month=12, year=2025)

        # Should return Week 1, not December
        assert start.month == 12
        assert start.year == 2024  # Week 1 of 2025 starts in Dec 2024

    def test_week_takes_priority_over_year(self) -> None:
        """Test that week parameter takes priority over bare year."""
        start, end = event_service.calculate_calendar_date_range(week=1, year=2025)

        # Should return Week 1, not entire year
        assert (end - start).days == 7

    def test_month_takes_priority_over_year(self) -> None:
        """Test that month parameter takes priority over bare year."""
        start, end = event_service.calculate_calendar_date_range(month=6, year=2025)

        # Should return June, not entire year
        assert start.month == 6
        assert end.month == 7


class TestDuplicateEvent:
    """Tests for duplicate_event service function."""

    def test_duplicate_event_basic_fields(self, public_event: Event) -> None:
        """Test that basic fields are copied correctly."""
        new_start = public_event.start + timedelta(days=30)

        new_event = event_service.duplicate_event(
            template_event=public_event,
            new_name="Duplicated Event",
            new_start=new_start,
        )

        assert new_event.id != public_event.id
        assert new_event.name == "Duplicated Event"
        assert new_event.organization == public_event.organization
        assert new_event.event_type == public_event.event_type
        assert new_event.visibility == public_event.visibility
        assert new_event.max_attendees == public_event.max_attendees
        assert new_event.status == Event.EventStatus.DRAFT

    def test_duplicate_event_date_shifting(self, organization: Organization) -> None:
        """Test that date fields are shifted correctly."""
        original_start = timezone.now()
        original_end = original_start + timedelta(hours=3)
        original_rsvp = original_start - timedelta(days=1)
        original_checkin_start = original_start - timedelta(hours=1)
        original_checkin_end = original_end + timedelta(hours=1)

        template = Event.objects.create(
            organization=organization,
            name="Template Event",
            start=original_start,
            end=original_end,
            rsvp_before=original_rsvp,
            check_in_starts_at=original_checkin_start,
            check_in_ends_at=original_checkin_end,
            requires_ticket=False,
        )

        # Shift by 7 days
        new_start = original_start + timedelta(days=7)
        new_event = event_service.duplicate_event(
            template_event=template,
            new_name="Shifted Event",
            new_start=new_start,
        )

        assert new_event.start == new_start
        assert new_event.end == original_end + timedelta(days=7)
        assert new_event.rsvp_before == original_rsvp + timedelta(days=7)
        assert new_event.check_in_starts_at == original_checkin_start + timedelta(days=7)
        assert new_event.check_in_ends_at == original_checkin_end + timedelta(days=7)

    def test_duplicate_event_shifts_waitlist_cutoff_date(self, organization: Organization) -> None:
        """waitlist_cutoff_date must shift with the start date, not be copied verbatim (#645)."""
        original_start = timezone.now() + timedelta(days=1)
        original_cutoff = original_start - timedelta(hours=12)

        template = Event.objects.create(
            organization=organization,
            name="Waitlist Template",
            start=original_start,
            end=original_start + timedelta(hours=3),
            waitlist_open=True,
            waitlist_time_window=timedelta(hours=24),
            waitlist_cutoff_date=original_cutoff,
            requires_ticket=False,
        )

        new_start = original_start + timedelta(days=30)
        new_event = event_service.duplicate_event(
            template_event=template,
            new_name="Shifted Waitlist Event",
            new_start=new_start,
        )

        assert new_event.waitlist_cutoff_date == original_cutoff + timedelta(days=30)

    def test_duplicate_event_copies_ticket_tiers(self, public_event: Event) -> None:
        """Test that ticket tiers are duplicated with shifted dates."""
        # Create a tier with dates
        original_tier = TicketTier.objects.create(
            event=public_event,
            name="Early Bird",
            price=25.00,
            total_quantity=50,
            quantity_sold=10,
            sales_start_at=public_event.start - timedelta(days=14),
            sales_end_at=public_event.start - timedelta(days=1),
        )

        new_start = public_event.start + timedelta(days=30)
        new_event = event_service.duplicate_event(
            template_event=public_event,
            new_name="Duplicated Event",
            new_start=new_start,
        )

        # Refresh so sales dates are UTC-aware (as stored in DB), avoiding
        # DST mismatch with the in-memory Vienna-aware originals.
        original_tier.refresh_from_db()

        new_tiers = list(new_event.ticket_tiers.all())
        # Should have the Early Bird tier (default tier excluded because of signal disconnect)
        early_bird_tier = next((t for t in new_tiers if t.name == "Early Bird"), None)
        assert early_bird_tier is not None
        assert early_bird_tier.price == original_tier.price
        assert early_bird_tier.total_quantity == original_tier.total_quantity
        assert early_bird_tier.quantity_sold == 0  # Reset!
        assert early_bird_tier.sales_start_at == original_tier.sales_start_at + timedelta(days=30)  # type: ignore[operator]
        assert early_bird_tier.sales_end_at == original_tier.sales_end_at + timedelta(days=30)  # type: ignore[operator]

    def test_duplicate_event_resets_sales_paused(self, public_event: Event) -> None:
        """A paused source tier must not carry its pause into the duplicated copy."""
        TicketTier.objects.create(
            event=public_event,
            name="Early Bird",
            price=25.00,
            total_quantity=50,
            sales_paused=True,
        )

        new_event = event_service.duplicate_event(
            template_event=public_event,
            new_name="Duplicated Event",
            new_start=public_event.start + timedelta(days=30),
        )

        early_bird_tier = next(tier for tier in new_event.ticket_tiers.all() if tier.name == "Early Bird")
        assert early_bird_tier.sales_paused is False

    @pytest.mark.parametrize(
        "price,source_paused,expected_paused",
        [
            (Decimal("0.50"), False, True),
            (Decimal("10.00"), True, False),
        ],
    )
    def test_duplicate_event_pauses_sub_minimum_online_tier(
        self, public_event: Event, price: Decimal, source_paused: bool, expected_paused: bool
    ) -> None:
        """#1649: the copy of an ONLINE tier under the minimum starts paused; other pauses still reset."""
        TicketTier.objects.create(
            event=public_event,
            name="Online",
            price=price,
            payment_method=TicketTier.PaymentMethod.ONLINE,
            total_quantity=50,
            sales_paused=source_paused,
        )

        new_event = event_service.duplicate_event(
            template_event=public_event,
            new_name="Duplicated Event",
            new_start=public_event.start + timedelta(days=30),
        )

        copy = next(tier for tier in new_event.ticket_tiers.all() if tier.name == "Online")
        assert copy.sales_paused is expected_paused

    def test_duplicate_event_copies_all_potluck_items_without_assignments(
        self, organization: Organization, public_user: RevelUser
    ) -> None:
        """Test that all potluck items are copied as host suggestions without assignments."""
        template = Event.objects.create(
            organization=organization,
            name="Potluck Event",
            start=timezone.now(),
            potluck_open=True,
            requires_ticket=False,
        )

        # Host-created suggested item
        PotluckItem.objects.create(
            event=template,
            name="Chips",
            item_type=PotluckItem.ItemTypes.FOOD,
            is_suggested=True,
        )

        # User-contributed item with assignment
        PotluckItem.objects.create(
            event=template,
            name="Homemade Cookies",
            item_type=PotluckItem.ItemTypes.DESSERT,
            is_suggested=False,
            created_by=public_user,
            assignee=public_user,
        )

        new_event = event_service.duplicate_event(
            template_event=template,
            new_name="Duplicated Potluck",
            new_start=template.start + timedelta(days=7),
        )

        new_items = list(new_event.potluck_items.order_by("name"))
        assert [i.name for i in new_items] == ["Chips", "Homemade Cookies"]
        for item in new_items:
            assert item.is_suggested is True
            assert item.created_by is None
            assert item.assignee is None

    def test_duplicate_event_copies_tags(self, public_event: Event) -> None:
        """Test that tags are copied to the new event."""
        public_event.tags_manager.add("music", "outdoor")

        new_event = event_service.duplicate_event(
            template_event=public_event,
            new_name="Duplicated Event",
            new_start=public_event.start + timedelta(days=30),
        )

        new_tags = [tag.name for tag in new_event.tags_manager.all()]
        assert "music" in new_tags
        assert "outdoor" in new_tags

    def test_duplicate_event_links_questionnaires(
        self, public_event: Event, org_questionnaire: OrganizationQuestionnaire
    ) -> None:
        """Test that the new event is linked to the same questionnaires."""
        org_questionnaire.events.add(public_event)

        new_event = event_service.duplicate_event(
            template_event=public_event,
            new_name="Duplicated Event",
            new_start=public_event.start + timedelta(days=30),
        )

        assert new_event in org_questionnaire.events.all()

    def test_duplicate_event_links_resources(self, public_event: Event) -> None:
        """Test that the new event is linked to the same resources."""
        resource = AdditionalResource.objects.create(
            organization=public_event.organization,
            resource_type=AdditionalResource.ResourceTypes.LINK,
            name="Event Guide",
            link="https://example.com/guide",
        )
        resource.events.add(public_event)

        new_event = event_service.duplicate_event(
            template_event=public_event,
            new_name="Duplicated Event",
            new_start=public_event.start + timedelta(days=30),
        )

        assert new_event in resource.events.all()

    def test_duplicate_event_does_not_copy_user_data(self, public_event: Event, public_user: RevelUser) -> None:
        """Test that user-specific data is not copied."""
        # Create some user-specific data
        EventInvitation.objects.create(event=public_event, user=public_user)

        new_event = event_service.duplicate_event(
            template_event=public_event,
            new_name="Duplicated Event",
            new_start=public_event.start + timedelta(days=30),
        )

        assert new_event.invitations.count() == 0
        assert new_event.tokens.count() == 0

    def test_duplicate_event_negative_delta(self, public_event: Event) -> None:
        """Test that duplicating to an earlier date works correctly."""
        new_start = public_event.start - timedelta(days=7)

        new_event = event_service.duplicate_event(
            template_event=public_event,
            new_name="Earlier Event",
            new_start=new_start,
        )

        assert new_event.start == new_start
        # End should also be shifted backward
        expected_end = public_event.end - timedelta(days=7)
        assert new_event.end == expected_end

    def test_duplicate_event_preserves_event_series(self, event: Event) -> None:
        """Test that event_series reference is preserved."""
        assert event.event_series is not None

        new_event = event_service.duplicate_event(
            template_event=event,
            new_name="Duplicated Series Event",
            new_start=event.start + timedelta(days=30),
        )

        assert new_event.event_series == event.event_series

    def test_duplicate_event_slug_collision_uses_date(self, organization: Organization) -> None:
        """Test that duplicating with same name generates slug with date suffix."""
        from django.utils import timezone

        # Create an event - slug will be auto-generated as "weekly-reading-circle"
        template_event = Event.objects.create(
            organization=organization,
            name="Weekly Reading Circle",
            start=timezone.now() + timedelta(days=7),
            end=timezone.now() + timedelta(days=7, hours=2),
        )
        base_slug = template_event.slug
        assert base_slug == "weekly-reading-circle"

        # Duplicate with the same name - should get date-based slug
        new_start = template_event.start + timedelta(days=7)
        new_event = event_service.duplicate_event(
            template_event=template_event,
            new_name=template_event.name,
            new_start=new_start,
        )

        expected_date = new_start.strftime("%Y-%m-%d")
        assert new_event.slug == f"{base_slug}-{expected_date}"

        # Duplicate again with a different date - should also get a date-based slug
        third_start = template_event.start + timedelta(days=14)
        third_event = event_service.duplicate_event(
            template_event=template_event,
            new_name=template_event.name,
            new_start=third_start,
        )

        third_date = third_start.strftime("%Y-%m-%d")
        assert third_event.slug == f"{base_slug}-{third_date}"
        assert third_event.slug != new_event.slug

    def test_duplicate_event_shifts_apply_before(self, organization: Organization) -> None:
        """Test that apply_before deadline is shifted correctly when duplicating."""
        original_start = timezone.now()
        original_apply_before = original_start - timedelta(days=2)

        template = Event.objects.create(
            organization=organization,
            name="Application Deadline Event",
            start=original_start,
            end=original_start + timedelta(hours=3),
            apply_before=original_apply_before,
            requires_ticket=False,
        )

        # Shift by 14 days
        new_start = original_start + timedelta(days=14)
        new_event = event_service.duplicate_event(
            template_event=template,
            new_name="Shifted Event",
            new_start=new_start,
        )

        assert new_event.apply_before == original_apply_before + timedelta(days=14)

    def test_duplicate_event_handles_null_apply_before(self, public_event: Event) -> None:
        """Test that duplicating an event without apply_before works correctly."""
        assert public_event.apply_before is None

        new_event = event_service.duplicate_event(
            template_event=public_event,
            new_name="Duplicated Event",
            new_start=public_event.start + timedelta(days=30),
        )

        assert new_event.apply_before is None

    def test_duplicate_event_copies_extended_fields(self, organization: Organization) -> None:
        """Test that visibility_settings, requires_full_profile, and other extended fields are copied."""
        from events.models.mixins import ResourceVisibility

        template = Event.objects.create(
            organization=organization,
            name="Extended Event",
            start=timezone.now(),
            visibility_settings={
                "address_visibility": ResourceVisibility.ATTENDEES_ONLY.value,
                "show_pronoun_distribution": True,
            },
            requires_full_profile=True,
            max_tickets_per_user=5,
            location_maps_url="https://maps.example.com/place",
            location_maps_embed="https://www.google.com/maps/embed?pb=example",
        )

        new_event = event_service.duplicate_event(
            template_event=template,
            new_name="Copy",
            new_start=template.start + timedelta(days=1),
        )

        assert new_event.visibility_settings["address_visibility"] == ResourceVisibility.ATTENDEES_ONLY.value
        assert new_event.visibility_settings["show_pronoun_distribution"] is True
        assert new_event.requires_full_profile is True
        assert new_event.max_tickets_per_user == 5
        assert new_event.location_maps_url == "https://maps.example.com/place"
        assert new_event.location_maps_embed == "https://www.google.com/maps/embed?pb=example"


class TestCreateInvitationRequest:
    """Tests for create_invitation_request service function."""

    def test_create_invitation_request_success(self, public_event: Event, public_user: RevelUser) -> None:
        """Test successful creation of invitation request."""
        request = event_service.create_invitation_request(public_event, public_user, message="Please invite me!")

        assert request.event == public_event
        assert request.user == public_user
        assert request.message == "Please invite me!"
        assert request.status == EventInvitationRequest.InvitationRequestStatus.PENDING

    def test_create_invitation_request_rejects_when_not_accepting(
        self, public_event: Event, public_user: RevelUser
    ) -> None:
        """Test that request fails when event doesn't accept invitation requests."""
        from ninja.errors import HttpError

        public_event.accept_invitation_requests = False
        public_event.save()

        with pytest.raises(HttpError) as exc_info:
            event_service.create_invitation_request(public_event, public_user)

        assert exc_info.value.status_code == 400
        assert "does not accept invitation requests" in str(exc_info.value.message)

    def test_create_invitation_request_rejects_when_already_invited(
        self, public_event: Event, public_user: RevelUser
    ) -> None:
        """Test that request fails when user is already invited."""
        from ninja.errors import HttpError

        EventInvitation.objects.create(event=public_event, user=public_user)

        with pytest.raises(HttpError) as exc_info:
            event_service.create_invitation_request(public_event, public_user)

        assert exc_info.value.status_code == 400
        assert "already invited" in str(exc_info.value.message)

    def test_create_invitation_request_rejects_when_pending_request_exists(
        self, public_event: Event, public_user: RevelUser
    ) -> None:
        """Test that request fails when user already has a pending request."""
        from ninja.errors import HttpError

        EventInvitationRequest.objects.create(
            event=public_event, user=public_user, status=EventInvitationRequest.InvitationRequestStatus.PENDING
        )

        with pytest.raises(HttpError) as exc_info:
            event_service.create_invitation_request(public_event, public_user)

        assert exc_info.value.status_code == 400
        assert "already requested" in str(exc_info.value.message)

    def test_create_invitation_request_rejects_after_deadline(
        self, public_event: Event, public_user: RevelUser
    ) -> None:
        """Test that request fails when application deadline has passed."""
        from ninja.errors import HttpError

        public_event.apply_before = timezone.now() - timedelta(hours=1)
        public_event.save()

        with pytest.raises(HttpError) as exc_info:
            event_service.create_invitation_request(public_event, public_user)

        assert exc_info.value.status_code == 400
        assert "deadline has passed" in str(exc_info.value.message)

    def test_create_invitation_request_allows_before_deadline(
        self, public_event: Event, public_user: RevelUser
    ) -> None:
        """Test that request succeeds when deadline hasn't passed yet."""
        public_event.apply_before = timezone.now() + timedelta(hours=1)
        public_event.save()

        request = event_service.create_invitation_request(public_event, public_user)

        assert request.event == public_event
        assert request.user == public_user

    def test_create_invitation_request_allows_when_no_deadline_and_event_in_future(
        self, public_event: Event, public_user: RevelUser
    ) -> None:
        """Test that request succeeds when no deadline is set and event is in the future."""
        public_event.apply_before = None
        public_event.save()

        request = event_service.create_invitation_request(public_event, public_user)

        assert request.event == public_event
        assert request.user == public_user

    def test_create_invitation_request_rejected_when_event_start_passed(
        self, public_event: Event, public_user: RevelUser
    ) -> None:
        """Test that request fails when apply_before is None but event start has passed."""
        public_event.apply_before = None
        public_event.start = timezone.now() - timedelta(hours=1)
        public_event.end = timezone.now() + timedelta(hours=23)
        public_event.save()

        with pytest.raises(HttpError) as exc_info:
            event_service.create_invitation_request(public_event, public_user)

        assert exc_info.value.status_code == 400
        assert "deadline" in str(exc_info.value.message).lower()


def test_duplicate_event_copies_schedule_verbatim(event: Event) -> None:
    """Assert that duplicate_event copies the schedule field without modification.

    Schedule sessions use relative offsets (offset_minutes, duration_minutes), so
    no date-shifting is needed and the copied list must match the original exactly.
    """
    event.schedule = [
        {"title": "Arrival", "offset_minutes": 0},
        {"title": "Workshop", "offset_minutes": 60, "duration_minutes": 90, "is_required": True},
    ]
    event.save(update_fields=["schedule"])

    new_event = duplicate_event(
        template_event=event,
        new_name="Copy",
        new_start=timezone.now() + timedelta(days=30),
    )
    # Relative offsets => identical schedule, no date shift.
    assert new_event.schedule == event.schedule
