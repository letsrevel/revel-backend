"""Schemas for the admission questionnaires that guests answer without an account (#2118)."""

from collections import Counter
from enum import Enum
from uuid import UUID

from ninja import Schema
from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from questionnaires.schema import QuestionnaireAnswersSchema

from .guest_checkout import GuestUserDataSchema


class GuestQuestionnaireAnswersSchema(QuestionnaireAnswersSchema):
    """The answers of a guest to one questionnaire. Guests cannot send files."""


class GuestQuestionnaireRequestSchema(GuestUserDataSchema):
    """Request body: the guest data and the answers to one or more questionnaires."""

    submissions: list[GuestQuestionnaireAnswersSchema] = Field(..., min_length=1, max_length=20)

    @model_validator(mode="after")
    def ensure_unique_questionnaire_ids(self) -> "GuestQuestionnaireRequestSchema":
        """Each questionnaire comes only once."""
        counts = Counter(s.questionnaire_id for s in self.submissions)
        if any(n > 1 for n in counts.values()):
            raise PydanticCustomError("duplicate_questionnaire_ids", "Each questionnaire must be sent only once.")
        return self


class GuestQuestionnaireItemSchema(Schema):
    """One questionnaire in a list."""

    id: UUID
    name: str


class GuestQuestionnaireListSchema(Schema):
    """The admission questionnaires of an event, for a guest."""

    open: bool = Field(description="Guests can send answers now.")
    questionnaires: list[GuestQuestionnaireItemSchema]


class GuestQuestionnaireErrorCode(str, Enum):
    """Stable codes for a refusal. The frontend uses the code, not the translated ``detail``."""

    CLOSED = "guest_questionnaires_closed"
    DEADLINE = "guest_questionnaires_deadline_passed"
    EXPIRED = "guest_questionnaires_expired"
    REFUSED = "guest_questionnaire_refused"


class GuestQuestionnaireErrorSchema(Schema):
    """Refusal body with a stable ``code``."""

    detail: str
    code: GuestQuestionnaireErrorCode
    questionnaire_id: UUID | None = None


class GuestTokenSchema(Schema):
    """The token from an email link."""

    token: str = Field(..., max_length=4096)


class GuestQuestionnaireResultItemSchema(Schema):
    """One questionnaire whose answers are confirmed."""

    questionnaire_id: UUID
    name: str
    requires_evaluation: bool


class GuestQuestionnaireConfirmedSchema(Schema):
    """The result of a confirmation."""

    event_id: UUID
    event_name: str
    event_slug: str
    organization_slug: str
    requires_ticket: bool
    questionnaires: list[GuestQuestionnaireResultItemSchema]


class GuestAnswersState(str, Enum):
    """The state of the answers behind a link."""

    PENDING = "pending"  # not confirmed yet
    SUBMITTED = "submitted"
    DELETED = "deleted"  # also: expired, or nothing left


class GuestAnswersPageSchema(Schema):
    """The page behind the guest answers link."""

    state: GuestAnswersState
    event_name: str
    organization_name: str
    questionnaires: list[GuestQuestionnaireItemSchema] = Field(description="Empty when the answers are deleted.")
    ends_approval_everywhere: bool = Field(description="A delete also ends an approval shared with other events.")
    keeps_verdict: bool = Field(description="A delete removes the content, but a rejected result stays.")
