"""Schemas of day memberships for other people (#2072)."""

import enum
import typing as t
from uuid import UUID

from ninja import Schema
from pydantic import AfterValidator, AwareDatetime, EmailStr, Field

from common.schema import StrippedString
from events.utils.day_member_names import clean_person_name


class DayMemberErrorCode(str, enum.Enum):
    """Stable discriminators for a refusal about the person of a ticket. Renaming a value is a breaking change."""

    REQUIRED = "day_member_required"
    NOT_ALLOWED = "day_member_not_allowed"
    DUPLICATE = "day_member_duplicate"
    IS_BUYER = "day_member_is_buyer"
    DECLINED = "day_member_declined"
    LIMIT = "day_member_limit"
    CONFIRMED = "day_member_confirmed"
    MISSING = "day_member_missing"
    NOT_INFORMED = "day_member_not_informed"
    CONFIRM_PERSON = "day_member_confirm_person"
    NOTICE_REQUIRED = "day_member_notice_required"
    CONTACT_REQUIRED = "day_member_contact_required"


class DayMemberErrorSchema(Schema):
    """Refusal about the person of a ticket. ``detail`` is translated and must never be matched on.

    ``tier_id`` and ``index`` (the position in ``tickets`` of that tier) name the first refused ticket of a cart.
    """

    detail: str
    code: DayMemberErrorCode
    tier_id: UUID | None = None
    index: int | None = None


class DayMemberInput(Schema):
    """The other person who will use a ticket."""

    full_name: t.Annotated[StrippedString, AfterValidator(clean_person_name)] = Field(..., min_length=1, max_length=100)
    email: EmailStr


class DayMemberEmailStatus(str, enum.Enum):
    """What happened to the email to the person. ``not_sent`` never says why."""

    QUEUED = "queued"
    SENT = "sent"
    NOT_SENT = "not_sent"


class BuyerDayMemberState(str, enum.Enum):
    """The state of the person of a ticket, as the buyer sees it."""

    WAITING = "waiting"
    NEEDS_PERSON = "needs_person"
    CHECKED_IN = "checked_in"
    CANCELLED = "cancelled"


class BuyerDayMemberSchema(Schema):
    """The person of a ticket, for its buyer."""

    state: BuyerDayMemberState
    full_name: str | None = None
    email: str | None = None
    email_status: DayMemberEmailStatus | None = None
    can_change: bool
    changes_left: int


class DayMemberTicketSchema(Schema):
    """One ticket on the page of a buyer without a login."""

    ticket_id: UUID
    tier_name: str
    day_member: BuyerDayMemberSchema


class DayMemberTicketsSchema(Schema):
    """The tickets for other people of a buyer without a login."""

    event_name: str
    event_start: AwareDatetime
    event_timezone: str
    organization_name: str
    organization_slug: str
    tickets: list[DayMemberTicketSchema]


class DayMemberPassState(str, enum.Enum):
    """The state of the person's page."""

    WAITING = "waiting"
    CONFIRMED = "confirmed"
    DELETED = "deleted"
    CANCELLED = "cancelled"


class DayMemberPassSchema(Schema):
    """The page behind the link in the person's email. Personal data is set only in the state ``waiting``."""

    state: DayMemberPassState
    event_name: str
    event_start: AwareDatetime
    event_timezone: str
    event_location: str | None = None
    event_location_url: str | None = None
    organization_name: str
    organization_slug: str
    organization_contact_email: str | None = None
    tier_name: str
    full_name: str | None = None
    email: str | None = None
    code: str | None = Field(default=None, description="Content of the QR code: `guest:<uuid>`")
    texts: list[str] = Field(default_factory=list, description="Markdown texts that a check-in accepts")
    data_notice: str | None = Field(default=None, description="Markdown")
    delete_after: AwareDatetime | None = None


class DayMemberNoticeSchema(Schema):
    """The notice that an organizer confirms before buyers can enter other people."""

    version: str
    text: str = Field(..., description="Markdown")


class DayMemberNoticeConfirmationSchema(Schema):
    """The confirmation of the notice for one ticket tier."""

    version: str
    confirmed_at: AwareDatetime


class DayMemberNoticeInput(Schema):
    """The part of a tier payload that confirms the notice."""

    day_member_notice_version: t.Annotated[str | None, Field(max_length=20)] = None


class DoorDayMemberState(str, enum.Enum):
    """The state of the person of a ticket, as door staff see it. ``expired``: deleted after the event."""

    WAITING = "waiting"
    MISSING = "missing"
    CONFIRMED = "confirmed"
    EXPIRED = "expired"


class TicketDayMemberSummarySchema(Schema):
    """The person of a ticket in the staff ticket list."""

    state: DoorDayMemberState
    full_name: str | None = None


class DoorDayMemberSchema(TicketDayMemberSummarySchema):
    """The person of a ticket for door staff. Show this name, not the buyer's."""

    informed: bool = Field(..., description="The email with the texts was sent")
    banned: bool = Field(..., description="The check-in creates no membership")
    name_check: bool = Field(..., description="The name is similar to a blacklist entry")


class DayMemberCheckInInput(Schema):
    """The part of a check-in payload about the person of the ticket."""

    confirm_person: bool = Field(default=False, description="Staff checked that this person is there")
    without_membership: bool = Field(default=False, description="Let the person in without a membership")


class DayMemberCheckInErrorSchema(Schema):
    """409 of a check-in. The name and the texts are set only for ``day_member_confirm_person``."""

    detail: str
    code: DayMemberErrorCode
    full_name: str | None = None
    organization_name: str | None = None
    texts: list[str] = Field(default_factory=list, description="Markdown texts that the check-in accepts")
    banned: bool = Field(default=False, description="The person is banned: they can come in, but get no membership")
