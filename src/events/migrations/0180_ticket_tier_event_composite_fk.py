from django.db import migrations, models

# Composite FK (tier_id, event_id) -> tickettier (id, event_id): the database rejects a ticket whose
# tier belongs to another event (#1967). Django 5.2 has no composite FK, so it is raw SQL.
# NOT VALID first (short lock), VALIDATE in a separate step. Deferred so a multi-row write may
# pass through an intermediate state. Default NO ACTION: cascade deletes are unaffected.
# Pre-flight (must be 0): Ticket.objects.exclude(tier__event_id=F("event_id")).count()
# Every step is safe to re-run, with one exception: if the CONCURRENTLY index build was interrupted, it
# leaves an INVALID index that IF NOT EXISTS skips. Then run
# DROP INDEX CONCURRENTLY IF EXISTS unique_tickettier_id_event; and run migrate again.


class Migration(migrations.Migration):
    # Not atomic: ADD ... NOT VALID takes its locks briefly and commits, so the long VALIDATE scan
    # runs on its own and does not block ticket writes (old web/celery keep inserting during a rollout).
    atomic = False

    dependencies = [
        ("events", "0179_ticket_sale_source_invitation_comp"),
    ]

    operations = [
        # Unique index first, built CONCURRENTLY (no long lock on tickettier), then attached as a
        # constraint. Every step is idempotent, so a failed run (VALIDATE found a bad row, or the
        # process died) is fixed by repairing the data and running `migrate` again.
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS unique_tickettier_id_event "
                        "ON events_tickettier (id, event_id);"
                    ),
                    reverse_sql="DROP INDEX IF EXISTS unique_tickettier_id_event;",
                ),
                migrations.RunSQL(
                    sql=(
                        "DO $$ BEGIN "
                        "IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'unique_tickettier_id_event' "
                        "AND conrelid = 'events_tickettier'::regclass) THEN "
                        "ALTER TABLE events_tickettier ADD CONSTRAINT unique_tickettier_id_event "
                        "UNIQUE USING INDEX unique_tickettier_id_event; "
                        "END IF; END $$;"
                    ),
                    reverse_sql="ALTER TABLE events_tickettier DROP CONSTRAINT IF EXISTS unique_tickettier_id_event;",
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="tickettier",
                    constraint=models.UniqueConstraint(fields=("id", "event"), name="unique_tickettier_id_event"),
                ),
            ],
        ),
        migrations.RunSQL(
            sql=(
                "DO $$ BEGIN "
                "IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ticket_tier_event_match' "
                "AND conrelid = 'events_ticket'::regclass) THEN "
                "ALTER TABLE events_ticket ADD CONSTRAINT ticket_tier_event_match "
                "FOREIGN KEY (tier_id, event_id) REFERENCES events_tickettier (id, event_id) "
                "DEFERRABLE INITIALLY DEFERRED NOT VALID; "
                "END IF; END $$;"
            ),
            reverse_sql="ALTER TABLE events_ticket DROP CONSTRAINT IF EXISTS ticket_tier_event_match;",
        ),
        migrations.RunSQL(
            sql="ALTER TABLE events_ticket VALIDATE CONSTRAINT ticket_tier_event_match;",
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
