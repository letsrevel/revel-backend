"""The whole data export: every section, no value about somebody else, and how the file reaches the person."""

import io
import posixpath
import re
import time
import typing as t
import zipfile
from datetime import UTC, datetime
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from django.core import mail
from django.core.files.storage import default_storage
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time

from accounts.models import RevelUser, UserDataExport
from accounts.service.impersonation import create_impersonation_request
from api.tests.helpers.http import export_via_api, send_mail_to_real_addresses, signed_link_status
from api.tests.helpers.markers import Group
from api.tests.helpers.viewers import person
from api.tests.test_personal_data.conftest import Snapshot
from events.tests.access_helpers import call, client_for

SECTIONS = (
    "profile",
    "dietary_restrictions",
    "dietary_preferences",
    "verification_reminder_tracking",
    "attendee_name_objection",
    "impersonations_received",
    "referral",
    "referrals_made",
    "referral_code",
    "referral_applications",
    "referral_payouts",
    "referral_payout_statements",
    "ownership_transfers_given",
    "ownership_transfers_received",
    "billing_profile",
    "external_identities",
    "email_changes",
    "googlessouser",
    "oauth_oauthapplication",
    "tickets",
    "payments",
    "rsvps",
    "checkbox_acceptances",
    "day_member_notice_confirmations",
    "invitations",
    "event_questionnaire_submissions",
    "event_bookmarks",
    "event_series_follows",
    "organization_follows",
    "organization_memberships",
    "membership_records",
    "organization_staff_memberships",
    "eventwaitlist_set",
    "waitlist_offers",
    "whitelist_requests",
    "eventinvitationrequest_set",
    "organizationmembershiprequest_set",
    "held_series_passes",
    "membership_subscriptions",
    "membership_payments",
    "customer_profiles",
    "seat_holds",
    "attendee_invoices",
    "attendee_invoice_credit_notes",
    "skipped_fiscal_documents",
    "sent_contact_messages",
    "general_preferences",
    "potluck_items",
    "potluckitem_set",
    "owned_organizations",
    "member_organizations",
    "staff_organizations",
    "waitlist",
    "organization_invitations",
    "notification_preferences",
    "questionnaire_submissions",
    "questionnaire_files",
    "telegram_users",
    "email_suppression",
)


def test_x27_every_section_is_filled_and_nobody_else_is_in_it(full_export: Snapshot) -> None:
    assert set(full_export.data) == set(SECTIONS)
    empty = [name for name in SECTIONS if not full_export.data.get(name)]
    assert empty == []
    full_export.markers.assert_absent(full_export.raw, Group.OTHER, Group.HIDDEN, Group.SECRET)
    full_export.markers.assert_present(full_export.raw, Group.ME, Group.ABOUT_ME)


DAY = 24 * 60 * 60


def _mailed_export_link(address: str) -> str:
    """The download link of the newest export email to ``address``."""
    for message in reversed(mail.outbox):
        found = re.search(r"https?://[^\s\"<]+/media/[^\s\"<]+", str(message.body))
        if found and address in message.to:
            return found.group(0)
    raise AssertionError(f"no export link was mailed to {address}")


def _file_behind(link: str) -> bytes:
    """The stored bytes that a signed link names."""
    name = unquote(urlsplit(link).path).removeprefix("/media/")
    with default_storage.open(name) as stored:
        return t.cast(bytes, stored.read())


def _export_and_mailed_link(user: RevelUser) -> str:
    export_via_api(user)
    return _mailed_export_link(user.email)


def _zip_names(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.namelist()


@pytest.fixture
def owner_of_data(db: None) -> RevelUser:
    send_mail_to_real_addresses()
    return person("x29")


def test_x29_the_emailed_link_opens_the_file_for_seven_days(owner_of_data: RevelUser) -> None:
    link = _export_and_mailed_link(owner_of_data)

    assert signed_link_status(link) == 200
    assert _zip_names(_file_behind(link)) == ["revel_user_data.json"]
    now = time.time()
    with freeze_time(datetime.fromtimestamp(now + 7 * DAY - 300, tz=UTC)):
        assert signed_link_status(link) == 200
    with freeze_time(datetime.fromtimestamp(now + 7 * DAY + 60, tz=UTC)):
        assert signed_link_status(link) == 401


def test_x29_links_inside_the_export_last_seven_days(full_export: Snapshot) -> None:
    [file] = full_export.data["questionnaire_files"]
    [invoice] = full_export.data["attendee_invoices"]
    for link in (file["file"], file["thumbnail"], file["preview"], invoice["pdf_file"]):
        expires = int(parse_qs(urlsplit(link).query)["exp"][0])
        assert 7 * DAY - 60 < expires - full_export.exported_at <= 7 * DAY, link
        with freeze_time(datetime.fromtimestamp(expires + 60, tz=UTC)):
            assert signed_link_status(link) == 401


def test_x29_a_second_export_replaces_the_first(owner_of_data: RevelUser) -> None:
    first = _export_and_mailed_link(owner_of_data)
    second = _export_and_mailed_link(owner_of_data)

    assert urlsplit(first).path != urlsplit(second).path
    assert _zip_names(_file_behind(second)) == ["revel_user_data.json"]
    with pytest.raises(FileNotFoundError):
        _file_behind(first)
    _folders, files = default_storage.listdir(posixpath.dirname(_name_of(second)))
    assert [name for name in files if str(owner_of_data.pk) in name] == [posixpath.basename(_name_of(second))]


def _name_of(link: str) -> str:
    return unquote(urlsplit(link).path).removeprefix("/media/")


@pytest.mark.parametrize(
    "deletion",
    [
        pytest.param("deletion_requested_at", id="x29-deletion-pending"),
        pytest.param("erased_at", id="x29-deletion-done"),
    ],
)
def test_x29_a_queued_export_is_skipped_once_a_deletion_starts(owner_of_data: RevelUser, deletion: str) -> None:
    with TestCase.captureOnCommitCallbacks() as queued:
        response = client_for(owner_of_data).post(reverse("api:export-data"))
    assert response.status_code == 200, response.content
    RevelUser.objects.filter(pk=owner_of_data.pk).update(**{deletion: timezone.now()})
    mail.outbox.clear()

    with TestCase.captureOnCommitCallbacks(execute=True):
        for callback in queued:
            callback()

    assert not UserDataExport.objects.filter(user=owner_of_data).exists()
    assert mail.outbox == []


def test_x29_no_export_in_an_impersonated_session(owner_of_data: RevelUser) -> None:
    admin = person("admin", is_staff=True, is_superuser=True)
    token, _log = create_impersonation_request(admin=admin, target=owner_of_data)
    exchanged = call(Client(), "POST", "impersonate", {"token": token})
    assert exchanged.status_code == 200, exchanged.content
    impersonating = Client(HTTP_AUTHORIZATION=f"Bearer {exchanged.json()['access_token']}")

    refused = impersonating.post(reverse("api:export-data"))

    assert refused.status_code == 403, refused.content
    assert refused.json()["code"] == "impersonated_session"
    assert not UserDataExport.objects.filter(user=owner_of_data).exists()
    assert client_for(owner_of_data).post(reverse("api:export-data")).status_code == 200
