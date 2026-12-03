"""Retire the SiteSettings ``notify_*`` flags in two phases (#1685).

Phase 1 (this migration, release 3.7.0): the columns stay in the database, and each gets a database default.
Old containers (3.6.x) keep reading and writing them during a rolling deploy or a rollback. New code does not
know the columns, so its inserts (including the history table) rely on the database default and do not fail on
NOT NULL. The fields leave the model state only.

Phase 2 (a later release): drop the columns. It must run after ``webhooks/0003`` has read them, so this
migration depends on it.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("common", "0027_sweep_unreferenced_image_files_periodic_task"),
        # webhooks/0003 reads the three flags once; the state change below must come after it.
        ("webhooks", "0003_import_operator_config"),
    ]

    operations = [
        migrations.AlterField(
            model_name="sitesettings",
            name="notify_user_joined",
            field=models.BooleanField(
                default=False,
                db_default=False,
                help_text="Send a notification when a new registered (non-guest) user joins the platform.",
            ),
        ),
        migrations.AlterField(
            model_name="sitesettings",
            name="notify_guest_user_joined",
            field=models.BooleanField(
                default=False,
                db_default=False,
                help_text="Send a Pushover notification when a new guest user is created (guest RSVP/checkout). Guests never trigger Discord.",
            ),
        ),
        migrations.AlterField(
            model_name="sitesettings",
            name="notify_organization_created",
            field=models.BooleanField(
                default=False, db_default=False, help_text="Send a notification when a new organization is created."
            ),
        ),
        migrations.AlterField(
            model_name="historicalsitesettings",
            name="notify_user_joined",
            field=models.BooleanField(
                default=False,
                db_default=False,
                help_text="Send a notification when a new registered (non-guest) user joins the platform.",
            ),
        ),
        migrations.AlterField(
            model_name="historicalsitesettings",
            name="notify_guest_user_joined",
            field=models.BooleanField(
                default=False,
                db_default=False,
                help_text="Send a Pushover notification when a new guest user is created (guest RSVP/checkout). Guests never trigger Discord.",
            ),
        ),
        migrations.AlterField(
            model_name="historicalsitesettings",
            name="notify_organization_created",
            field=models.BooleanField(
                default=False, db_default=False, help_text="Send a notification when a new organization is created."
            ),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="sitesettings", name="notify_user_joined"),
                migrations.RemoveField(model_name="sitesettings", name="notify_guest_user_joined"),
                migrations.RemoveField(model_name="sitesettings", name="notify_organization_created"),
                migrations.RemoveField(model_name="historicalsitesettings", name="notify_user_joined"),
                migrations.RemoveField(model_name="historicalsitesettings", name="notify_guest_user_joined"),
                migrations.RemoveField(model_name="historicalsitesettings", name="notify_organization_created"),
            ],
        ),
    ]
