"""API schemas for the organization webhook destinations.

Credentials are write-only: no response schema has a credentials field.
"""

import typing as t
import zoneinfo
from uuid import UUID

from ninja import Field, FilterSchema, ModelSchema, Schema
from pydantic import AwareDatetime, field_validator

from webhooks.attendee_names import attendee_names_terms_current
from webhooks.models import DeliveryStatus, Destination


class DiscordCredentialsIn(Schema):
    """Discord webhook credentials."""

    provider: t.Literal["discord"]
    url: str
    thread_id: str | None = None


class SlackCredentialsIn(Schema):
    """Slack incoming-webhook credentials."""

    provider: t.Literal["slack"]
    url: str


class GenericCredentialsIn(Schema):
    """Generic signed webhook credentials. Revel makes the signing secret: it cannot be sent."""

    provider: t.Literal["generic"]
    url: str


class PushoverCredentialsIn(Schema):
    """Pushover credentials."""

    provider: t.Literal["pushover"]
    app_token: str
    user_key: str
    priority: int = Field(0, ge=-2, le=1)


class DiscordCredentialsPatch(Schema):
    """Partial Discord credentials: a field left out (or null) keeps the stored value."""

    provider: t.Literal["discord"]
    url: str | None = None
    thread_id: str | None = Field(
        default=None, description='Null or absent: unchanged. An empty string "" removes the stored thread id.'
    )


class SlackCredentialsPatch(Schema):
    """Partial Slack credentials: a field left out keeps the stored value."""

    provider: t.Literal["slack"]
    url: str | None = None


class GenericCredentialsPatch(Schema):
    """Partial generic credentials: a field left out keeps the stored value."""

    provider: t.Literal["generic"]
    url: str | None = None


class PushoverCredentialsPatch(Schema):
    """Partial Pushover credentials: a field left out keeps the stored value."""

    provider: t.Literal["pushover"]
    app_token: str | None = None
    user_key: str | None = None
    priority: int | None = Field(None, ge=-2, le=1)


CredentialsIn = t.Annotated[
    DiscordCredentialsIn | SlackCredentialsIn | PushoverCredentialsIn | GenericCredentialsIn,
    Field(discriminator="provider"),
]
CredentialsPatch = t.Annotated[
    DiscordCredentialsPatch | SlackCredentialsPatch | PushoverCredentialsPatch | GenericCredentialsPatch,
    Field(discriminator="provider"),
]


def credentials_dict(credentials: Schema) -> dict[str, t.Any]:
    """Return the provider credential keys of a credentials schema (no ``provider``, no unset values)."""
    return credentials.model_dump(exclude={"provider"}, exclude_none=True)


def validate_timezone(value: str | None) -> str | None:
    """Check a timezone name against the IANA database (None stays None, "" is the clear of an update)."""
    if value and value not in zoneinfo.available_timezones():
        raise ValueError("Unknown timezone.")
    return value


class DestinationCreateSchema(Schema):
    """Create an organization destination. The provider is taken from ``credentials.provider``."""

    name: str = Field(..., min_length=1, max_length=100, pattern=r"^[^\r\n]*$")
    event_types: list[str] = Field(default_factory=list)
    credentials: CredentialsIn
    summary_cadence: Destination.SummaryCadence = Destination.SummaryCadence.OFF
    summary_hour: int = Field(default=8, ge=0, le=23)
    timezone: str | None = Field(
        default=None, description="IANA name. Default: the timezone of the organization city, else the server one."
    )
    send_empty_summary: bool = False
    include_attendee_names: bool = False
    accept_attendee_names_terms_version: str | None = Field(
        default=None, description="Echo the version of GET attendee-names-terms to turn attendee names on."
    )

    _check_timezone = field_validator("timezone")(validate_timezone)


class DestinationUpdateSchema(Schema):
    """Update a destination. A field left out (or null) is unchanged. The provider cannot change.

    An optional field is cleared with an empty string ``""``: ``timezone`` goes back to the default and the
    Discord ``credentials.thread_id`` is removed.
    """

    name: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^[^\r\n]*$")
    event_types: list[str] | None = None
    credentials: CredentialsPatch | None = None
    summary_cadence: Destination.SummaryCadence | None = None
    summary_hour: int | None = Field(default=None, ge=0, le=23)
    timezone: str | None = Field(
        default=None,
        description=(
            'IANA name. Null or absent: unchanged. An empty string "" resets it to the default: the timezone of the '
            "organization city, else the server one."
        ),
    )
    send_empty_summary: bool | None = None
    include_attendee_names: bool | None = None
    accept_attendee_names_terms_version: str | None = None

    _check_timezone = field_validator("timezone")(validate_timezone)


class DestinationSchema(ModelSchema):
    """A destination. There is no credentials field: ``target_hint`` is a masked label."""

    provider: Destination.Provider
    paused_until: AwareDatetime | None = None
    include_attendee_names: bool = Field(..., alias="include_pii")
    attendee_names_enabled_at: AwareDatetime | None = None
    attendee_names_terms_current: bool = Field(
        default=False,
        description="True when the accepted attendee names terms version is the current one. "
        "When include_attendee_names is true and this is false, names are paused until the terms are accepted again.",
    )
    created_at: AwareDatetime
    updated_at: AwareDatetime

    owner_review_required: bool = Field(
        default=False,
        description="True while an ownership transfer holds the destination for the new owner's review. "
        "Only the owner can enable it then.",
    )

    @staticmethod
    def resolve_owner_review_required(obj: Destination) -> bool:
        """Use the service rule, so the API and the enable check agree."""
        from webhooks.service.destinations import under_owner_review  # Lazy: the service imports schemas.

        return under_owner_review(obj)

    @staticmethod
    def resolve_attendee_names_terms_current(obj: Destination) -> bool:
        """Compare the stored terms version with the current one."""
        return attendee_names_terms_current(obj)

    class Meta:
        model = Destination
        fields = [
            "id",
            "name",
            "provider",
            "event_types",
            "enabled",
            "disabled_reason",
            "owner_review_required",
            "target_hint",
            "consecutive_failures",
            "paused_until",
            "summary_cadence",
            "summary_hour",
            "timezone",
            "send_empty_summary",
            "attendee_names_terms_version",
            "created_at",
            "updated_at",
        ]


class DestinationCreatedSchema(DestinationSchema):
    """The response to a create. ``secret`` is the signing secret of a generic destination. It is shown only here."""

    secret: str | None = Field(
        default=None,
        description="The signing secret of a generic destination. This is the only time it is shown. "
        "Null for other providers.",
    )


class RotatedSecretSchema(Schema):
    """The new signing secret after a rotation. It is shown only in this response."""

    secret: str


class AttendeeNamesTermsSchema(Schema):
    """The terms version an organization must echo to turn attendee names on."""

    version: str
    available: bool = Field(..., description="False until the attendee notice is live: names cannot be turned on.")


class AttendeeNameSharingSchema(Schema):
    """Whether organizations may receive the user's name in webhook messages."""

    shared: bool


class TestSendResultSchema(Schema):
    """Result of a test send. ``error_class`` is a class name or ``http_<status>``, never a message."""

    __test__ = False  # Not a pytest class.

    ok: bool
    error_class: str
    status: int | None = None


class DeliverySchema(Schema):
    """One delivery. It never holds a response body or a remote error text."""

    id: UUID
    event_type: str = Field(..., alias="event.type")
    status: DeliveryStatus
    attempts: int
    last_status: int | None = None
    error_class: str
    duration_ms: int | None = None
    created_at: AwareDatetime
    next_attempt_at: AwareDatetime | None = None


class DeliveryFilterSchema(FilterSchema):
    """Filter the deliveries of a destination."""

    status: DeliveryStatus | None = None
