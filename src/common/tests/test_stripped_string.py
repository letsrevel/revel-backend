"""The shared type for typed text."""

import pytest
from pydantic import BaseModel, Field, ValidationError

from common.schema import StrippedString


class _Form(BaseModel):
    required: StrippedString = Field("", max_length=3)
    optional: StrippedString | None = Field(None, max_length=3)


@pytest.mark.parametrize("field", ["required", "optional"])
@pytest.mark.parametrize(("value", "error"), [("a\x00", "string_pattern_mismatch"), ("abcd", "string_too_long")])
def test_nul_and_too_long_text_are_refused(field: str, value: str, error: str) -> None:
    """A length limit keeps its own error, also on an optional field: clients show the message."""
    with pytest.raises(ValidationError) as caught:
        _Form.model_validate({field: value})

    assert [item["type"] for item in caught.value.errors()] == [error]


def test_other_text_is_stripped_and_kept() -> None:
    assert _Form.model_validate({"optional": " a\nb "}).optional == "a\nb"


def test_the_pattern_is_not_in_the_json_schema() -> None:
    assert "pattern" not in str(_Form.model_json_schema())
