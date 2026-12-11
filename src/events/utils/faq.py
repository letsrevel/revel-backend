"""Pydantic schema + helpers for the FAQ list of an event, an event series or an organization (#1801).

This module is pure utility: no DB access, no imports from services.
Safe to import from models, admin, schemas, and service code alike.
Mirrors ``events/utils/schedule.py``.
"""

import typing as t

from annotated_types import Len
from django.core.exceptions import ValidationError as DjangoValidationError
from pydantic import BaseModel, Field, TypeAdapter, field_validator
from pydantic import ValidationError as PydanticValidationError

from common.fields import sanitize_markdown

MAX_FAQ_ENTRIES = 50


class FaqEntry(BaseModel):
    """One question and its answer. Public, like the description. The list order is the display order."""

    question: str = Field(min_length=1, max_length=200)  # plain text, the frontend escapes it
    answer: str = Field(min_length=1, max_length=2000)  # rendered as markdown by the frontend

    @field_validator("answer")
    @classmethod
    def _bleach_answer(cls, v: str) -> str:
        """Sanitize the markdown answer (nh3).

        JSONField storage bypasses ``MarkdownField``'s pre_save sanitization, so the only
        markdown-rendered key is bleached here. ``question`` is plain text and is left untouched.
        """
        return sanitize_markdown(v)


FaqEntries = t.Annotated[list[FaqEntry], Len(max_length=MAX_FAQ_ENTRIES)]
_FAQ_ADAPTER: TypeAdapter[list[FaqEntry]] = TypeAdapter(FaqEntries)


def validate_faq(data: list[t.Any] | None) -> list[FaqEntry]:
    """Parse and validate a stored or inbound FAQ list.

    Args:
        data: Raw list (e.g. from JSONField) or None.

    Returns:
        List of validated ``FaqEntry`` (empty when ``data`` is None).

    Raises:
        pydantic.ValidationError: if ``data`` is malformed or has more than 50 entries.
    """
    return _FAQ_ADAPTER.validate_python(data if data is not None else [])


def clean_faq(data: list[t.Any] | None) -> None:
    """Model ``clean()`` helper: validate the ``faq`` field (also guards the admin raw-JSON widget).

    Raises:
        django.core.exceptions.ValidationError: keyed on ``faq`` when the list is invalid.
    """
    try:
        validate_faq(data)
    except PydanticValidationError as exc:
        raise DjangoValidationError({"faq": str(exc)}) from exc
