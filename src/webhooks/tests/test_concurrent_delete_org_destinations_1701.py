"""Creating a destination for an organization deleted after it was loaded answers 404 (#1701)."""

import pytest
from django.http import Http404

from events.models import Organization
from webhooks.models import Destination
from webhooks.service import org_destinations
from webhooks.tests.helpers import make_destination

pytestmark = pytest.mark.django_db

URL = "https://discord.com/api/webhooks/111/AAAAsecretAAAA"


def test_create_destination_for_a_deleted_organization_answers_404(organization: Organization) -> None:
    """The caller keeps the stale organization; the locked re-read finds the row gone."""
    Organization.objects.filter(pk=organization.pk).delete()

    with pytest.raises(Http404):
        org_destinations.create_destination(
            organization,
            name="n",
            provider=Destination.Provider.DISCORD,
            event_types=["ticket.sold"],
            credentials={"url": URL},
        )

    assert Destination.objects.count() == 0


def test_update_of_a_destination_under_owner_review_answers_404_when_the_organization_is_deleted(
    organization: Organization,
) -> None:
    """The owner-review check re-reads the organization; a cascade delete in between answers 404, not 500."""
    destination = make_destination(scope=Destination.Scope.ORGANIZATION, organization=organization)
    org_destinations.disable_for_ownership_transfer(organization)
    stale = Destination.objects.get(pk=destination.pk)
    Organization.objects.filter(pk=organization.pk).delete()

    with pytest.raises(Http404):
        org_destinations.update_destination(stale, name="late", actor=None)
