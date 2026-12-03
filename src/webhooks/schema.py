"""API schemas for the organization webhook destinations.

Credentials are write-only: no response schema has a credentials field.
"""

import typing as t
from uuid import UUID

from ninja import Field, FilterSchema, ModelSchema, Schema
from pydantic import AwareDatetime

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


class PushoverCredentialsIn(Schema):
    """Pushover credentials."""

    provider: t.Literal["pushover"]
    app_token: str
    user_key: str
    priority: int = Field(0, ge=-2, le=1)


class DiscordCredentialsPatch(Schema):
    """Partial Discord credentials: a field left out keeps the stored value."""

    provider: t.Literal["discord"]
    url: str | None = None
    thread_id: str | None = None


class SlackCredentialsPatch(Schema):
    """Partial Slack credentials: a field left out keeps the stored value."""

    provider: t.Literal["slack"]
    url: str | None = None


class PushoverCredentialsPatch(Schema):
    """Partial Pushover credentials: a field left out keeps the stored value."""

    provider: t.Literal["pushover"]
    app_token: str | None = None
    user_key: str | None = None
    priority: int | None = Field(None, ge=-2, le=1)


CredentialsIn = t.Annotated[
    DiscordCredentialsIn | SlackCredentialsIn | PushoverCredentialsIn, Field(discriminator="provider")
]
CredentialsPatch = t.Annotated[
    DiscordCredentialsPatch | SlackCredentialsPatch | PushoverCredentialsPatch, Field(discriminator="provider")
]


def credentials_dict(credentials: Schema) -> dict[str, t.Any]:
    """Return the provider credential keys of a credentials schema (no ``provider``, no unset values)."""
    return credentials.model_dump(exclude={"provider"}, exclude_none=True)


class DestinationCreateSchema(Schema):
    """Create an organization destination. The provider is taken from ``credentials.provider``."""

    name: str = Field(..., min_length=1, max_length=100, pattern=r"^[^\r\n]*$")
    event_types: list[str] = Field(default_factory=list)
    credentials: CredentialsIn


class DestinationUpdateSchema(Schema):
    """Update a destination. A field left out is unchanged. The provider cannot change."""

    name: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^[^\r\n]*$")
    event_types: list[str] | None = None
    credentials: CredentialsPatch | None = None


class DestinationSchema(ModelSchema):
    """A destination. There is no credentials field: ``target_hint`` is a masked label."""

    provider: Destination.Provider
    paused_until: AwareDatetime | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime

    class Meta:
        model = Destination
        fields = [
            "id",
            "name",
            "provider",
            "event_types",
            "enabled",
            "disabled_reason",
            "target_hint",
            "consecutive_failures",
            "paused_until",
            "created_at",
            "updated_at",
        ]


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
