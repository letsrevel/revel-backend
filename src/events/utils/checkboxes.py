"""Pydantic schema + helpers for the checkboxes of an event or a ticket tier (#2071).

This module is pure utility: no DB access, no imports from services.
Safe to import from models, admin, schemas, and service code alike.
Mirrors ``events/utils/faq.py``.
"""

import hashlib
import typing as t
from uuid import UUID

from annotated_types import Len
from django.core.exceptions import ValidationError as DjangoValidationError
from pydantic import AfterValidator, BaseModel, Field, TypeAdapter, field_validator
from pydantic import ValidationError as PydanticValidationError

from common.fields import sanitize_markdown
from events.utils.faq import has_visible_markdown_text

MAX_CHECKBOXES = 3
MAX_CHECKBOX_TEXT_LENGTH = 10_000  # of the sanitized text


def checkbox_id(text: str) -> UUID:
    """The id of a checkbox: a fingerprint of its stored text, so a changed text is a new id."""
    return UUID(bytes=hashlib.sha256(text.encode()).digest()[:16])


class Checkbox(BaseModel):
    """One checkbox that a buyer or RSVP answers. The list order is the display order."""

    text: str = Field(min_length=1, max_length=MAX_CHECKBOX_TEXT_LENGTH)  # rendered as markdown by the frontend
    required: bool = True

    @property
    def id(self) -> UUID:
        """``checkbox_id`` of the text. A property, not a field: the stored JSON has no id."""
        return checkbox_id(self.text)

    @field_validator("text", mode="before")
    @classmethod
    def _bleach_text(cls, v: t.Any) -> t.Any:  # noqa: ANN401
        """Sanitize the markdown (nh3) before the length checks, as for the FAQ answer."""
        return sanitize_markdown(v) if isinstance(v, str) else v

    @field_validator("text")
    @classmethod
    def _text_not_blank(cls, v: str) -> str:
        """Reject a text with no visible characters, but store it as typed."""
        if not has_visible_markdown_text(v):
            raise ValueError("The checkbox text must not be empty.")
        return v


def _reject_duplicate_texts(boxes: list[Checkbox]) -> list[Checkbox]:
    """Two boxes with the same text would have the same id."""
    if len({box.text for box in boxes}) != len(boxes):
        raise ValueError("Two checkboxes cannot have the same text.")
    return boxes


Checkboxes = t.Annotated[list[Checkbox], Len(max_length=MAX_CHECKBOXES), AfterValidator(_reject_duplicate_texts)]
_CHECKBOXES_ADAPTER: TypeAdapter[list[Checkbox]] = TypeAdapter(Checkboxes)


def validate_checkboxes(data: list[t.Any] | None) -> list[Checkbox]:
    """Parse and validate a stored or inbound checkbox list.

    Args:
        data: Raw list (e.g. from JSONField) or None.

    Returns:
        List of validated ``Checkbox`` (empty when ``data`` is None).

    Raises:
        pydantic.ValidationError: if ``data`` is malformed, has more than 3 entries or repeats a text.
    """
    return _CHECKBOXES_ADAPTER.validate_python(data if data is not None else [])


def clean_checkboxes(data: list[t.Any] | None) -> list[dict[str, t.Any]]:
    """Model ``clean()`` helper: validate the ``checkboxes`` field and return it normalized and sanitized.

    Returns:
        The validated entries as plain ``{"text", "required"}`` dicts, in the given order.

    Raises:
        django.core.exceptions.ValidationError: keyed on ``checkboxes`` when the list is invalid.
    """
    try:
        return [box.model_dump(mode="json") for box in validate_checkboxes(data)]
    except PydanticValidationError as exc:
        raise DjangoValidationError({"checkboxes": str(exc)}) from exc
