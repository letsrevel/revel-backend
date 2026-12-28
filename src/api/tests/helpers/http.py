"""The data export and the account deletion, as the person does them, and the organizer's pages."""

import dataclasses
import io
import json
import re
import typing as t
import zipfile
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

import stripe
from django.core import mail
from django.db.models import Model
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook
from structlog.testing import capture_logs

from accounts.models import RevelUser, UserDataExport
from common.models import FileExport, SiteSettings
from events.models import (
    Event,
    MembershipSubscription,
    Organization,
    OrganizationMembershipRequest,
    OrganizationQuestionnaire,
    SeriesPass,
)
from events.tests.access_helpers import call, client_for
from polls.models import Poll

STRIPE_ACCOUNT = "acct_test"


def stripe_event(event_type: str, obj: dict[str, t.Any], event_id: str) -> None:
    """Deliver a Stripe event of the connected account to the webhook; only the signature check is faked."""
    delivery = stripe.Event.construct_from(
        {"id": event_id, "type": event_type, "account": STRIPE_ACCOUNT, "data": {"object": obj}}, "sk_test"
    )
    with patch("events.controllers.stripe_webhook.stripe_webhooks.verify_webhook", return_value=delivery):
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = Client().post(
                reverse("api:handle_webhook"), data="{}", content_type="application/json", HTTP_STRIPE_SIGNATURE="test"
            )
    assert response.status_code == 200, response.content


def send_mail_to_real_addresses() -> None:
    """Without this setting every mail goes to a catch-all address."""
    site = SiteSettings.get_solo()
    site.live_emails = True
    site.save()


def export_via_api(user: RevelUser) -> tuple[dict[str, t.Any], str]:
    """Request an export over HTTP and return (parsed JSON, raw JSON text) from the ZIP."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = client_for(user).post(reverse("api:export-data"))
    assert response.status_code == 200, response.content
    export = UserDataExport.objects.get(user=user)
    assert export.status == UserDataExport.UserDataExportStatus.READY
    with export.file.open("rb") as file, zipfile.ZipFile(io.BytesIO(file.read())) as zip_file:
        raw = zip_file.read("revel_user_data.json").decode()
    return json.loads(raw), raw


def signed_link_status(link: str) -> int:
    """The answer of the file server's check for a signed link: 200 lets it pass, 401 does not.

    The check reads the signature and the expiry, not the storage: compare the path of the link too.
    """
    parts = urlsplit(link)
    query = {key: values[0] for key, values in parse_qs(parts.query).items()}
    path = parts.path.removeprefix("/media/")
    return Client().get(reverse("api:validate_media", kwargs={"path": path}), query).status_code


def mailed_token(address: str, page: str = "") -> str:
    """The token of the newest link to ``page`` (any page when empty) that was mailed to ``address``."""
    for message in reversed(mail.outbox):
        found = re.search(rf"{re.escape(page)}\?token=([^\s&\"<]+)", str(message.body))
        if found and address in message.to:
            return unquote(found.group(1))
    raise AssertionError(f"no link to {page or 'a page'} was mailed to {address}")


@dataclasses.dataclass
class Deletion:
    """The answer of the confirmation, the token that was used, and what was logged meanwhile."""

    response: t.Any
    token: str
    logs: list[t.MutableMapping[str, t.Any]]

    @property
    def errors(self) -> list[str]:
        """The names of the errors that any module logged."""
        return [str(line["event"]) for line in self.logs if line["log_level"] in ("error", "critical")]


def request_deletion(user: RevelUser) -> str:
    """Ask for the deletion as ``user`` and return the token from the mail."""
    response = call(client_for(user), "POST", "delete-account-request")
    assert response.status_code == 200, response.content
    return mailed_token(user.email, "/account/confirm-deletion")


def confirm_deletion(token: str, *, force: bool | None = None) -> Deletion:
    """Open the emailed link: confirm without being signed in.

    The background task runs in this call, so the test needs ``transaction=True``. The answer is 200 also when the
    task fails: check the state afterwards with one of the ``assert_`` functions of this module.
    """
    body: dict[str, t.Any] = {"token": token}
    if force is not None:
        body["force"] = force
    with capture_logs() as logs:
        response = call(Client(), "POST", "delete-account-confirm", body)
    return Deletion(response=response, token=token, logs=logs)


def delete_by_email_link(user: RevelUser, *, force: bool | None = None) -> Deletion:
    """Request the deletion, read the link from the mail and confirm it."""
    return confirm_deletion(request_deletion(user), force=force)


def assert_account_gone(user: RevelUser, deletion: Deletion, *, errors: tuple[str, ...] = ()) -> None:
    """The deletion was accepted, it logged no error but the expected ``errors``, and the account row is gone."""
    assert deletion.response.status_code == 200, deletion.response.content
    assert deletion.errors == list(errors)
    assert not RevelUser.objects.filter(pk=user.pk).exists()


def assert_account_emptied(user: RevelUser, deletion: Deletion) -> RevelUser:
    """The deletion was accepted and ran without an error; the row stays, inactive and without personal data."""
    assert deletion.response.status_code == 200, deletion.response.content
    assert deletion.errors == []
    row = RevelUser.objects.get(pk=user.pk)
    assert row.erased_at is not None
    assert row.is_active is False
    assert row.has_usable_password() is False
    text = json.dumps({field.name: str(getattr(row, field.name)) for field in RevelUser._meta.fields}).casefold()
    own = (user.email, user.first_name, user.last_name, user.preferred_name, user.phone_number, user.bio)
    assert [value for value in own if value and value.casefold() in text] == []
    return row


def assert_account_unchanged(user: RevelUser, deletion: Deletion, status: int) -> None:
    """The deletion was refused with ``status``, and the account still works as before."""
    assert deletion.response.status_code == status, deletion.response.content
    assert deletion.errors == []
    row = RevelUser.objects.get(pk=user.pk)
    assert (row.email, row.first_name, row.last_name) == (user.email, user.first_name, user.last_name)
    assert row.is_active is True
    assert row.deletion_requested_at is None
    assert client_for(user).get(reverse("api:me")).status_code == 200


def _file_text(export: FileExport) -> str:
    """Every cell or line of an export file, as text."""

    def sheet(data: bytes) -> str:
        book = load_workbook(io.BytesIO(data))
        return "\n".join(str(row) for page in book for row in page.iter_rows(values_only=True))

    with export.file.open("rb") as file:
        data = file.read()
    if str(export.file.name).endswith(".xlsx"):
        return sheet(data)
    parts = []
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            part = archive.read(name)
            parts.append(sheet(part) if name.endswith(".xlsx") else part.decode(errors="replace"))
    return "\n".join(parts)


def export_file_text(client: Client, url_name: str, payload: t.Any = None, **url_kwargs: t.Any) -> str:
    """Ask for an organizer export and return the text of the finished file."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = call(client, "POST", url_name, payload, **url_kwargs)
    assert response.status_code in (200, 201, 202), response.content
    export = FileExport.objects.get(pk=response.json()["id"])
    assert export.status == FileExport.ExportStatus.READY, export.error_message
    return _file_text(export)


_ORGANIZATION_PAGES = (
    "list_organization_members",
    "list_member_register",
    "list_member_register_possible_duplicates",
    "list_membership_requests",
    "list_subscriptions",
    "get_subscription_metrics",
    "list_organization_subscription_payments",
    "organization_financials",
    "list_attendee_invoices",
    "list_attendee_credit_notes",
    "list_skipped_fiscal_documents",
    "list_blacklist_entries",
    "list_whitelist_requests",
    "list_whitelist_entries",
    "list_organization_staff",
    "list_member_invitations",
    "list_invoices",
    "list_credit_notes",
    "organization_ticket_attribution_breakdown",
)
_EVENT_PAGES = (
    "list_tickets",
    "list_rsvps",
    "list_event_invitations",
    "list_pending_invitations",
    "list_invitation_requests",
    "list_waitlist",
    "list_waitlist_offers",
    "event_revenue",
    "ticket_attribution_breakdown",
    "event_attendee_list",
    "event_dietary_summary",
    "list_potluck_items",
)


def _pages_of_rows(organization: Organization) -> list[tuple[str, str, list[t.Any]]]:
    """The pages that exist once for each row: url name, url argument, and the rows."""
    return [
        (
            "list_submissions",
            "org_questionnaire_id",
            _ids(OrganizationQuestionnaire, organization),
        ),
        (
            "get_poll_results",
            "poll_id",
            _ids(Poll, organization),
        ),
        ("list_subscription_payments", "sub_id", _ids(MembershipSubscription, organization)),
        ("list_membership_request_register_matches", "request_id", _ids(OrganizationMembershipRequest, organization)),
    ]


def _ids(model: type[Model], organization: Organization) -> list[t.Any]:
    return list(model._base_manager.filter(organization=organization).values_list("pk", flat=True))


def organizer_pages(
    organization: Organization, event: Event | None = None, series_pass: SeriesPass | None = None
) -> dict[str, str]:
    """Open the organizer's lists of people, money pages and exports as the owner; return the text of each page.

    Each page must answer 200, and each export must finish. A page that exists once for each questionnaire, poll,
    subscription or request is opened for all of them, and their texts are joined.
    """
    client = client_for(RevelUser.objects.get(pk=organization.owner_id))

    def open_page(name: str, **url_kwargs: t.Any) -> str:
        # The ticket list leaves out events that have ended, unless it is asked for them.
        query = {"include_past": "true"} if name == "list_tickets" else {}
        response = client.get(reverse(f"api:{name}", kwargs=url_kwargs), query)
        assert response.status_code == 200, (name, response.content)
        return response.content.decode()

    slug = organization.slug
    pages = {name: open_page(name, slug=slug) for name in _ORGANIZATION_PAGES}
    for name, argument, rows in _pages_of_rows(organization):
        with_slug = {} if name in ("list_submissions", "get_poll_results") else {"slug": slug}
        pages[name] = "\n".join(open_page(name, **with_slug, **{argument: pk}) for pk in rows)
        if name == "list_submissions":
            exports = [export_file_text(client, "export_submissions", **{argument: pk}) for pk in rows]
            pages["export_submissions"] = "\n".join(exports)
    pages["export_member_register"] = export_file_text(client, "export_member_register", slug=slug)
    since = {"date_from": str((timezone.now() - timedelta(days=360)).date())}
    pages["create_revenue_report"] = export_file_text(client, "create_revenue_report", since, slug=slug)
    if event is not None:
        pages.update({name: open_page(name, event_id=event.pk) for name in _EVENT_PAGES})
        pages["export_attendees"] = export_file_text(client, "export_attendees", event_id=event.pk)
    if series_pass is not None:
        ids = {"series_id": series_pass.event_series_id, "pass_id": series_pass.pk}
        pages["list_series_pass_holders"] = open_page("list_series_pass_holders", **ids)
    return pages
