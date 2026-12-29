"""Pydantic schema + helpers for the FAQ list of an event, an event series or an organization (#1801).

This module is pure utility: no DB access, no imports from services.
Safe to import from models, admin, schemas, and service code alike.
Mirrors ``events/utils/schedule.py``.
"""

import html
import typing as t
import unicodedata

import nh3
from annotated_types import Len
from django.core.exceptions import ValidationError as DjangoValidationError
from pydantic import BaseModel, Field, StringConstraints, TypeAdapter, field_validator
from pydantic import ValidationError as PydanticValidationError

from common.fields import sanitize_markdown

MAX_FAQ_ENTRIES = 50


def _has_visible_text(text: str) -> bool:
    """Return True when ``text`` has a character that shows, after format characters (zero-width space) go."""
    # ponytail: a character-class check, not a font check. Blank fillers outside category Cf (U+3164, U+2800,
    # lone combining marks) count as text, and visible Cf signs (U+0600) do not. Extend the class list here
    # if organizers ever hit one of these.
    return bool("".join(c for c in text if unicodedata.category(c) != "Cf").strip())


def has_visible_markdown_text(markdown: str) -> bool:
    """Return True when sanitized markdown has text that shows.

    Empty markup such as ``<p> </p>``, ``<br>`` or ``&nbsp;``, and format characters such as a zero-width
    space, count as no text (see ``_has_visible_text`` for the limits of that check).
    """
    # ponytail: a text check on the markdown source, not on rendered output. Empty markdown syntax
    # (``[](url)``, ``#``) passes, and text that is only a code block showing an empty tag is refused.
    # Upgrade path: run ``common.sanitizers.render_markdown`` first, if the cost on every detail read is fine.
    return _has_visible_text(html.unescape(nh3.clean(markdown, tags=set())))


class FaqEntry(BaseModel):
    """One question and its answer. Public, like the description. The list order is the display order."""

    # Plain text, the frontend escapes it. Stripped first, so a question of only spaces fails ``min_length``.
    question: t.Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    answer: str = Field(min_length=1, max_length=2000)  # rendered as markdown by the frontend

    @field_validator("question")
    @classmethod
    def _question_not_blank(cls, v: str) -> str:
        """Reject a question with no visible text (for example only a zero-width space)."""
        if not _has_visible_text(v):
            raise ValueError("The question must not be empty.")
        return v

    @field_validator("answer", mode="before")
    @classmethod
    def _bleach_answer(cls, v: t.Any) -> t.Any:  # noqa: ANN401
        """Sanitize the markdown answer (nh3) before the length checks.

        JSONField storage bypasses ``MarkdownField``'s pre_save sanitization, so the only
        markdown-rendered key is bleached here. ``question`` is plain text and is left untouched.
        The length limits then apply to the stored text: an answer that sanitizes to nothing, or grows
        past the limit, is a 422 on the request, not a failed save.
        """
        return sanitize_markdown(v) if isinstance(v, str) else v

    @field_validator("answer")
    @classmethod
    def _answer_not_blank(cls, v: str) -> str:
        """Reject an answer with no visible text, but store the answer as typed.

        Leading and trailing whitespace is markdown (an indented code block, a hard line break), so it stays.
        See ``has_visible_markdown_text`` for what counts as no text.
        """
        if not has_visible_markdown_text(v):
            raise ValueError("The answer must not be empty.")
        return v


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


def clean_faq(data: list[t.Any] | None) -> list[dict[str, t.Any]]:
    """Model ``clean()`` helper: validate the ``faq`` field and return it normalized, with sanitized answers.

    The model stores the result, so a write that skips the API schema (the admin raw-JSON widget, an ORM save)
    also stores a sanitized answer. ``sanitize_markdown`` is idempotent, so a clean answer stays the same.

    Returns:
        The validated entries as plain dicts, in the given order.

    Raises:
        django.core.exceptions.ValidationError: keyed on ``faq`` when the list is invalid.
    """
    try:
        return [entry.model_dump(mode="json") for entry in validate_faq(data)]
    except PydanticValidationError as exc:
        raise DjangoValidationError({"faq": str(exc)}) from exc
