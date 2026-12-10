"""A discount code that has or had a scope is never org-wide (#1812, #1826)."""

import typing as t
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone
from ninja.errors import HttpError

from events.models import Event, EventSeries, Organization, TicketTier
from events.models.discount_code import DiscountCode
from events.schema import DiscountCodeCreateSchema, DiscountCodeUpdateSchema
from events.service import discount_code_service
from events.service.event_series_service import delete_event_series
from events.service.event_update_service import delete_event

pytestmark = pytest.mark.django_db


def _tier(event: Event, name: str = "T") -> TicketTier:
    return TicketTier.objects.create(event=event, name=name, price=Decimal("10"), currency="EUR")


@pytest.fixture
def other_event(organization: Organization) -> Event:
    return Event.objects.create(organization=organization, name="Other", slug="other-event", start=timezone.now())


@pytest.fixture
def other_tier(other_event: Event) -> TicketTier:
    return _tier(other_event, "Other tier")


def _create(organization: Organization, **extra: t.Any) -> DiscountCode:
    payload = DiscountCodeCreateSchema(
        code="CODE",
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
        **extra,
    )
    return discount_code_service.create_discount_code(organization, payload)


def _update(dc: DiscountCode, **fields: t.Any) -> DiscountCode:
    return discount_code_service.update_discount_code(dc, DiscountCodeUpdateSchema(**fields))


def _raw(
    organization: Organization,
    *,
    events: t.Sequence[Event] = (),
    series: t.Sequence[EventSeries] = (),
    scope_required: bool = False,
) -> DiscountCode:
    code = DiscountCode.objects.create(
        code="RAW",
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
        scope_required=scope_required,
    )
    code.events.set(events)
    code.series.set(series)
    return code


def _assert_not_valid(dc: DiscountCode, tier: TicketTier) -> None:
    with pytest.raises(HttpError) as exc_info:
        discount_code_service.validate_discount_code_anonymous(dc.code, dc.organization, tier)
    assert exc_info.value.status_code == 400


def _assert_valid(dc: DiscountCode, tier: TicketTier) -> None:
    assert discount_code_service.validate_discount_code_anonymous(dc.code, dc.organization, tier).pk == dc.pk


class TestCreateAndUpdate:
    def test_create_with_scope_sets_flag(self, organization: Organization, event: Event) -> None:
        dc = _create(organization, event_ids=[event.pk])

        assert dc.scope_required is True
        assert DiscountCode.objects.get(pk=dc.pk).scope_required is True

    def test_create_without_scope_is_org_wide(
        self, organization: Organization, event: Event, other_tier: TicketTier
    ) -> None:
        dc = _create(organization)

        assert dc.scope_required is False
        _assert_valid(dc, _tier(event))
        _assert_valid(dc, other_tier)

    def test_update_to_non_empty_scope_sets_flag(self, organization: Organization, event: Event) -> None:
        dc = _create(organization)

        updated = _update(dc, event_ids=[event.pk])

        assert updated.scope_required is True

    def test_update_clearing_the_scope_is_org_wide_again(
        self, organization: Organization, event: Event, other_tier: TicketTier
    ) -> None:
        dc = _create(organization, event_ids=[event.pk])
        _assert_not_valid(dc, other_tier)

        updated = _update(dc, event_ids=[], series_ids=None, tier_ids=[])

        assert updated.scope_required is False
        _assert_valid(updated, other_tier)

    def test_scalar_update_keeps_a_valid_nowhere_code_valid_nowhere(
        self, organization: Organization, other_tier: TicketTier
    ) -> None:
        dc = _raw(organization, scope_required=True)

        updated = _update(dc, discount_value=Decimal("20"))

        assert updated.scope_required is True
        _assert_not_valid(updated, other_tier)


class TestDeleteDoesNotWiden:
    def test_event_delete_then_reactivate_stays_valid_nowhere(
        self, organization: Organization, event: Event, other_tier: TicketTier
    ) -> None:
        dc = _create(organization, event_ids=[event.pk])

        delete_event(event)

        dc.refresh_from_db()
        assert dc.is_active is False
        assert dc.scope_required is True
        reactivated = _update(dc, is_active=True)
        assert reactivated.is_active is True
        _assert_not_valid(reactivated, other_tier)

    def test_series_delete_then_reactivate_stays_valid_nowhere(
        self, organization: Organization, event_series: EventSeries, other_tier: TicketTier
    ) -> None:
        dc = _create(organization, series_ids=[event_series.pk])

        delete_event_series(event_series)

        dc.refresh_from_db()
        assert dc.is_active is False
        reactivated = _update(dc, is_active=True)
        _assert_not_valid(reactivated, other_tier)

    def test_old_release_code_is_marked_by_an_event_delete_and_not_widened(
        self, organization: Organization, event: Event, other_tier: TicketTier
    ) -> None:
        dc = _raw(organization, events=[event], scope_required=False)

        delete_event(event)

        dc.refresh_from_db()
        assert dc.scope_required is True
        assert dc.is_active is False
        _assert_not_valid(_update(dc, is_active=True), other_tier)

    def test_old_release_code_is_marked_by_a_series_delete_and_not_widened(
        self, organization: Organization, event_series: EventSeries, other_tier: TicketTier
    ) -> None:
        dc = _raw(organization, series=[event_series], scope_required=False)

        delete_event_series(event_series)

        dc.refresh_from_db()
        assert dc.scope_required is True
        assert dc.is_active is False
        _assert_not_valid(_update(dc, is_active=True), other_tier)

    def test_cascaded_late_link_leaves_a_valid_nowhere_code(
        self, organization: Organization, event_series: EventSeries, other_tier: TicketTier
    ) -> None:
        dc = _raw(organization, series=[event_series], scope_required=True)

        # The link goes away as a cascade would remove it: through the through table.
        DiscountCode.series.through.objects.filter(discountcode_id=dc.pk).delete()

        _assert_not_valid(dc, other_tier)
        DiscountCode.objects.filter(pk=dc.pk).update(is_active=False)
        dc.refresh_from_db()
        with pytest.raises(HttpError):
            discount_code_service._check_scope_applicability(dc, other_tier)

    def test_series_delete_with_a_late_link_keeps_the_code_active_and_valid_nowhere(
        self, organization: Organization, event_series: EventSeries, other_tier: TicketTier
    ) -> None:
        dc = _raw(organization, series=[event_series], scope_required=True)

        # The read under the locks misses the code, as if its link committed just after it.
        with patch("events.service.event_series_service.codes_scoped_to", return_value=DiscountCode.objects.none()):
            delete_event_series(event_series)

        dc.refresh_from_db()
        assert not dc.series.exists()
        assert dc.is_active is True
        assert dc.scope_required is True
        _assert_not_valid(dc, other_tier)


class TestEditIntent:
    """The flag follows what the edit asks for, not a re-read of the links (#1812, #1826)."""

    def test_edit_form_reactivation_with_empty_lists_stays_valid_nowhere(
        self, organization: Organization, other_tier: TicketTier
    ) -> None:
        """The frontend edit form always sends the three scope lists, empty here."""
        dc = _raw(organization, scope_required=True)
        dc.is_active = False
        dc.save(update_fields=["is_active"])

        dc = _update(dc, is_active=True, series_ids=[], event_ids=[], tier_ids=[])

        assert dc.scope_required is True
        _assert_not_valid(dc, other_tier)

    def test_links_cascaded_during_the_edit_do_not_clear_the_flag(
        self, organization: Organization, event: Event, other_tier: TicketTier
    ) -> None:
        """A delete cascades the event link between the edit's read and its write: the edit did not clear it."""
        dc = _raw(organization, events=[event], scope_required=True)
        real_set = discount_code_service._set_m2m_relations

        def cascade_then_set(code: DiscountCode, m2m_data: dict[str, t.Any]) -> None:
            DiscountCode.events.through.objects.filter(discountcode_id=code.pk).delete()
            real_set(code, m2m_data)

        with patch.object(discount_code_service, "_set_m2m_relations", side_effect=cascade_then_set):
            dc = _update(dc, tier_ids=[])

        assert dc.scope_required is True
        _assert_not_valid(dc, other_tier)

    def test_set_scope_required_writes_when_the_instance_is_stale(self, organization: Organization) -> None:
        """The admin passes an instance read before the save: compare with the row, not with the instance."""
        dc = _raw(organization, scope_required=False)
        dc.scope_required = True  # stale: another editor cleared the flag after this read

        discount_code_service.set_scope_required(dc, True)

        dc.refresh_from_db()
        assert dc.scope_required is True
