from django.db import migrations, models

# Composite FK (tier_id, event_id) -> tickettier (id, event_id): the database rejects a ticket whose
# tier belongs to another event (#1967). Django 5.2 has no composite FK, so it is raw SQL.
# NOT VALID first (short lock), VALIDATE in a separate step. Deferred so a multi-row write may
# pass through an intermediate state. Default NO ACTION: cascade deletes are unaffected.
# Pre-flight (must be 0): Ticket.objects.exclude(tier__event_id=F("event_id")).count()


class Migration(migrations.Migration):
    # Not atomic: ADD ... NOT VALID takes its locks briefly and commits, so the long VALIDATE scan
    # runs on its own and does not block ticket writes (old web/celery keep inserting during a rollout).
    atomic = False

    dependencies = [
        ("events", "0179_ticket_sale_source_invitation_comp"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="tickettier",
            constraint=models.UniqueConstraint(fields=("id", "event"), name="unique_tickettier_id_event"),
        ),
        migrations.RunSQL(
            sql=(
                "ALTER TABLE events_ticket ADD CONSTRAINT ticket_tier_event_match "
                "FOREIGN KEY (tier_id, event_id) REFERENCES events_tickettier (id, event_id) "
                "DEFERRABLE INITIALLY DEFERRED NOT VALID;"
            ),
            reverse_sql="ALTER TABLE events_ticket DROP CONSTRAINT ticket_tier_event_match;",
        ),
        migrations.RunSQL(
            sql="ALTER TABLE events_ticket VALIDATE CONSTRAINT ticket_tier_event_match;",
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
