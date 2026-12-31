import functools
import typing as t

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from ninja_extra.throttling import AnonRateThrottle, UserRateThrottle

# Every throttle below MUST declare its own ``scope``. ninja's throttles key their
# request history in the cache as ``throttle_<scope>_<ident>``, and the base classes
# default to ``scope = "user"`` / ``"anon"``. Without an override, a 25/day throttle
# reads and writes the same bucket as the 100/min default throttle: the short-window
# throttles keep the list trimmed to the last minute, so the long-window limit is
# applied to "requests in the last minute" instead (#936). Only the two default
# throttles keep the base scope, matching ``NINJA_EXTRA["THROTTLE_RATES"]``.


class DisableableThrottleMixin:
    """Mixin that allows throttling to be disabled via settings.

    When settings.DISABLE_THROTTLING is True, all throttle checks pass.
    Useful for load testing environments.
    """

    def allow_request(self, request: HttpRequest) -> bool:
        """Check if the request should be allowed.

        Returns True immediately if throttling is disabled, otherwise
        delegates to the parent throttle class.
        """
        if settings.DISABLE_THROTTLING:
            return True
        return t.cast(bool, super().allow_request(request))  # type: ignore[misc]


class _IPRateThrottle:
    """Key every caller by client IP, authenticated or not.

    A **plain keying mixin**: it deliberately inherits neither ``DisableableThrottleMixin`` nor
    a throttle base, so ``issubclass(cls, DisableableThrottleMixin)`` is False for it and
    ``common/tests/test_throttling.py``'s collector skips it without needing a name-based
    filter. That matters because such a filter is purely lexical: a future *concrete* throttle
    whose name happened to start with an underscore would be dropped from all three #936
    convention tests while inheriting ``scope = "anon"``, i.e. sharing the
    ``AnonDefaultThrottle`` bucket (R-60/R-129). The subclasses below supply the real bases.

    ``AnonRateThrottle.get_cache_key`` returns ``None`` (and ninja's
    ``SimpleRateThrottle.allow_request`` then allows the request unconditionally) as soon as
    ``request.user.is_authenticated``. That is right for a route that is paired with a
    ``UserRateThrottle``. It is wrong where the throttle is the only limit and the caller can
    be signed in without presenting credentials, because ``AuthenticationMiddleware`` sets
    ``request.user`` from a session cookie. This applies to DOT's protocol views (plain Django
    views) and to ninja routes with ``auth=None``. A session cookie must not switch rate
    limiting off, so these throttles key on the client IP.

    ``get_ident`` trusts exactly the last ``X-Forwarded-For`` entry (``NUM_PROXIES = 1``, the
    one Caddy appends), so the bucket cannot be evaded with a forged header.

    Use the stock ``AnonRateThrottle`` keying only where a ``UserRateThrottle`` covers
    signed-in callers on the same route.
    """

    if t.TYPE_CHECKING:
        # Supplied by the ``SimpleRateThrottle`` each subclass mixes in. Declared for mypy
        # only — a real base class here is exactly what this mixin must not have.
        cache_format: str
        scope: str

        def get_ident(self, request: HttpRequest) -> str | None: ...

    def get_cache_key(self, request: HttpRequest) -> str | None:
        """Key on the client IP, skipping the authenticated-user short-circuit."""
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class AnonDefaultThrottle(DisableableThrottleMixin, AnonRateThrottle):
    """Anonymous user default throttle (150 requests/min).

    Sized for SSR page loads (5-8 API calls each) and shared IPs (venue Wi-Fi, carrier NAT).
    """

    rate = "150/min"


class MemberRegisterInviteLookupThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """Register invitation link preview (20 requests/min per client IP, signed in or not).

    Tokens are 256-bit random, so guessing is infeasible; this is defence in depth on an unauthenticated
    token lookup.
    """

    scope = "member_register_invite_lookup"
    rate = "20/min"


class DayMemberPageThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """The pages behind the day member links (60 requests/min per client IP, signed in or not).

    The tokens are signed; this is defence in depth. Sized for many guests behind one venue Wi-Fi.
    """

    scope = "day_member_page"
    rate = "60/min"


class GuestAnswersPageThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """The page behind the guest answers link (60 requests/min per client IP, signed in or not).

    The tokens are signed; this is defence in depth.
    """

    scope = "guest_answers_page"
    rate = "60/min"


class UserDefaultThrottle(DisableableThrottleMixin, UserRateThrottle):
    """Authenticated user default throttle (200 requests/min)."""

    rate = "200/min"


class AuthThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """Authentication endpoint throttle (100 requests/min per client IP, signed in or not)."""

    scope = "auth"
    rate = "100/min"


class MediaValidationThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """Throttle for media validation endpoint called by Caddy (per client IP, signed in or not).

    This is higher than AuthThrottle because:
    1. Caddy is a single IP making all validation requests
    2. A page may load multiple protected images simultaneously
    3. The endpoint is lightweight (HMAC verification only)

    The rate is set to 1000/min to handle burst loading scenarios
    while still providing brute-force protection.
    """

    scope = "media_validation"
    rate = "1000/min"


class UserRegistrationThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """User registration and account-recovery throttle (100 requests/day per client IP, signed in or not)."""

    scope = "user_registration"
    rate = "100/day"


class ReferralApplicationThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """Public referral-program applications (10 requests/day per client IP, signed in or not)."""

    scope = "referral_application"
    rate = "10/day"


class WriteThrottle(DisableableThrottleMixin, UserRateThrottle):
    """Write operation throttle (100 requests/min)."""

    scope = "write"
    rate = "100/min"


class GeoThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """Geolocation endpoint throttle (100 requests/min per client IP, signed in or not)."""

    scope = "geo"
    rate = "100/min"


class QuestionnaireSubmissionThrottle(DisableableThrottleMixin, UserRateThrottle):
    """Questionnaire submission throttle (100 requests/min)."""

    scope = "questionnaire_submission"
    rate = "100/min"


class UserRequestThrottle(DisableableThrottleMixin, UserRateThrottle):
    """User request throttle (100 requests/min)."""

    scope = "user_request"
    rate = "100/min"


class OTPThrottle(DisableableThrottleMixin, UserRateThrottle):
    """TOTP enable/disable verification throttle (100 requests/min per user).

    Pinned separately so raising the user default never loosens the TOTP brute-force ceiling.
    """

    scope = "otp"
    rate = "100/min"


class UserDataExportThrottle(DisableableThrottleMixin, UserRateThrottle):
    """User data export throttle (30 requests/day)."""

    scope = "user_data_export"
    rate = "30/day"


class ExportThrottle(DisableableThrottleMixin, UserRateThrottle):
    """Export generation throttle (1 request/min).

    Exports trigger expensive Celery tasks that generate XLSX files,
    so we limit to 1 per minute per user.
    """

    scope = "export"
    rate = "1/min"


class SendAnnouncementThrottle(DisableableThrottleMixin, UserRateThrottle):
    """Send announcement throttle (25 requests/day).

    Limits how many announcements can be sent per day to prevent
    notification spam to organization members.
    """

    scope = "send_announcement"
    rate = "25/day"


class MemberRegisterBulkInviteThrottle(DisableableThrottleMixin, UserRateThrottle):
    """Bulk member-register invitations (5 requests/day): each call can email the whole register."""

    scope = "member_register_bulk_invite"
    rate = "5/day"


class OrgUserLookupThrottle(DisableableThrottleMixin, UserRateThrottle):
    """Org-admin user lookup by exact email (30 requests/hour per user): an account-existence oracle."""

    scope = "org_user_lookup"
    rate = "30/hour"


class WebhookTestSendThrottle(DisableableThrottleMixin, UserRateThrottle):
    """Webhook destination test sends (10 requests/hour per user): each one makes an outbound request."""

    scope = "webhook_test_send"
    rate = "10/hour"


class WebhookSecretRotateThrottle(DisableableThrottleMixin, UserRateThrottle):
    """Webhook signing secret rotations (5 requests/hour per user): each one starts a 24 h double-signing window."""

    scope = "webhook_secret_rotate"
    rate = "5/hour"


class OAuthTokenThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """OAuth token, revocation, userinfo and registration-management endpoints (60/min per IP)."""

    scope = "oauth_token"
    rate = "60/min"


class OAuthRegistrationThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """RFC 7591 dynamic client registration (10/hour per IP)."""

    scope = "oauth_register"
    rate = "10/hour"


class McpIPThrottle(_IPRateThrottle, DisableableThrottleMixin, AnonRateThrottle):
    """MCP endpoint, before authentication (300/min per IP)."""

    scope = "mcp_ip"
    rate = "300/min"


class McpUserThrottle(DisableableThrottleMixin, UserRateThrottle):
    """MCP tool calls (120/min per user)."""

    scope = "mcp_user"
    rate = "120/min"


# ``BaseThrottle.wait()`` returns None when it cannot compute a delay (no recorded history,
# or ``rate`` unset). One minute is the shortest window any OAuth throttle above uses, so it
# is a safe floor for the RFC 6585 ``Retry-After`` hint rather than omitting the header.
# Only ``None`` falls back: a computed 0.0 is a legitimate "retry now".
_RETRY_AFTER_FALLBACK_SECONDS = 60


def throttled(
    throttle_cls: type[AnonRateThrottle],
) -> t.Callable[[t.Callable[..., HttpResponse]], t.Callable[..., HttpResponse]]:
    """Apply a ninja throttle to a plain Django view.

    DOT's protocol views live outside ninja, so ninja-extra's ``throttle=`` plumbing never
    sees them. The 429 body uses OAuth's own ``slow_down`` error code (RFC 8628 §3.5) rather
    than ninja's ``detail`` shape, because the callers are OAuth clients.

    Args:
        throttle_cls: The throttle class to instantiate per request.

    Returns:
        A view decorator.
    """

    def decorator(view: t.Callable[..., HttpResponse]) -> t.Callable[..., HttpResponse]:
        @functools.wraps(view)
        def wrapped(request: HttpRequest, *args: t.Any, **kwargs: t.Any) -> HttpResponse:
            throttle = throttle_cls()
            if not throttle.allow_request(request):
                wait = throttle.wait()
                response = JsonResponse({"error": "slow_down"}, status=429)
                response["Retry-After"] = str(int(_RETRY_AFTER_FALLBACK_SECONDS if wait is None else wait))
                return response
            return view(request, *args, **kwargs)

        return wrapped

    return decorator
