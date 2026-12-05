"""Tests for the ``sync_sales_group`` command (#1723)."""

import pytest
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command

from common.management.commands.sync_sales_group import GROUP_NAME


@pytest.mark.django_db
def test_sales_group_has_no_emaillog_permission() -> None:
    """Email logs can hold sensitive link data, so Sales gets no access until they are redacted."""
    group = Group.objects.create(name=GROUP_NAME)
    # Simulate a group that was synced by an older policy and still holds the permission.
    group.permissions.add(Permission.objects.get(content_type__app_label="common", codename="view_emaillog"))

    call_command("sync_sales_group")

    assert not group.permissions.filter(content_type__model="emaillog").exists()
    # Sanity check: the sync still grants other permissions.
    assert group.permissions.filter(codename="view_sitesettings").exists()
