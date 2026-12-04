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
    # DROP COLUMN takes an ACCESS EXCLUSIVE lock. Fail fast instead of queueing every reader of the table behind it.
    drops = "\n".join(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {flag};" for table in TABLES for flag in FLAGS)
    return f"SET LOCAL lock_timeout = '5s';\n{drops}"


def _restore_sql() -> str:
    """Add the columns back as 0028 left them. The values are not restored: every row reads false."""
    return "\n".join(
        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {flag} boolean NOT NULL DEFAULT false;"
        for table in TABLES
        for flag in FLAGS
    )


class Migration(migrations.Migration):
    dependencies = [
        ("common", "0028_retire_sitesettings_notify_flags"),
    ]

    operations = [
        # The reverse restores the schema (so 0028 and older stay consistent), not the data: values come back false.
        migrations.RunSQL(sql=_drop_sql(), reverse_sql=_restore_sql()),
    ]
