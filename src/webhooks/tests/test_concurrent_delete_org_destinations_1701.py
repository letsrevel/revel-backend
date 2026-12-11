"""Creating a destination for an organization deleted after it was loaded answers 404 (#1701)."""

import pytest
from django.http import Http404

from events.models import Organization
from webhooks.models import Destination
from webhooks.service import org_destinations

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
