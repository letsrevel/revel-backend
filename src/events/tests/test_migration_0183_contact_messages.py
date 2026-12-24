"""Data migration 0183: a contact message without a sender account holds the placeholder address."""

import importlib
import typing as t

import pytest
from django.apps import apps

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Organization, OrganizationContactMessage
from notifications.enums import NotificationType
from notifications.models import Notification

pytestmark = pytest.mark.django_db

ADDRESS = "writer@example.com"
_migration = importlib.import_module("events.migrations.0183_contact_messages_without_account_lose_the_address")


def _message(organization: Organization, sender: RevelUser | None) -> tuple[OrganizationContactMessage, Notification]:
    """A message from ``ADDRESS`` that also names the address in its text, and the owner's notice about it."""
    text = f"Write to me at {ADDRESS}"
    message = OrganizationContactMessage.objects.create(
        organization=organization, sender=sender, sender_email_snapshot=ADDRESS, message=text
    )
    notice = Notification.objects.create(
        user=organization.owner,
        notification_type=NotificationType.ORG_CONTACT_MESSAGE_RECEIVED,
        title=f"New contact message for Org from {ADDRESS}",
        body=f"**{ADDRESS}** sent a message to **Org**.\n\n> {text}",
        context={"message_id": str(message.pk), "sender_email": ADDRESS, "message_preview": text},
    )
    return message, notice


def _state(message: OrganizationContactMessage, notice: Notification) -> tuple[t.Any, ...]:
    message.refresh_from_db()
    notice.refresh_from_db()
    return message.sender_email_snapshot, message.message, notice.title, notice.body, notice.context


def test_a_message_without_an_account_gets_the_placeholder_and_keeps_its_text(
    organization: Organization, capsys: pytest.CaptureFixture[str]
) -> None:
    message, notice = _message(organization, None)

    _migration.blank_sender_addresses(apps, None)

    text = f"Write to me at {ADDRESS}"
    first = _state(message, notice)
    assert first == (
        f"erased-{message.pk.hex}@erased.invalid",
        text,
        "New contact message for Org from Deleted user",
        f"**Deleted user** sent a message to **Org**.\n\n> {text}",
        {"message_id": str(message.pk), "sender_email": "Deleted user", "message_preview": text},
    )
    out = capsys.readouterr().out
    assert "Contact messages changed: 1, notifications changed: 1" in out
    assert ADDRESS not in out

    _migration.blank_sender_addresses(apps, None)  # a second run changes nothing
    assert _state(message, notice) == first
    assert capsys.readouterr().out == ""


def test_a_message_of_an_existing_account_stays(
    organization: Organization, revel_user_factory: RevelUserFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    """Also when a message without an account, with the same address, changes in the same run."""
    sender = revel_user_factory.create_user(username=ADDRESS, email=ADDRESS, password="pw")
    message, notice = _message(organization, sender)
    _message(organization, None)
    before = _state(message, notice)

    _migration.blank_sender_addresses(apps, None)

    assert _state(message, notice) == before
    assert "Contact messages changed: 1, notifications changed: 1" in capsys.readouterr().out


def test_the_name_is_in_the_language_of_the_recipient(organization: Organization) -> None:
    RevelUser.objects.filter(pk=organization.owner_id).update(language="de")
    message, notice = _message(organization, None)

    _migration.blank_sender_addresses(apps, None)

    assert _state(message, notice)[4]["sender_email"] == "Gelöschtes Konto"


def test_an_escaped_address_in_the_body_and_a_cut_address_in_the_title_go_too(organization: Organization) -> None:
    """The stored body holds ``&`` as an entity, and a stored title is cut at the column limit."""
    address = "ada.o'brien&co@example.com"
    message, notice = _message(organization, None)
    OrganizationContactMessage.objects.filter(pk=message.pk).update(sender_email_snapshot=address)
    title = ("x" * 245 + address)[:255]
    Notification.objects.filter(pk=notice.pk).update(
        title=title, body="**ada.o'brien&amp;co@example.com** sent a message to **Org**."
    )

    _migration.blank_sender_addresses(apps, None)

    _, _, new_title, body, _ = _state(message, notice)
    assert new_title == "x" * 245 + "Deleted us"
    assert body == "**Deleted user** sent a message to **Org**."
