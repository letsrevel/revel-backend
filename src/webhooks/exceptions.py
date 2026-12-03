"""Errors raised by the organization webhook services. The API maps each to a 400 with a stable ``code``."""


class WebhookError(Exception):
    """Base class. ``code`` is the stable machine-readable code in the API body."""

    code: str = "webhook_error"
    status: int = 400


class DestinationLimitError(WebhookError):
    """The organization already has the maximum number of destinations."""

    code = "destination_limit_reached"


class InvalidEventTypesError(WebhookError):
    """An event type is unknown or not subscribable by an organization."""

    code = "invalid_event_types"


class CredentialsCheckUnavailableError(WebhookError):
    """The provider could not be reached to check the credentials (Pushover online check)."""

    code = "credentials_check_unavailable"
    status = 503


class ProviderMismatchError(WebhookError):
    """The submitted credentials are for another provider than the destination's."""

    code = "provider_mismatch"


class DestinationChangedError(WebhookError):
    """Another request changed the destination's credentials while this update ran."""

    code = "destination_changed"
    status = 409


class DisabledByOperatorError(WebhookError):
    """A Revel admin disabled the destination. Only a Revel admin can enable it again."""

    code = "disabled_by_operator"
