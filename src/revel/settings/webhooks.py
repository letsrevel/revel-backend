from decouple import config

# Celery queue that every webhooks.* task is routed to.
WEBHOOKS_QUEUE: str = config("WEBHOOKS_QUEUE", default="celery")
# Days an outbound event (and its deliveries) is kept, whatever its status, before the retention sweep deletes it.
# The sweep uses at least 8 days (webhooks.service.retention.MIN_RETENTION_DAYS).
WEBHOOK_DELIVERY_RETENTION_DAYS: int = config("WEBHOOK_DELIVERY_RETENTION_DAYS", default=30, cast=int)
# Maximum number of webhook destinations one organization can create.
WEBHOOKS_MAX_DESTINATIONS_PER_ORG: int = config("WEBHOOKS_MAX_DESTINATIONS_PER_ORG", default=10, cast=int)
# Whether the generic (customer-supplied URL) provider is offered.
WEBHOOKS_GENERIC_ENABLED: bool = config("WEBHOOKS_GENERIC_ENABLED", default=False, cast=bool)
# Whether operator destinations may target private or loopback addresses (local development only).
WEBHOOKS_ALLOW_PRIVATE_TARGETS: bool = config("WEBHOOKS_ALLOW_PRIVATE_TARGETS", default=False, cast=bool)
