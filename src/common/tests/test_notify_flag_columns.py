"""Phase 1 of the retirement of the SiteSettings ``notify_*`` flags (#1685, migration common/0028)."""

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
def test_columns_stay_with_a_database_default(table: str) -> None:
    """Old containers still read and write the columns, and new inserts omit them: a default avoids NOT NULL errors."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name, column_default FROM information_schema.columns "
            "WHERE table_name = %s AND column_name = ANY(%s)",
            [table, list(FLAGS)],
        )
        rows = dict(cursor.fetchall())
    assert set(rows) == set(FLAGS)
    assert all(default == "false" for default in rows.values())


@pytest.mark.django_db
def test_new_code_can_save_site_settings() -> None:
    """The model omits the columns; the insert and the history row rely on the database default."""
    site = SiteSettings.get_solo()
    site.data_retention_days = 41
    site.save()
    assert SiteSettings.objects.get(pk=site.pk).data_retention_days == 41
