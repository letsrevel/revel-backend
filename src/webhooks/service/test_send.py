"""Send one test notification to a destination, outside the delivery engine."""

import dataclasses
import uuid

import structlog
from django.conf import settings
from django.utils import timezone

from common.safe_http import SafeHTTPError, safe_request
from webhooks import catalog
from webhooks.models import Destination, OutboundEvent
from webhooks.providers.registry import get_provider
from webhooks.types import InvalidCredentialsError, Outcome

logger = structlog.get_logger(__name__)

TEST_TYPE = "test.ping"
TEST_MESSAGE = "Test notification from Revel"


@dataclasses.dataclass(frozen=True)
class TestResult:
    """The result of a test send. ``error_class`` is a class name or ``http_<status>``, never a message or URL."""

    __test__ = False  # Not a pytest class.

    ok: bool
    error_class: str = ""
    status: int | None = None


def send_test(destination: Destination, *, total_timeout: float | None = None) -> TestResult:
    """Send a ``test.ping`` to the destination now.

    No delivery row is written and no failure counter changes. The request uses the safe HTTP client with its
    default time budget. ``total_timeout`` (seconds) can only lower that budget.
    The result and the logs never hold a URL, a token or a body.
    """
    if destination.provider == Destination.Provider.GENERIC and not settings.WEBHOOKS_GENERIC_ENABLED:
        return TestResult(ok=False, error_class="ProviderDisabled")
    event = OutboundEvent(type=TEST_TYPE, payload={"message": TEST_MESSAGE}, created_at=timezone.now())
    try:
        provider = get_provider(destination.provider)
        item = catalog.render(event, destination)
        request = provider.build_requests(destination.get_credentials(), [(uuid.uuid4(), item)])[0]
        allow_private = bool(
            settings.WEBHOOKS_ALLOW_PRIVATE_TARGETS
            and destination.scope == Destination.Scope.OPERATOR
            and destination.provider != Destination.Provider.GENERIC
        )
        response = safe_request(
            "POST",
            request.url,
            headers=request.headers,
            content=request.body,
            allowed_hosts=request.allowed_hosts,
            path_pattern=request.path_pattern,
            allow_private=allow_private,
            total_timeout=total_timeout,
        )
        classified = provider.classify(response.status_code, response.headers, response.body)
    except (SafeHTTPError, InvalidCredentialsError, ValueError, KeyError, TypeError) as exc:
        logger.info("webhooks_test_send_failed", destination_id=str(destination.pk), error_class=type(exc).__name__)
        return TestResult(ok=False, error_class=type(exc).__name__)
    if classified.outcome is Outcome.SUCCESS:
        return TestResult(ok=True, status=response.status_code)
    return TestResult(ok=False, error_class=f"http_{response.status_code}", status=response.status_code)
