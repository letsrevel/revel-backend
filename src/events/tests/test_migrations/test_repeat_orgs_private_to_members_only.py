"""Tests for the 0175 data migration: repeat of 0173 for ``private`` orgs written after it ran (#1886)."""

import importlib
import typing as t

import pytest
from django.apps import apps as django_apps

from accounts.models import RevelUser
from events.models import Organization

pytestmark = pytest.mark.django_db

_migration = importlib.import_module("events.migrations.0175_repeat_orgs_private_to_members_only")
private_orgs_to_members_only = _migration.private_orgs_to_members_only


@pytest.fixture
def org_factory(django_user_model: t.Type[RevelUser]) -> t.Callable[[str, str], Organization]:
    owner = django_user_model.objects.create_user(username="mig2-owner", email="mig2-owner@example.com", password="x")

    def make(slug: str, visibility: str) -> Organization:
        org = Organization.objects.create(name=slug, slug=slug, owner=owner)
        Organization.objects.filter(pk=org.pk).update(visibility=visibility)
        return org

    return make


def test_private_becomes_members_only_and_others_are_untouched(
    org_factory: t.Callable[[str, str], Organization],
) -> None:
    private = org_factory("mig2-private", "private")
    others = {v: org_factory(f"mig2-{v}", v) for v in ("public", "unlisted", "members-only", "staff-only")}
    before = {v: Organization.objects.get(pk=o.pk).updated_at for v, o in others.items()}

    private_orgs_to_members_only(django_apps, None)

    private.refresh_from_db()
    assert private.visibility == "members-only"
    for visibility, org in others.items():
        org.refresh_from_db()
        assert org.visibility == visibility
        assert org.updated_at == before[visibility]


def test_running_twice_is_a_no_op(org_factory: t.Callable[[str, str], Organization]) -> None:
    private = org_factory("mig2-twice", "private")
    private_orgs_to_members_only(django_apps, None)
    private_orgs_to_members_only(django_apps, None)
    private.refresh_from_db()
    assert private.visibility == "members-only"
