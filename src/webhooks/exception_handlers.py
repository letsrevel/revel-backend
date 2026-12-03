"""Map webhook errors to HTTP responses: 400 with ``{"detail": ..., "code": ...}``."""

import typing as t

from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from ninja import Schema
from ninja.responses import Response

from common.exception_handlers import ExceptionHandler, register_handlers
from webhooks.exceptions import WebhookError
from webhooks.types import InvalidCredentialsError

INVALID_CREDENTIALS_CODE = "invalid_credentials"


class WebhookErrorSchema(Schema):
    """400 body for webhook errors. ``code`` is stable; ``detail`` is translated."""

    detail: str
    code: str


def handle_webhook_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a webhook error (400, or the error's own status).

    Provider messages are plain English, so invalid credentials get a fixed translated message. It never
    holds a secret or provider text.
    """
    if isinstance(exc, InvalidCredentialsError):
        body = WebhookErrorSchema(detail=str(_("The credentials are not valid.")), code=INVALID_CREDENTIALS_CODE)
        status = 400
    else:
        error = t.cast(WebhookError, exc)
        body = WebhookErrorSchema(detail=str(exc) or error.code, code=error.code)
        status = error.status
    return Response(status=status, data=body.model_dump(mode="json"))


HANDLERS: dict[type[Exception], ExceptionHandler] = {
    InvalidCredentialsError: handle_webhook_error,
    WebhookError: handle_webhook_error,
}


def register() -> None:
    """Install the webhook handlers on the global Ninja API (from ``WebhooksConfig.ready``)."""
    from api.api import api  # noqa: PLC0415

    register_handlers(api, HANDLERS)
