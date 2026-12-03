from django.apps import AppConfig


class WebhooksConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "webhooks"

    def ready(self) -> None:
        """Register the operator and organization event types in the catalog and the exception handlers."""
        import webhooks.catalog_operator  # noqa: F401
        import webhooks.catalog_org  # noqa: F401
        from webhooks.exception_handlers import register as register_exception_handlers

        register_exception_handlers()
