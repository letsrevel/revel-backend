"""Checkbox schemas of events and ticket tiers: organizer output and input, buyer answers, errors (#2071)."""

import typing as t
from uuid import UUID

from ninja import Schema
from pydantic import AwareDatetime, BaseModel, Field, StrictBool, model_validator

from events.exceptions import CheckboxErrorCode
from events.models import MembershipRecordAcceptanceMethod
from events.utils.checkboxes import Checkboxes, checkbox_id

# Higher than the 3 boxes of one list, so that a repeated id gets the coded error and not a plain 422.
MAX_CHECKBOX_ANSWERS = 10
# A series pass takes one flat list for all covered events and tiers, and the links of a pass have no limit.
# ponytail: 1000 covers 166 events with 6 different texts each; raise it if a pass ever needs more.
MAX_PASS_CHECKBOX_ANSWERS = 1000

_ANSWERS_DESCRIPTION = (
    "One entry per checkbox that you showed: its `id` and the tick. The `id` tells which text was shown: "
    "an edited text has a new id."
)


class CheckboxSchema(BaseModel):
    """One checkbox of an event or a ticket tier, in display order.

    A plain pydantic model: the stored entry is a ``{text, required}`` dict, and the ``id`` comes from the text.
    """

    id: UUID = Field(description="Fingerprint of the text. Send it back in the answer.")
    text: str = Field(description="Markdown.")
    required: bool

    @model_validator(mode="before")
    @classmethod
    def _add_id(cls, data: t.Any) -> t.Any:  # noqa: ANN401
        """Add the id to a stored entry."""
        return {**data, "id": checkbox_id(data["text"])} if isinstance(data, dict) else data


class CheckboxesEditSchema(Schema):
    """The ``checkboxes`` field of the create and edit payloads."""

    checkboxes: Checkboxes | None = Field(
        default_factory=list,
        description=(
            "Up to 3 checkboxes that a buyer or RSVP answers, in display order; markdown text. "
            "Omitted or null keeps the stored list; an empty list clears it."
        ),
    )

    @model_validator(mode="after")
    def _null_is_omitted(self) -> t.Self:
        """An explicit null must never clear or store null: treat it as not sent."""
        if self.checkboxes is None:
            self.checkboxes = []
            self.model_fields_set.discard("checkboxes")
        return self


class CheckboxAnswerInput(Schema):
    """The answer to one checkbox."""

    id: UUID
    accepted: StrictBool


CheckboxAnswers = t.Annotated[
    list[CheckboxAnswerInput],
    Field(max_length=MAX_CHECKBOX_ANSWERS, description=_ANSWERS_DESCRIPTION),
]
PassCheckboxAnswers = t.Annotated[
    list[CheckboxAnswerInput],
    Field(max_length=MAX_PASS_CHECKBOX_ANSWERS, description=_ANSWERS_DESCRIPTION),
]


class CheckboxAnswerSchema(Schema):
    """One stored answer, as staff read it. ``text`` is the text that the buyer saw."""

    scope: t.Literal["event", "tier"]
    tier_name: str = Field(description="Empty for a checkbox of the event.")
    text: str = Field(description="Markdown.")
    required: bool
    accepted: bool


class RegisterCheckboxAnswerSchema(CheckboxAnswerSchema):
    """One answer as a member register entry keeps its own copy. Other stored keys are ignored."""

    answered_at: AwareDatetime | None = None
    accepted_via: MembershipRecordAcceptanceMethod | None = None  # null: ticked at the checkout (#2072)


class CheckboxErrorSchema(Schema):
    """Refusal of a purchase or RSVP because of its checkbox answers.

    ``detail`` is translated and must never be matched on. ``checkbox_ids`` are the boxes concerned.
    """

    detail: str
    code: CheckboxErrorCode
    checkbox_ids: list[UUID]
