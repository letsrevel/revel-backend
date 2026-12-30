"""Schemas for the admission questionnaires that guests answer without an account (#2118)."""

import typing as t
from collections import Counter
from enum import Enum
from uuid import UUID

from ninja import Schema
from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from events.exceptions import GuestQuestionnaireErrorCode as GuestQuestionnaireErrorCode
from questionnaires.schema import QuestionnaireAnswersSchema

from .guest_checkout import GuestUserDataSchema


class GuestQuestionnaireAnswersSchema(QuestionnaireAnswersSchema):
    """The answers of a guest to one questionnaire. Guests cannot send files."""

    @model_validator(mode="after")
    def ensure_unique_options(self) -> t.Self:
        """Each option of a question comes only once."""
        if any(len(answer.options_id) != len(set(answer.options_id)) for answer in self.multiple_choice_answers):
            raise PydanticCustomError("duplicate_options", "Each option must be sent only once.")
        return self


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


class GuestQuestionnaireErrorSchema(Schema):
    """Refusal body with a stable ``code``."""

    detail: str
    code: GuestQuestionnaireErrorCode
    questionnaire_id: UUID | None = None
    event_name: str | None = None
    event_slug: str | None = None
    organization_slug: str | None = None
    questionnaire_name: str | None = None
    event_token: str | None = Field(default=None, description="The invitation link token that the guest sent.")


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
    event_token: str | None = Field(default=None, description="The invitation link token that the guest sent.")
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
