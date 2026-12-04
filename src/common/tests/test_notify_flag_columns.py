"""Phase 2 of the retirement of the SiteSettings ``notify_*`` flags (#1705, migration common/0029)."""

import pytest
from django.db import connection

from common.models import SiteSettings

FLAGS = ("notify_user_joined", "notify_guest_user_joined", "notify_organization_created")
TABLES = ("common_sitesettings", "common_historicalsitesettings")


def test_model_no_longer_has_the_flags() -> None:
    names = {f.name for f in SiteSettings._meta.get_fields()}
    assert names.isdisjoint(FLAGS)


@pytest.mark.django_db
@pytest.mark.parametrize("table", TABLES)
def test_columns_are_dropped(table: str) -> None:
    """Migration common/0029 drops the columns from both tables."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = %s AND column_name = ANY(%s)",
            [table, list(FLAGS)],
        )
        assert cursor.fetchall() == []


@pytest.mark.django_db
def test_new_code_can_save_site_settings() -> None:
    """Saving works, including the history row, with the columns gone."""
    site = SiteSettings.get_solo()
    site.data_retention_days = 41
    site.save()
    assert SiteSettings.objects.get(pk=site.pk).data_retention_days == 41
