from django.apps import AppConfig


class WebhooksConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "webhooks"

    def ready(self) -> None:
        """Register the operator event types in the catalog."""
        import webhooks.catalog_operator  # noqa: F401
