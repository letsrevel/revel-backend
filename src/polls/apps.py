from django.apps import AppConfig


class PollsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "polls"

    def ready(self) -> None:
        """Import signal receivers and register the per-app exception handlers."""
        import polls.signals  # noqa: F401  (registers receivers)
        from polls.exception_handlers import register as register_exception_handlers

        register_exception_handlers()

        from events.service.organization_service.membership_tier_delete import (
            TierDeleteParticipant,
            register_tier_delete_participant,
        )
        from polls.service.tier_delete import lock_polls_for_tier_delete, narrow_polls_for_tier_delete

        # A membership tier delete must not open a poll that only that tier limits (#1838).
        register_tier_delete_participant(
            TierDeleteParticipant(lock=lock_polls_for_tier_delete, narrow=narrow_polls_for_tier_delete)
        )
