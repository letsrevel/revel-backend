"""Phase 2 of the retirement of the SiteSettings ``notify_*`` flags (#1685, #1705).

Migration 0028 (release 3.7.0) already removed the fields from the migration state and gave the columns a
database default. No running code reads or writes the columns now, so this migration drops them from the
database. The state has no such fields, so it uses ``RunSQL`` and not ``RemoveField``.

Rollback to 3.7.x is image-only (3.7.x has no model field for these columns). 3.6.x reads them and needs a restore.
"""

from django.db import migrations

FLAGS = ("notify_user_joined", "notify_guest_user_joined", "notify_organization_created")
TABLES = ("common_sitesettings", "common_historicalsitesettings")


def _drop_sql() -> str:
    return "\n".join(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {flag};" for table in TABLES for flag in FLAGS)


class Migration(migrations.Migration):
    dependencies = [
        ("common", "0028_retire_sitesettings_notify_flags"),
    ]

    operations = [
        # Not reversible: the dropped values cannot come back.
        migrations.RunSQL(sql=_drop_sql(), reverse_sql=migrations.RunSQL.noop),
    ]
