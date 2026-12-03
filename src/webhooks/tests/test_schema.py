"""Tests for the webhook API schemas."""

import typing as t

import pytest
from pydantic import ValidationError

from webhooks.schema import DestinationCreateSchema, DestinationUpdateSchema

CREDS = {"provider": "discord", "url": "https://discord.com/api/webhooks/111/AAAAsecretAAAA"}


@pytest.mark.parametrize("name", ["a\nb", "a\rb", "a\r\nb"])
def test_create_rejects_line_breaks_in_name(name: str) -> None:
    """The name goes in an email subject, so a line break would break the header."""
    with pytest.raises(ValidationError):
        DestinationCreateSchema(name=name, credentials=t.cast(t.Any, CREDS))


@pytest.mark.parametrize("name", ["a\nb", "a\rb", "a\r\nb"])
def test_update_rejects_line_breaks_in_name(name: str) -> None:
    with pytest.raises(ValidationError):
        DestinationUpdateSchema(name=name)


def test_normal_name_is_valid() -> None:
    assert DestinationCreateSchema(name="Ops channel", credentials=t.cast(t.Any, CREDS)).name == "Ops channel"
    assert DestinationUpdateSchema(name="Ops channel").name == "Ops channel"
    assert DestinationUpdateSchema().name is None
