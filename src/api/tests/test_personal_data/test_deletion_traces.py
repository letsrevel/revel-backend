"""What an account leaves in other people's records after its deletion, and when it goes."""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.http import (
    assert_account_emptied,
    assert_account_gone,
    delete_by_email_link,
    export_file_text,
    export_via_api,
    organizer_pages,
)
from api.tests.helpers.viewers import person
from api.tests.test_personal_data import stages
from common.models import EmailLog, FileExport
from events.models import (
    AttendeeInvoice,
    AttendeeInvoiceCreditNote,
    Blacklist,
    Dispute,
    HeldSeriesPass,
    MembershipRecord,
    OrganizationContactMessage,
    OrganizationUserNote,
    PotluckItem,
    SkippedFiscalDocument,
    StripeWebhookEvent,
    Ticket,
)
from events.tests.access_helpers import call, client_for
from notifications.models import Notification
from oauth.models import OAuthApplication
from questionnaires.models import QuestionnaireFile
from revel.celery import app as celery_app
from telegram.models import TelegramUser
from webhooks.models import OutboundEvent

pytestmark = pytest.mark.django_db(transaction=True)


def _run(task: str) -> None:
    """Run a scheduled clean-up by the name that the schedule uses."""
    celery_app.tasks[task]()


def test_d16_a_register_entry_stays_without_the_link_to_the_account() -> None:
    org = stages.organization()
    user = stages.subject()
    record = stages.register_entry(org, user, "Dorothea Quillfeather")
    stages.claim_entry(user, record)

    assert_account_gone(user, delete_by_email_link(user))

    kept = MembershipRecord.objects.get(pk=record.pk)
    assert (kept.user_id, kept.full_name, kept.email, kept.valid_from) == (
        None,
        "Dorothea Quillfeather",
        user.email,
        record.valid_from,
    )
    register = organizer_pages(org)["list_member_register"]
    assert "Dorothea Quillfeather" in register
    assert user.email in register


def test_d17_a_ban_keeps_the_identifiers_and_the_reason_and_drops_the_names() -> None:
    org = stages.organization()
    user = stages.subject()
    TelegramUser.objects.create(user=user, telegram_id=778899, telegram_username="dotty_bees")
    stages.rsvp(user, stages.rsvp_event(org))
    with TestCase.captureOnCommitCallbacks(execute=True):
        banned = call(
            client_for(org.owner),
            "POST",
            "create_blacklist_entry",
            {"user_id": str(user.pk), "reason": "Disturbed the hive"},
            slug=org.slug,
        )
    assert banned.status_code == 201, banned.content
    before = stages.page(org.owner, "list_blacklist_entries", slug=org.slug)
    assert "Quillfeather" in before

    assert_account_gone(user, delete_by_email_link(user))

    after = stages.page(org.owner, "list_blacklist_entries", slug=org.slug)
    for kept in (user.email, str(user.phone_number), "dotty_bees", "Disturbed the hive"):
        assert kept in after
    for gone in ("Dorothea", "Quillfeather", "Dotty Q"):
        assert gone not in after
    entry = Blacklist.objects.get(organization=org)
    assert (entry.user_id, entry.first_name, entry.last_name, entry.preferred_name) == (None, None, None, None)


def test_d18_invoices_credit_notes_and_skipped_documents_keep_the_buyer() -> None:
    org = stages.organization()
    user = stages.subject()
    buyer: dict[str, t.Any] = {
        "buyer_name": "Quillfeather Honey KG",
        "buyer_email": user.email,
        "buyer_vat_id": "ATU12345678",
        "buyer_address": "Imkergasse 4, Wien",
    }
    money: dict[str, t.Any] = {"currency": "EUR", "total_gross": "12.00", "total_net": "10.00", "total_vat": "2.00"}
    invoice = AttendeeInvoice.objects.create(
        organization=org,
        user=user,
        stripe_session_id="cs_invoice",
        invoice_number="INV-1",
        status=AttendeeInvoice.InvoiceStatus.ISSUED,
        issued_at=timezone.now(),
        vat_rate="20.00",
        seller_name="Seller",
        line_items=[],
        **buyer,
        **money,
    )
    AttendeeInvoiceCreditNote.objects.create(
        invoice=invoice,
        credit_note_number="CN-1",
        amount_gross=Decimal("12.00"),
        amount_net=Decimal("10.00"),
        amount_vat=Decimal("2.00"),
        issued_at=timezone.now(),
    )
    document = SkippedFiscalDocument.objects.create(
        kind=SkippedFiscalDocument.Kind.INVOICE,
        reason_code=SkippedFiscalDocument.ReasonCode.B2B_E_INVOICING,
        policy_country="BE",
        reason="Peppol",
        organization=org,
        user=user,
        stripe_session_id="cs_skipped",
        line_items=[],
        **buyer,
        **money,
    )

    assert_account_gone(user, delete_by_email_link(user))

    pages = organizer_pages(org)
    for name in ("list_attendee_invoices", "list_skipped_fiscal_documents"):
        for value in buyer.values():
            assert value in pages[name], (name, value)
    assert "CN-1" in pages["list_attendee_credit_notes"]
    assert AttendeeInvoice.objects.get(pk=invoice.pk).user_id is None
    assert SkippedFiscalDocument.objects.get(pk=document.pk).user_id is None
    assert AttendeeInvoiceCreditNote.objects.get(credit_note_number="CN-1").invoice_id == invoice.pk


def test_d19_a_contact_message_keeps_its_text_and_loses_the_sender() -> None:
    org = stages.organization()
    user = stages.subject()
    text = f"Please answer at {user.email} about the hive."
    with TestCase.captureOnCommitCallbacks(execute=True):
        sent = call(
            client_for(user), "POST", "contact_organization", {"subject": "Bees", "message": text}, slug=org.slug
        )
    assert sent.status_code == 201, sent.content
    notice = Notification.objects.get(user=org.owner, context__has_key="message_id")
    assert notice.context["sender_email"] == user.email
    assert user.email in stages.page(org.owner, "list_notifications")

    assert_account_gone(user, delete_by_email_link(user))

    message = OrganizationContactMessage.objects.get()
    assert (message.sender_id, message.subject, message.message) == (None, "Bees", text)
    assert message.sender_email_snapshot != user.email
    notice.refresh_from_db()
    assert notice.context["sender_email"] == "Deleted user"
    assert "Deleted user" in stages.page(org.owner, "list_notifications")


def test_d20_uploaded_files_and_their_images_go() -> None:
    def upload(user: RevelUser) -> list[str]:
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = client_for(user).post(
                reverse("api:upload_questionnaire_file"),
                {"file": SimpleUploadedFile("answer.png", stages.png(), content_type="image/png")},
                format="multipart",
            )
        assert response.status_code == 200, response.content
        row = QuestionnaireFile.objects.get(pk=response.json()["id"])
        names = [str(row.file.name), str(row.thumbnail.name), str(row.preview.name)]
        assert [bool(name) and default_storage.exists(name) for name in names] == [True, True, True]
        return names

    user, other = stages.subject(), person("other")
    mine, theirs = upload(user), upload(other)

    assert_account_gone(user, delete_by_email_link(user))

    assert not QuestionnaireFile.objects.filter(uploader_id=user.pk).exists()
    assert [default_storage.exists(name) for name in mine] == [False, False, False]
    assert [default_storage.exists(name) for name in theirs] == [True, True, True]


def test_d21_a_potluck_item_and_its_note_stay_without_the_person() -> None:
    org = stages.organization()
    target = stages.rsvp_event(org, potluck_open=True)
    user = stages.subject()
    stages.rsvp(user, target)
    with TestCase.captureOnCommitCallbacks(execute=True):
        created = call(
            client_for(user),
            "POST",
            "create_potluck_item",
            {"name": "Honey cake", "item_type": "food", "note": "No nuts inside", "claim": True},
            event_id=target.pk,
        )
    assert created.status_code in (200, 201), created.content
    item = PotluckItem.objects.get(name="Honey cake")
    assert (item.created_by_id, item.assignee_id) == (user.pk, user.pk)

    assert_account_gone(user, delete_by_email_link(user))

    item.refresh_from_db()
    assert (item.created_by_id, item.assignee_id, item.note) == (None, None, "No nuts inside")
    listed = organizer_pages(org, target)["list_potluck_items"]
    assert "Honey cake" in listed
    assert "No nuts inside" in listed
    assert "Quillfeather" not in listed


def test_d22_an_older_staff_notice_names_the_person_for_90_days_at_most() -> None:
    org = stages.organization()
    user = stages.subject()
    stages.rsvp(user, stages.rsvp_event(org))
    named = Notification.objects.filter(user=org.owner, context__icontains="Quillfeather")
    notice = named.get()

    assert_account_gone(user, delete_by_email_link(user))

    assert named.filter(pk=notice.pk).exists()
    for age, stays in ((89, True), (91, False)):
        Notification.objects.filter(pk=notice.pk).update(created_at=timezone.now() - timedelta(days=age))
        _run("notifications.tasks.cleanup_old_notifications")
        assert Notification.objects.filter(pk=notice.pk).exists() is stays, age


def test_d23_an_organizer_spreadsheet_stays_for_7_days_at_most() -> None:
    org = stages.organization()
    target = stages.event(org)
    user = stages.subject()
    stages.paid_ticket(user, stages.tier(target))
    text = export_file_text(client_for(org.owner), "export_attendees", event_id=target.pk)
    assert "Quillfeather" in text
    export = FileExport.objects.get()
    name = str(export.file.name)

    assert_account_emptied(user, delete_by_email_link(user))

    assert default_storage.exists(name)
    for age, stays in ((timedelta(days=6, hours=23), True), (timedelta(days=7, hours=1), False)):
        FileExport.objects.filter(pk=export.pk).update(completed_at=timezone.now() - age)
        _run("common.tasks.cleanup_expired_file_exports")
        assert (FileExport.objects.filter(pk=export.pk).exists(), default_storage.exists(name)) == (stays, stays)


def test_d24_a_sent_mail_keeps_its_text_for_a_day_and_its_record_for_a_week() -> None:
    user = stages.subject()
    assert_account_gone(user, delete_by_email_link(user))
    log = EmailLog.objects.get(to=user.email)
    assert log.body

    for age, has_row, has_text in (
        (timedelta(hours=23), True, True),
        (timedelta(hours=25), True, False),
        (timedelta(days=6, hours=23), True, False),
        (timedelta(days=7, hours=1), False, False),
    ):
        EmailLog.objects.filter(pk=log.pk).update(sent_at=timezone.now() - age)
        _run("common.tasks.cleanup_email_logs")
        row = EmailLog.objects.filter(pk=log.pk).first()
        assert (row is not None, bool(row and row.body)) == (has_row, has_text), age


def test_d25_webhook_messages_lose_the_name_the_address_and_the_internal_fields(settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True
    org = stages.organization()
    target = stages.rsvp_event(org)
    user = stages.subject()
    stages.rsvp(user, target)
    rsvp = OutboundEvent.objects.get(type="rsvp.updated")
    assert "Quillfeather" in rsvp.payload["attendee_name"]
    assert rsvp.payload["user_id"] == str(user.pk)
    registered = OutboundEvent.objects.get(payload__email=user.email)
    event_part = rsvp.payload["event"]

    assert_account_gone(user, delete_by_email_link(user))

    rsvp.refresh_from_db()
    assert {"attendee_name", "user_id", "registered_at"} & rsvp.payload.keys() == set()
    assert (rsvp.payload["status"], rsvp.payload["event"]) == ("yes", event_part)
    registered.refresh_from_db()
    assert "email" not in registered.payload


def test_d26_the_stripe_event_log_is_kept_for_90_days() -> None:
    org = stages.organization()
    target = stages.event(org)
    user = stages.subject()
    stages.paid_ticket(user, stages.tier(target))
    stages.end_event(target, timedelta(days=121))
    log = StripeWebhookEvent.objects.get()

    assert_account_gone(user, delete_by_email_link(user))

    assert StripeWebhookEvent.objects.filter(pk=log.pk).exists()
    for age, stays in ((89, True), (91, False)):
        StripeWebhookEvent.objects.filter(pk=log.pk).update(created_at=timezone.now() - timedelta(days=age))
        _run("events.prune_stripe_webhook_events")
        assert StripeWebhookEvent.objects.filter(pk=log.pk).exists() is stays, age


def test_d26_a_dispute_stays_with_its_ids_and_amount_and_names_nobody() -> None:
    org = stages.organization()
    target = stages.event(org)
    user = stages.subject()
    payment = stages.paid_ticket(user, stages.tier(target)).payment
    dispute = {
        "object": "dispute",
        "id": "dp_hive",
        "amount": 1000,
        "currency": "eur",
        "charge": "ch_hive",
        "payment_intent": payment.stripe_payment_intent_id,
        "reason": "fraudulent",
        "status": "needs_response",
        "evidence_details": {"due_by": None},
        "evidence": {"customer_name": "Dorothea Quillfeather", "customer_email_address": user.email},
        "created": int(timezone.now().timestamp()),
    }
    stages.stripe_event("charge.dispute.created", dispute, "evt_dispute")
    stages.end_event(target, timedelta(days=121))

    assert_account_gone(user, delete_by_email_link(user))

    kept = Dispute.objects.get()
    assert (kept.stripe_dispute_id, kept.stripe_payment_intent_id, kept.amount, kept.organization_id) == (
        "dp_hive",
        payment.stripe_payment_intent_id,
        Decimal("10.00"),
        org.pk,
    )
    text = str(Dispute.objects.values().get())
    assert [value for value in (str(user.pk), user.email, "Quillfeather") if value in text] == []


def test_d27_the_private_staff_note_about_the_person_goes() -> None:
    org = stages.organization()
    user = stages.subject()
    stages.rsvp(user, stages.rsvp_event(org))
    saved = call(
        client_for(org.owner), "PUT", "upsert_user_note", {"body": "Brings honey"}, slug=org.slug, user_id=user.pk
    )
    assert saved.status_code == 200, saved.content
    assert OrganizationUserNote.objects.count() == 1

    assert_account_gone(user, delete_by_email_link(user))

    assert not OrganizationUserNote.objects.exists()


def _attach_files(holding: Ticket | HeldSeriesPass) -> list[str]:
    """Give a ticket or a pass its PDF and its wallet file; return the stored names."""
    holding.pdf_file.save("holding.pdf", ContentFile(b"%PDF-1.4"), save=False)
    holding.pkpass_file.save("holding.pkpass", ContentFile(b"pkpass"), save=False)
    names = {"pdf_file": str(holding.pdf_file.name), "pkpass_file": str(holding.pkpass_file.name)}
    type(holding)._base_manager.filter(pk=holding.pk).update(**names)
    return list(names.values())


def _app(owner: RevelUser, logo: str) -> None:
    app = OAuthApplication.objects.create(
        user=owner,
        name="Hive app",
        client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
        redirect_uris="https://app.example.com/cb",
        registration_source=OAuthApplication.RegistrationSource.MANUAL,
    )
    OAuthApplication.objects.filter(pk=app.pk).update(logo=logo)


@pytest.mark.parametrize("keeps_holdings", [False, True])
def test_d31_stored_files_go_and_those_of_kept_holdings_and_shared_logos_stay(keeps_holdings: bool) -> None:
    org = stages.organization()
    target = stages.event(org)
    user = stages.subject()
    stages.upload_picture(user)
    stages.staff_member(org, user, "manage_event")
    export_file_text(client_for(user), "export_attendees", event_id=target.pk)
    export_via_api(user)
    user.refresh_from_db()
    own_logo = default_storage.save("oauth-logos/own.png", ContentFile(b"logo"))
    shared_logo = default_storage.save("oauth-logos/shared.png", ContentFile(b"logo"))
    _app(user, own_logo)
    _app(user, shared_logo)
    _app(org.owner, shared_logo)
    cancelled = stages.paid_ticket(user, stages.tier(target))
    stages.cancel_with_refund(cancelled)
    removed = _attach_files(cancelled)
    series_pass, held = stages.active_pass(user, org)
    pass_files = _attach_files(held)
    kept: list[str] = []
    if keeps_holdings:
        kept = [*pass_files, *_attach_files(stages.paid_ticket(user, stages.tier(target, name="Second")))]
    else:
        ids = {"series_id": series_pass.event_series_id, "held_pass_id": held.pk}
        with TestCase.captureOnCommitCallbacks(execute=True):
            ended = call(client_for(org.owner), "POST", "cancel_series_pass", {"reason": "Closed"}, **ids)
        assert ended.status_code == 200, ended.content
        removed += pass_files
    gone = [
        str(user.profile_picture.name),
        str(user.data_export.file.name),
        str(FileExport.objects.get(requested_by=user).file.name),
        own_logo,
        *removed,
    ]
    assert [default_storage.exists(name) for name in gone] == [True] * (4 + len(removed))

    deletion = delete_by_email_link(user)

    if keeps_holdings:
        assert_account_emptied(user, deletion)
    else:
        assert_account_gone(user, deletion)
    assert [name for name in gone if default_storage.exists(name)] == []
    assert [default_storage.exists(name) for name in [shared_logo, *kept]] == [True] * (1 + len(kept))
