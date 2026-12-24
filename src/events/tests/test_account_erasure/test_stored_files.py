"""The stored files of the rows that go with an account are deleted after the deletion commits."""

import re
import time
import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from accounts.tasks.gdpr import delete_user_account, retry_account_file_delete
from common.models import FileExport
from common.signing import generate_signature
from conftest import RevelUserFactory
from events.models import Event, HeldSeriesPass, SeriesPass, Ticket, TicketTier
from events.service import ticket_file_service
from events.tests.test_account_erasure.conftest import client_for, delete_through_api, make_ticket
from oauth.models import OAuthApplication
from questionnaires.models import QuestionnaireFile

pytestmark = pytest.mark.usefixtures("media_root")


def _upload(user: RevelUser, content: bytes) -> list[str]:
    """Upload a picture through the API; return the stored names of the file, thumbnail and preview."""
    response = client_for(user).post(
        reverse("api:upload_questionnaire_file"),
        {"file": SimpleUploadedFile("answer.png", content, content_type="image/png")},
        format="multipart",
    )
    assert response.status_code == 200, response.content
    row = QuestionnaireFile.objects.get(pk=response.json()["id"])
    names = [str(row.file.name), str(row.thumbnail.name), str(row.preview.name)]
    assert all(name and default_storage.exists(name) for name in names), names
    return names


def _stored(names: list[str]) -> list[bool]:
    return [default_storage.exists(name) for name in names]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("keeps_ticket", [False, True])
def test_uploaded_files_go_with_the_account(
    holder: RevelUser,
    revel_user_factory: RevelUserFactory,
    ended_event_factory: t.Callable[[timedelta], Event],
    png_bytes: bytes,
    keeps_ticket: bool,
) -> None:
    """A real commit: the files are deleted by an after-commit step. Another person's files stay."""
    other = revel_user_factory.create_user(email_verified=True)
    mine, theirs = _upload(holder, png_bytes), _upload(other, png_bytes)
    if keeps_ticket:
        make_ticket(holder, ended_event_factory(-timedelta(days=3)))

    delete_through_api(holder)

    assert RevelUser.objects.filter(pk=holder.pk).exists() is keeps_ticket
    assert not QuestionnaireFile.objects.filter(uploader_id=holder.pk).exists()
    assert _stored(mine) == [False, False, False]
    assert _stored(theirs) == [True, True, True]


@pytest.mark.django_db(transaction=True)
def test_a_failed_delete_of_an_uploaded_file_is_retried(holder: RevelUser, png_bytes: bytes) -> None:
    """A real commit: the delete and the retry task run after it. Only the first storage call fails."""
    names = _upload(holder, png_bytes)
    real_delete = FileSystemStorage.delete
    failed: list[str] = []

    def fail_once(self: t.Any, name: str) -> None:
        if name == names[0] and not failed:
            failed.append(name)
            raise OSError("storage down")
        real_delete(self, name)

    with (
        patch.object(FileSystemStorage, "delete", fail_once),
        patch.object(retry_account_file_delete, "delay", wraps=retry_account_file_delete.delay) as retry,
    ):
        delete_through_api(holder)

    retry.assert_called_once_with(user_id=str(holder.pk), files=[("questionnaire_file.file", names[0])])
    assert _stored(names) == [False, False, False]


@pytest.mark.django_db(transaction=True)
def test_a_rolled_back_deletion_keeps_the_files(holder: RevelUser, png_bytes: bytes) -> None:
    """A real transaction: the failure is after the files are collected, and the rollback drops the step."""
    names = _upload(holder, png_bytes)

    with (
        patch("accounts.service.gdpr.purge_user_history", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError),
    ):
        delete_user_account(str(holder.pk))

    assert QuestionnaireFile.objects.filter(uploader=holder).exists()
    assert _stored(names) == [True, True, True]


@pytest.mark.django_db(transaction=True)
def test_the_rows_are_locked_before_their_files_are_read(holder: RevelUser, png_bytes: bytes) -> None:
    """A real commit. A writer that still makes a file finishes before the read. The race needs two sessions.

    This test pins the locks. The ticket and pass rows are left out: the capacity release locks them too.
    """
    _upload(holder, png_bytes)
    FileExport.objects.create(requested_by=holder, export_type=FileExport.ExportType.ATTENDEE_LIST)

    with CaptureQueriesContext(connection) as queries:
        delete_through_api(holder)

    sql = [query["sql"] for query in queries.captured_queries]
    for table in ("questionnaires_questionnairefile", "common_fileexport"):
        lock = re.compile(rf'^SELECT .* FROM "{table}" .* ORDER BY .* FOR UPDATE OF "{table}"')
        locks = [i for i, query in enumerate(sql) if lock.match(query)]
        deletes = [i for i, query in enumerate(sql) if query.startswith(f'DELETE FROM "{table}"')]
        assert locks and deletes, table
        assert locks[0] < deletes[0], table


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("keeps_ticket", [False, True])
def test_app_logos_go_with_the_account_unless_another_row_names_them(
    holder: RevelUser,
    revel_user_factory: RevelUserFactory,
    ended_event_factory: t.Callable[[timedelta], Event],
    keeps_ticket: bool,
) -> None:
    """A real commit: the files are deleted by an after-commit step."""
    names = [
        default_storage.save(f"oauth-logos/{name}.png", ContentFile(b"image")) for name in ("a", "a-thumb", "shared")
    ]
    _oauth_app(holder, logo=names[0], logo_thumbnail=names[1])
    _oauth_app(holder, logo=names[2])
    _oauth_app(revel_user_factory.create_user(email_verified=True), logo=names[2])
    if keeps_ticket:
        make_ticket(holder, ended_event_factory(-timedelta(days=3)))

    delete_through_api(holder)

    assert RevelUser.objects.filter(pk=holder.pk).exists() is keeps_ticket
    assert not OAuthApplication.objects.filter(user_id=holder.pk).exists()
    assert _stored(names) == [False, False, True]


def _oauth_app(owner: RevelUser, **files: str) -> None:
    app = OAuthApplication.objects.create(
        user=owner,
        name="App",
        client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
        redirect_uris="https://app.example/cb",
        registration_source=OAuthApplication.RegistrationSource.MANUAL,
    )
    OAuthApplication.objects.filter(pk=app.pk).update(**files)


def _with_files(row: Ticket | HeldSeriesPass) -> list[str]:
    row.pdf_file.save("a.pdf", ContentFile(b"%PDF-1.4"), save=False)
    row.pkpass_file.save("a.pkpass", ContentFile(b"pkpass"), save=False)
    type(row)._default_manager.filter(pk=row.pk).update(pdf_file=row.pdf_file.name, pkpass_file=row.pkpass_file.name)
    return [str(row.pdf_file.name), str(row.pkpass_file.name)]


def _held_pass(user: RevelUser, event: Event, status: str) -> HeldSeriesPass:
    assert event.event_series is not None
    series_pass = SeriesPass.objects.create(
        event_series=event.event_series,
        name=f"Pass {status}",
        price=Decimal("0"),
        pro_rata_discount=Decimal("0"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
    )
    return HeldSeriesPass.objects.create(series_pass=series_pass, user=user, status=status, price_paid=0)


@pytest.mark.django_db(transaction=True)
def test_ticket_pass_and_export_files_go_but_kept_holdings_keep_theirs(
    holder: RevelUser, ended_event_factory: t.Callable[[timedelta], Event]
) -> None:
    """A real commit: the files are deleted by an after-commit step."""
    event = ended_event_factory(-timedelta(days=3))
    kept_ticket = make_ticket(holder, event)
    kept = _with_files(kept_ticket)
    kept += _with_files(_held_pass(holder, event, HeldSeriesPass.HeldSeriesPassStatus.ACTIVE))
    gone = _with_files(make_ticket(holder, event, status=Ticket.TicketStatus.CANCELLED))
    gone += _with_files(_held_pass(holder, event, HeldSeriesPass.HeldSeriesPassStatus.CANCELLED))
    export = FileExport.objects.create(requested_by=holder, export_type=FileExport.ExportType.ATTENDEE_LIST)
    export.file.save("list.xlsx", ContentFile(b"xlsx"))
    gone.append(str(export.file.name))

    delete_through_api(holder)

    assert _stored(gone) == [False] * 5
    assert _stored(kept) == [True] * 4
    # The erased account cannot sign in. The signed Apple Wallet link of the ticket email still serves the file.
    ticket = Ticket.objects.full().get(pk=kept_ticket.pk)
    assert [ticket.pdf_file.name, ticket.pkpass_file.name] == kept[:2]
    Ticket.objects.filter(pk=ticket.pk).update(file_content_hash=ticket_file_service.compute_content_hash(ticket))
    path = reverse("api:ticket_apple_wallet_signed", kwargs={"ticket_id": ticket.id})
    expires = int(time.time()) + 3600
    with patch("events.models.ticket.apple_wallet_configured", return_value=True):
        response = Client().get(f"{path}?exp={expires}&sig={generate_signature(path, expires)}")
    assert response.status_code == 200, response.content
    assert response.content == b"pkpass"
