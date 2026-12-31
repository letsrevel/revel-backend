"""Common schemas for the API."""

import datetime
import re
import typing as t

from django.contrib.auth.models import AnonymousUser
from ninja import ModelSchema, Schema
from pydantic import (
    AfterValidator,
    AwareDatetime,
    EmailStr,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic_core import CoreSchema

from common.constants import is_valid_country_code
from common.country import normalize_country_code

from .exceptions import VIESUnavailableCode
from .models import SiteSettings, Tag
from .signing import get_file_url

if t.TYPE_CHECKING:
    from accounts.models import RevelUser


class _NoNul:
    """Refuse a NUL character: PostgreSQL cannot store it, so the write would fail with a 500.

    A pattern on the string itself, because a validator function around it changes the error of a length limit on an
    optional field. The pattern is not in the OpenAPI schema.
    """

    def __get_pydantic_core_schema__(self, source: t.Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        return t.cast(CoreSchema, {**handler(source), "pattern": r"^[^\x00]*$"})

    def __get_pydantic_json_schema__(self, schema: CoreSchema, handler: GetJsonSchemaHandler) -> dict[str, t.Any]:
        json_schema = handler(schema)
        json_schema.pop("pattern", None)
        return json_schema


NoNul = _NoNul()
StrippedString = t.Annotated[str, StringConstraints(strip_whitespace=True), NoNul]
OneToSixtyFourString = t.Annotated[str, StringConstraints(min_length=1, max_length=64, strip_whitespace=True)]
OneToOneFiftyString = t.Annotated[str, StringConstraints(min_length=1, max_length=150, strip_whitespace=True)]

# Reusable annotated type for vat_country_code fields (ISO 3166-1 alpha-2, uppercased, stripped).
# Has min_length=2 — use for create schemas where the field is required.
# For update schemas (BillingInfoSchemaMixin), the field allows empty string to clear the value,
# so the mixin uses its own annotation without min_length.
VATCountryCode = t.Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=2, max_length=2)]


def _check_utc_offset(v: datetime.datetime) -> datetime.datetime:
    """Refuse a UTC offset Postgres cannot store (it accepts at most +/-15:59:59)."""
    offset = v.utcoffset()
    if offset is None or abs(offset) >= datetime.timedelta(hours=16):
        raise ValueError("UTC offset must be less than 16 hours")
    return v


# AwareDatetime for client-supplied values (query params and bodies): pydantic accepts offsets
# that Postgres rejects, which is a 500 (#1927).
OffsetBoundedDatetime = t.Annotated[AwareDatetime, AfterValidator(_check_utc_offset)]
VatExemptionReason = t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)]


def viewer_from_context(context: t.Any) -> "RevelUser | AnonymousUser":
    """Resolve the requesting user from a django-ninja resolver context.

    Schemas are also built outside a request — ``Schema.from_orm(...)`` in
    services, Celery tasks and email rendering — and ninja passes those callers
    no context at all. Reading ``context["request"].user`` directly would raise
    there, so visibility-gating resolvers use this instead and treat a
    context-less call as anonymous: the gate fails closed rather than crashing
    or over-disclosing.

    Args:
        context: The resolver context ninja hands to ``resolve_*`` methods, or
            ``None`` when the schema is built outside a request.

    Returns:
        The authenticated user, or ``AnonymousUser`` when there is none.
    """
    request = context.get("request") if context else None
    user = getattr(request, "user", None)
    return user if user is not None else AnonymousUser()


def validate_country_code(v: str | None) -> str | None:
    """Validate a country code is a valid ISO 3166-1 alpha-2 code.

    Accepts empty string (no country set) and None (field not provided).
    Use as a field_validator for vat_country_code fields.
    """
    if v is not None and v and not is_valid_country_code(v):
        raise ValueError(f"Invalid ISO 3166-1 alpha-2 country code: {v}")
    return v


class StructuredBillingAddressMixin(Schema):
    """The six structured ``billing_*`` address fields (EN 16931), blank by default."""

    billing_address_line1: t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)] = ""
    billing_address_line2: t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)] = ""
    billing_postal_code: t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=20)] = ""
    billing_city: t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    billing_subdivision: t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    billing_country_code: t.Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, max_length=2)] = ""

    @field_validator("billing_country_code")
    @classmethod
    def validate_billing_country_code(cls, v: str) -> str:
        """Validate billing_country_code (ISO 3166-1 alpha-2 or empty); the VAT prefix ``EL`` becomes ``GR``."""
        return validate_country_code(normalize_country_code(v)) or ""


class BillingInfoSchemaMixin(StructuredBillingAddressMixin):
    """Shared billing info fields for update schemas (org and user).

    All fields default to empty string. Use ``model_dump(exclude_unset=True)``
    in controllers to distinguish "not sent" from "sent as empty".
    The conflict check between vat_country_code and vat_id prefix
    must be done at the controller level (needs DB state).
    """

    vat_country_code: t.Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, max_length=2)] = ""
    billing_name: t.Annotated[str, StringConstraints(strip_whitespace=True)] = ""
    billing_address: str = ""
    billing_email: str = ""

    @field_validator("vat_country_code")
    @classmethod
    def validate_vat_country_code(cls, v: str) -> str:
        """Validate vat country code is a valid ISO 3166-1 alpha-2 code or empty (``EL`` stays: VAT prefix)."""
        return validate_country_code(v) or ""

    @field_validator("billing_email")
    @classmethod
    def validate_billing_email(cls, v: str) -> str:
        """Allow empty string (clear email) but reject invalid emails."""
        if v:
            # Delegate to pydantic's email validation
            from pydantic import TypeAdapter

            TypeAdapter(EmailStr).validate_python(v)
        return v


class VATIdUpdateBaseSchema(Schema):
    """Base schema for setting/updating a VAT ID (org or user).

    Validates format (regex) and country prefix (EU member state).
    """

    vat_id: t.Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True)]

    @model_validator(mode="after")
    def validate_vat_id_format(self) -> t.Self:
        """Validate VAT ID format and country prefix."""
        from common.constants import EU_MEMBER_STATES, VAT_ID_PATTERN

        if not re.match(VAT_ID_PATTERN, self.vat_id):
            raise ValueError(
                "VAT ID must start with a 2-letter country code followed by 2-13 alphanumeric characters "
                "(e.g., IT12345678901, DE123456789)."
            )
        country_prefix = self.vat_id[:2]
        if country_prefix not in EU_MEMBER_STATES:
            raise ValueError(f"VAT ID country prefix must be a valid EU member state. Got: {country_prefix}")
        return self


class EmailSchema(Schema):
    """Common schema for email-only requests."""

    email: EmailStr


class BannerSchema(Schema):
    """Active maintenance banner returned in the /version endpoint."""

    message: str
    severity: SiteSettings.BannerSeverity
    scheduled_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None


class FeaturesSchema(Schema):
    """User-facing feature flags so clients can hide gated UI instead of failing on click.

    Reflects the server-side ``FEATURE_*`` settings plus the SiteSettings-driven
    ``referral_applications`` switch and the ``org_webhooks`` flag. Operational flags (``FEATURE_MALWARE_SCAN``,
    ``FEATURE_OBSERVABILITY``) are intentionally omitted — they do not affect what an
    end user sees.
    """

    organization_creation: bool
    telegram: bool
    llm_evaluation: bool
    referral_applications: bool
    #: Whether the OAuth 2.1 / OIDC provider is mounted, so clients can hide the developer
    #: portal and the connected-apps screen instead of linking them at 404s. Credential
    #: presence is the flag (ADR-0008), not a boolean setting.
    oauth_provider: bool
    #: Whether organization webhooks are on (``WEBHOOKS_ORG_ENABLED``), so clients can hide the settings page
    #: instead of linking it at 404s.
    org_webhooks: bool
    #: Whether organization ownership transfer is on (``FEATURE_ORGANIZATION_TRANSFER``), so clients can hide its
    #: entry points instead of linking them at 404s.
    ownership_transfer: bool
    #: Whether staff can open subscriptions on register entries without an account
    #: (``FEATURE_ACCOUNTLESS_SUBSCRIPTIONS``, #1874), so clients can hide that entry point.
    accountless_subscriptions: bool
    #: Whether the MCP server (``POST /mcp``) answers: ``MCP_ENABLED`` and the OAuth provider is on.
    mcp: bool


class SSOProviderSchema(Schema):
    """A configured OpenID Connect login provider (key for URLs, name for the button)."""

    key: str
    name: str


class VersionResponse(Schema):
    version: str
    demo: bool = False
    banner: BannerSchema | None = None
    demo_booking_url: str | None = None
    support_email: str | None = None
    features: FeaturesSchema
    sso_providers: list[SSOProviderSchema]
    turnstile_site_key: str | None = None


class ResponseOk(Schema):
    status: t.Literal["ok"] = "ok"


class ResponseMessage(Schema):
    message: str


class VIESUnavailableErrorSchema(Schema):
    """503 body while VIES is down.

    ``code`` distinguishes "saved, revalidation queued", "saved, unvalidated, client must retry" and
    "refused, nothing saved" (see :class:`common.exceptions.VIESUnavailableCode`).
    """

    detail: str
    code: VIESUnavailableCode


class PreconditionFailedSchema(Schema):
    """412 body when an ``If-Match`` value is stale (see :mod:`common.concurrency`)."""

    detail: str
    code: t.Literal["precondition_failed"]


class ErrorDetail(Schema):
    """The body django-ninja actually renders for a bare ``HttpError``.

    Distinct from :class:`ResponseMessage`: ninja's own handler and this repo's
    ``make_simple_handler``/``make_static_handler`` both emit ``{"detail": ...}``,
    which is also what the frontend's error helpers read.
    """

    detail: str


class ValidationErrorResponse(Schema):
    errors: dict[str, str | list[str]]


class RequestValidationErrorItem(Schema):
    """One entry of django-ninja's request-validation 422 body (a pydantic error, minus ``input``)."""

    type: str
    loc: list[str | int]
    msg: str
    ctx: dict[str, t.Any] | None = None


class RequestValidationError(Schema):
    """The body django-ninja renders when a path/query/body param fails validation.

    ``detail`` is a *list* of error items — structurally incompatible with
    :class:`ErrorDetail`, which is why the two are distinct schemas even though
    they share the key. Declared API-wide on every parameterised operation
    (see ``api.openapi``, #826).
    """

    detail: list[RequestValidationErrorItem]


class TagSchema(ModelSchema):
    class Meta:
        model = Tag
        fields = ("name", "description", "color", "icon")


# --- Stripe Connect Schemas (shared across bounded contexts) ---


class StripeOnboardingLinkSchema(Schema):
    onboarding_url: str


class StripeAccountStatusSchema(Schema):
    is_connected: bool
    charges_enabled: bool = False
    details_submitted: bool = False


class LegalSchema(Schema):
    terms_and_conditions: str
    privacy_policy: str


class ProfilePictureSchemaMixin(Schema):
    """Mixin for schemas that need to resolve profile picture URLs.

    Schemas using this mixin must have access to a RevelUser object
    with a profile_picture field.

    Ninja resolves a schema again when a built one is nested in a response. The object is then
    the schema and not the account, so each resolver keeps the URL that the schema already has.
    """

    profile_picture_url: str | None = None
    profile_picture_thumbnail_url: str | None = None
    profile_picture_preview_url: str | None = None

    @staticmethod
    def resolve_profile_picture_url(obj: "RevelUser | ProfilePictureSchemaMixin") -> str | None:
        """Resolve profile picture to signed URL."""
        if isinstance(obj, ProfilePictureSchemaMixin):
            return obj.profile_picture_url
        return get_file_url(obj.profile_picture)

    @staticmethod
    def resolve_profile_picture_thumbnail_url(obj: "RevelUser | ProfilePictureSchemaMixin") -> str | None:
        """Resolve profile picture thumbnail URL (signed)."""
        if isinstance(obj, ProfilePictureSchemaMixin):
            return obj.profile_picture_thumbnail_url
        return get_file_url(obj.profile_picture_thumbnail)

    @staticmethod
    def resolve_profile_picture_preview_url(obj: "RevelUser | ProfilePictureSchemaMixin") -> str | None:
        """Resolve profile picture preview URL (signed)."""
        if isinstance(obj, ProfilePictureSchemaMixin):
            return obj.profile_picture_preview_url
        return get_file_url(obj.profile_picture_preview)
