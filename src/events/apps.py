from django.apps import AppConfig


class EventsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "events"

    def ready(self) -> None:
        """Run startup-time side effects for the events app.

        Imports the signal handlers and the system checks (their ``@register()`` runs on import) and
        installs the per-app exception handlers on the global Ninja API, and registers the post-deploy
        tasks. The Celery tasks live in the ``events.tasks`` package and are registered via Celery
        autodiscovery, so they need no manual import here.

        Returns:
            None: Performs registration side effects only.
        """
        from . import checks, signals  # noqa: F401
        from .exception_handlers import register as register_exception_handlers

        register_exception_handlers()

        from common.service.stripe_connect_service import register_stripe_status_listener

        from .models import Organization
        from .service.stripe_status import on_organization_stripe_status_changed

        register_stripe_status_listener(Organization, on_organization_stripe_status_changed)

        from common.fields import register_markdown_json_list

        from .models import Event, EventSeries, TicketTier

        register_markdown_json_list(Event, "schedule", "description")
        for model in (Event, EventSeries, Organization):
            register_markdown_json_list(model, "faq", "answer")
        register_markdown_json_list(Event, "checkboxes", "text")
        register_markdown_json_list(TicketTier, "checkboxes", "text")

        from .post_deploy import register_post_deploy_tasks

        register_post_deploy_tasks()
