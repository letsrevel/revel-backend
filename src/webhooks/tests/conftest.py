"""Shared fixtures for the webhooks tests."""

import pytest

from webhooks.models import Destination


@pytest.fixture(autouse=True)
def _no_imported_destinations(request: pytest.FixtureRequest) -> None:
    """Remove destinations that migration 0003 imported from a developer's local env, so tests start empty."""
    marker = request.node.get_closest_marker("django_db")
    if marker is None:
        return
    request.getfixturevalue("transactional_db" if marker.kwargs.get("transaction") else "db")
    Destination.objects.all().delete()
