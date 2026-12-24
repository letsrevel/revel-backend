import html
import typing as t

from django.db import migrations
from django.utils import translation
from django.utils.translation import gettext

# Frozen copies of ``common.email_backend.erased_placeholder_email`` and of the notification type.
_PLACEHOLDER_DOMAIN = "erased.invalid"
_NOTIFICATION_TYPE = "org_contact_message_received"
_TITLE_LIMIT = 255


def _title_with_name(title: str, address: str, name: str) -> str:
    """``title`` with ``name`` for the address, also when the column limit cut the address at the end."""
    if address not in title and len(title) == _TITLE_LIMIT:
        cut = next((n for n in range(len(address) - 1, 0, -1) if title.endswith(address[:n])), 0)
        return (title[: _TITLE_LIMIT - cut] + name)[:_TITLE_LIMIT] if cut else title
    return title.replace(address, name)[:_TITLE_LIMIT]


def _body_with_name(body: str, address: str, name: str) -> str:
    """``body`` with ``name`` for the first address. The stored body can hold the address with HTML entities."""
    for form in (html.escape(address, quote=False), address):
        if form in body:
            return body.replace(form, name, 1)
    return body


def blank_sender_addresses(apps: t.Any, schema_editor: t.Any) -> None:
    """Give each contact message without a sender account the placeholder address, and its staff notifications too.

    ``sender`` is empty only when the account was deleted: the contact form needs a signed-in user, and the admin
    cannot add or change a message. The text of the message stays. In the notification body only the first
    occurrence of the address changes, because the sender comes first and the preview of the text comes after it.

    A second run changes nothing. The output has counts only.
    """
    ContactMessage = apps.get_model("events", "OrganizationContactMessage")
    Notification = apps.get_model("notifications", "Notification")
    messages = notifications = 0
    rows = ContactMessage.objects.filter(sender__isnull=True).exclude(
        sender_email_snapshot__endswith=f"@{_PLACEHOLDER_DOMAIN}"
    )
    for pk, address in list(rows.values_list("pk", "sender_email_snapshot")):
        notices = Notification.objects.filter(
            notification_type=_NOTIFICATION_TYPE, context__contains={"message_id": str(pk)}
        )
        for notice in notices.select_related("user").only("pk", "title", "body", "context", "user__language"):
            with translation.override(notice.user.language):
                name = gettext("Deleted user")
            Notification.objects.filter(pk=notice.pk).update(
                context={**notice.context, "sender_email": name},
                title=_title_with_name(notice.title, address, name),
                body=_body_with_name(notice.body, address, name),
            )
            notifications += 1
        ContactMessage.objects.filter(pk=pk).update(sender_email_snapshot=f"erased-{pk.hex}@{_PLACEHOLDER_DOMAIN}")
        messages += 1
    if messages:
        print(f"  Contact messages changed: {messages}, notifications changed: {notifications}")  # noqa: T201


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0182_event_check_in_lead_minutes"),
        ("notifications", "0001_initial"),
        ("accounts", "0003_add_language_field"),
    ]

    operations = [
        # Backwards is a no-op: the previous release reads the placeholder like any other address.
        migrations.RunPython(blank_sender_addresses, migrations.RunPython.noop),
    ]
