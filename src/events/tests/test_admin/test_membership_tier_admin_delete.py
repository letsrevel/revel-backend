"""The Django admin names the ticket tiers that a membership tier delete pauses (#1823)."""

import typing as t

import pytest
from django.contrib import admin
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory

from accounts.models import RevelUser
from events.admin.organization import MembershipTierAdmin
from events.models import Event, MembershipTier, Organization, TicketTier

pytestmark = pytest.mark.django_db


def _request(superuser: RevelUser) -> t.Any:
    request: t.Any = RequestFactory().post("/")
    request.user = superuser
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


def _ticket_tier(event: Event, name: str, *restricted_to: MembershipTier) -> TicketTier:
    ticket_tier = TicketTier.objects.create(event=event, name=name, payment_method=TicketTier.PaymentMethod.FREE)
    ticket_tier.restricted_to_membership_tiers.set(restricted_to)
    return ticket_tier


def test_admin_delete_names_the_paused_ticket_tiers(
    superuser: RevelUser, organization: Organization, event: Event
) -> None:
    tier = MembershipTier.objects.create(organization=organization, name="Gold")
    other = MembershipTier.objects.create(organization=organization, name="Silver")
    paused = _ticket_tier(event, "Gold only", tier)
    kept = _ticket_tier(event, "Gold or Silver", tier, other)
    request = _request(superuser)

    MembershipTierAdmin(MembershipTier, admin.site).delete_model(request, tier)

    warnings = [str(m) for m in get_messages(request)]
    assert len(warnings) == 1
    assert f"{event.name}: {paused.name}" in warnings[0]
    assert kept.name not in warnings[0]
    paused.refresh_from_db()
    assert paused.sales_paused is True
    assert not MembershipTier.objects.filter(pk=tier.pk).exists()


def test_admin_delete_without_sole_restricted_tiers_sends_no_warning(
    superuser: RevelUser, organization: Organization, event: Event
) -> None:
    tier = MembershipTier.objects.create(organization=organization, name="Gold")
    other = MembershipTier.objects.create(organization=organization, name="Silver")
    _ticket_tier(event, "Gold or Silver", tier, other)
    request = _request(superuser)

    MembershipTierAdmin(MembershipTier, admin.site).delete_model(request, tier)

    assert list(get_messages(request)) == []
    assert not MembershipTier.objects.filter(pk=tier.pk).exists()
