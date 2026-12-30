"""Each section of the data export: what it holds, and what it leaves out."""

import json
import typing as t
from decimal import Decimal
from urllib.parse import urlsplit

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.http import export_via_api, signed_link_status
from api.tests.helpers.markers import contains
from api.tests.helpers.viewers import person
from api.tests.test_personal_data.conftest import Snapshot
from events.models import (
    AttendeeInvoice,
    MembershipRecord,
    MembershipTier,
    Organization,
    PotluckItem,
    Ticket,
)
from events.tests.access_helpers import make_event, make_free_tier

pytestmark = pytest.mark.django_db


def _value(snapshot: Snapshot, name: str) -> str:
    return snapshot.markers.values[name][1]


def _only(rows: list[dict[str, t.Any]], **where: t.Any) -> dict[str, t.Any]:
    """The one row that has these values."""
    found = [row for row in rows if all(row[key] == value for key, value in where.items())]
    assert len(found) == 1, (where, found)
    return found[0]


def _organization(snapshot: Snapshot, key: str) -> str:
    return snapshot.organizations[key][0]


def _identity(snapshot: Snapshot, key: str) -> dict[str, str]:
    pk, name, slug = snapshot.organizations[key]
    return {"id": pk, "name": name, "slug": slug}


def _absent(snapshot: Snapshot, section: t.Any, *names: str) -> None:
    """The named markers (all confirmed as stored) are not in this section."""
    assert set(names) <= snapshot.markers.stored, names
    text = json.dumps(section)
    assert [name for name in names if contains(text, _value(snapshot, name))] == []


def _names(snapshot: Snapshot, prefix: str) -> list[str]:
    found = [name for name in snapshot.markers.values if name.startswith(prefix)]
    assert found, prefix
    return found


def test_x01_profile_holds_every_field_and_no_credential(full_export: Snapshot) -> None:
    profile = full_export.data["profile"]
    fields = {field.name for field in RevelUser._meta.fields}
    assert set(profile) == fields - {"password", "totp_secret"}
    assert profile["id"] == full_export.ids["user"]
    assert profile["email"] == profile["username"] == _value(full_export, "me-email")
    assert profile["first_name"] == _value(full_export, "me-first")
    assert profile["last_name"] == _value(full_export, "me-last")
    assert profile["preferred_name"] == _value(full_export, "me-pref")
    assert profile["pronouns"] == _value(full_export, "me-pronouns")
    assert profile["bio"] == _value(full_export, "me-bio")
    assert profile["phone_number"] == _value(full_export, "me-phone")
    assert (profile["language"], profile["email_verified"], profile["totp_active"]) == ("it", True, True)
    _absent(full_export, profile, "secret-password-hash", "secret-totp")


def test_x02_food_needs(full_export: Snapshot) -> None:
    rows = [{k: v for k, v in row.items() if k != "created_at"} for row in full_export.data["dietary_restrictions"]]
    assert sorted(rows, key=lambda row: row["restriction_type"]) == [
        {
            "food_item_name": _value(full_export, "me-food-public"),
            "restriction_type": "allergy",
            "notes": _value(full_export, "me-diet-note-public"),
            "is_public": True,
        },
        {
            "food_item_name": _value(full_export, "me-food-private"),
            "restriction_type": "intolerant",
            "notes": _value(full_export, "me-diet-note-private"),
            "is_public": False,
        },
    ]
    [preference] = full_export.data["dietary_preferences"]
    assert (preference["preference_name"], preference["comment"], preference["is_public"]) == (
        "Vegan",
        _value(full_export, "me-diet-comment"),
        True,
    )


def test_x03_notification_settings(full_export: Snapshot) -> None:
    preferences = full_export.data["notification_preferences"]
    assert preferences["enabled_channels"] == ["in_app", "email"]
    assert preferences["digest_frequency"] == "weekly"
    assert preferences["event_reminders_enabled"] is False
    assert preferences["muted_organizations"] == [_identity(full_export, "club")]
    suppression = full_export.data["email_suppression"]
    assert set(suppression) == {"reason", "since"}
    assert suppression["reason"] == "hard_bounce"
    assert suppression["since"]
    reminders = full_export.data["verification_reminder_tracking"]
    assert reminders["last_reminder_sent_at"]
    _absent(full_export, full_export.data, "suppression-provider-detail")


def test_x04_email_changes_and_linked_identities(full_export: Snapshot) -> None:
    [change] = full_export.data["email_changes"]
    assert (change["old_email"], change["new_email"]) == (
        _value(full_export, "me-old-email"),
        _value(full_export, "me-email"),
    )
    [identity] = full_export.data["external_identities"]
    assert (identity["provider"], identity["subject"], identity["email"]) == (
        "example-id",
        _value(full_export, "me-identity-subject"),
        _value(full_export, "me-identity-email"),
    )
    assert full_export.data["googlessouser"]["google_id"] == _value(full_export, "me-google-id")
    [telegram] = full_export.data["telegram_users"]
    assert str(telegram["telegram_id"]) == _value(full_export, "me-telegram-id")
    assert telegram["telegram_username"] == _value(full_export, "me-telegram-name")


def test_x05_impersonation_says_only_that_it_happened_and_when(full_export: Snapshot) -> None:
    [entry] = full_export.data["impersonations_received"]
    assert set(entry) == {"id", "target_user", "created_at", "redeemed_at"}
    assert (entry["id"], entry["target_user"]) == (full_export.ids["impersonation"], full_export.ids["user"])
    assert entry["created_at"]
    _absent(full_export, entry, "admin-ip", "admin-browser", "admin-jti", *_names(full_export, "other-admin-"))


def test_x06_referral_code_payouts_and_statements_without_the_other_side(full_export: Snapshot) -> None:
    data = full_export.data
    assert data["referral_code"]["code"] == _value(full_export, "me-referral-code")
    assert data["referral"]["referral_code"] == "FRIENDLY1"
    [made] = data["referrals_made"]
    assert set(made) == {"revenue_share_percent", "created_at"}
    assert made["revenue_share_percent"] == "12.50"
    [payout] = data["referral_payouts"]
    assert (payout["payout_amount"], payout["net_platform_fees"], payout["currency"], payout["status"]) == (
        "25.00",
        "200.00",
        "EUR",
        "paid",
    )
    assert payout["stripe_transfer_id"] == _value(full_export, "me-transfer-id")
    [statement] = data["referral_payout_statements"]
    assert statement["document_number"] == _value(full_export, "me-statement-number")
    assert statement["referrer_name"] == _value(full_export, "me-statement-name")
    assert (statement["amount_gross"], statement["amount_vat"]) == ("25.00", "0.00")
    sections = [data[key] for key in ("referral", "referrals_made", "referral_payouts", "referral_payout_statements")]
    _absent(full_export, sections, *_names(full_export, "other-referred-"), *_names(full_export, "other-inviter-"))


def test_x07_referral_application_keeps_the_staff_note(full_export: Snapshot) -> None:
    [application] = full_export.data["referral_applications"]
    assert application["email"] == _value(full_export, "me-old-email")
    assert application["note"] == _value(full_export, "me-referral-note")
    assert application["admin_note"] == _value(full_export, "about-referral-note")
    assert "decided_by" not in application
    _absent(full_export, application, *_names(full_export, "other-decider-"))


def test_x08_billing_profile_and_stripe_customer_id(full_export: Snapshot) -> None:
    profile = full_export.data["billing_profile"]
    assert profile["billing_name"] == _value(full_export, "me-billing-name")
    assert profile["billing_address"] == _value(full_export, "me-billing-address")
    assert profile["billing_email"] == _value(full_export, "me-billing-email")
    [customer] = full_export.data["customer_profiles"]
    assert customer["stripe_customer_id"] == _value(full_export, "me-stripe-customer")
    assert customer["organization"] == _organization(full_export, "shop")


def test_x09_tickets(full_export: Snapshot) -> None:
    tickets = full_export.data["tickets"]
    ids = full_export.ids
    assert len(tickets) == 7
    own = _only(tickets, id=ids["own_ticket"])
    assert (own["event"], own["tier"], own["status"]) == (ids["main_event"], ids["main_tier"], "active")
    assert own["guest_name"] == f"{_value(full_export, 'me-first')} {_value(full_export, 'me-last')}"
    friend = _only(tickets, id=ids["friend_ticket"])
    assert (friend["event"], friend["tier"], friend["status"]) == (ids["main_event"], ids["main_tier"], "active")
    assert "guest_name" not in friend
    seated = _only(tickets, id=ids["seat_ticket"])
    assert (seated["event"], seated["seat"], seated["status"]) == (ids["seated_event"], ids["seat"], "active")
    for ticket in tickets:
        assert not {"checked_in_by", "cancelled_by"} & set(ticket)
    _absent(full_export, tickets, "friend-guest-name", *_names(full_export, "staff-"))


def _exported_ticket(holder: RevelUser, guest_name: str) -> dict[str, t.Any]:
    owner = person("owner")
    organization = Organization.objects.create(name="Tickets", slug="x09-tickets", owner=owner)
    tier = make_free_tier(make_event(organization, requires_ticket=True))
    Ticket.objects.create(
        event=tier.event,
        tier=tier,
        user=holder,
        guest_name=guest_name,
        price_paid=Decimal("12.00"),
        status=Ticket.TicketStatus.ACTIVE,
    )
    data, _raw = export_via_api(holder)
    [ticket] = data["tickets"]
    assert ticket["price_paid"] == "12.00"
    return t.cast(dict[str, t.Any], ticket)


@pytest.mark.parametrize(
    "guest_name",
    [
        pytest.param("Robin Holder", id="x09-full-name"),
        pytest.param("Robbie H.", id="x09-preferred-name"),
        pytest.param("x09-holder@example.com", id="x09-email"),
        pytest.param("x09-username", id="x09-username"),
    ],
)
def test_x09_guest_name_stays_when_it_is_the_holder(guest_name: str) -> None:
    holder = person("x09", first_name="Robin", last_name="Holder", preferred_name="Robbie H.")
    holder.email, holder.username = "x09-holder@example.com", "x09-username"
    holder.save()
    assert _exported_ticket(holder, guest_name)["guest_name"] == guest_name


def test_x09_guest_name_of_somebody_else_is_left_out() -> None:
    holder = person("x09", first_name="Robin", last_name="Holder")
    assert "guest_name" not in _exported_ticket(holder, "Robin Holders Cousin")


def test_x10_payments(full_export: Snapshot) -> None:
    payments = full_export.data["payments"]
    ids = full_export.ids
    assert len(payments) == 4
    paid = _only(payments, ticket=ids["invoiced_ticket"])
    assert (paid["amount"], paid["currency"], paid["status"], paid["refund_status"]) == (
        "10.00",
        "EUR",
        "succeeded",
        None,
    )
    assert paid["stripe_session_id"] == ids["invoiced_session"]
    snapshot = paid["buyer_billing_snapshot"]
    assert snapshot["billing_name"] == _value(full_export, "me-invoice-name")
    assert snapshot["billing_address"] == _value(full_export, "me-invoice-address")
    assert snapshot["billing_email"] == _value(full_export, "me-invoice-email")
    session = paid["raw_response"]["data"]["object"]
    assert session["customer_details"]["name"] == _value(full_export, "me-stripe-payload-invoiced")
    assert _only(payments, ticket=ids["refunded_ticket"])["refund_status"] == "pending"


def test_x11_answers_invitations_requests_waitlist_and_holds(full_export: Snapshot) -> None:
    data, ids = full_export.data, full_export.ids
    assert len(data["rsvps"]) == 2
    rsvp = _only(data["rsvps"], event=ids["rsvp_event"])
    assert (rsvp["status"], rsvp["note"]) == ("yes", _value(full_export, "me-rsvp-note"))
    assert _only(data["rsvps"], event=ids["staff_rsvp_event"])["status"] == "yes"
    [boxes] = data["checkbox_acceptances"]
    assert (boxes["event"], boxes["rsvp"]) == (ids["rsvp_event"], rsvp["id"])
    assert [(answer["text"], answer["required"], answer["accepted"]) for answer in boxes["answers"]] == [
        ("mk-box-rules", True, True),
        ("mk-box-photos", False, False),
    ]
    assert boxes["answered_at"]
    assert "user" not in boxes
    [notice] = data["day_member_notice_confirmations"]
    assert (notice["tier_name"], notice["version"]) == ("mk-day-tier", "1")
    assert notice["confirmed_at"]
    assert "user" not in notice
    [invitation] = data["invitations"]
    assert invitation["event"] == ids["invited_event"]
    assert invitation["custom_message"] == _value(full_export, "about-invitation-message")
    [request] = data["eventinvitationrequest_set"]
    assert (request["event"], request["status"], request["message"]) == (
        ids["closed_event"],
        "pending",
        _value(full_export, "me-invitation-request"),
    )
    assert "decided_by" not in request
    [waiting] = data["eventwaitlist_set"]
    assert waiting["event"] == ids["full_event"]
    [listed] = data["waitlist"]
    assert set(listed) == {"id", "name", "slug", "start"}
    assert listed["id"] == ids["full_event"]
    [offer] = data["waitlist_offers"]
    assert (offer["id"], offer["event"], offer["status"]) == (ids["waitlist_offer"], ids["full_event"], "pending")
    [hold] = data["seat_holds"]
    assert (hold["id"], hold["event"]) == (ids["seat_hold"], ids["seated_event"])
    sections = [data[key] for key in ("rsvps", "invitations", "eventinvitationrequest_set", "waitlist_offers")]
    _absent(full_export, sections, *_names(full_export, "staff-"))


def test_x12_series_passes(full_export: Snapshot) -> None:
    [held] = full_export.data["held_series_passes"]
    assert (held["id"], held["series_pass"], held["status"], held["price_paid"]) == (
        full_export.ids["held_pass"],
        full_export.ids["series_pass"],
        "active",
        "20.00",
    )


def test_x13_organizations_of_others_are_reduced_to_their_identity(full_export: Snapshot) -> None:
    data = full_export.data
    members = sorted(data["member_organizations"], key=lambda row: row["slug"])
    assert members == [_identity(full_export, key) for key in ("annals", "club", "shop")]
    assert data["staff_organizations"] == [_identity(full_export, "club")]
    [role] = data["organization_staff_memberships"]
    assert role["organization"] == _organization(full_export, "club")
    memberships = data["organization_memberships"]
    assert _only(memberships, organization=_organization(full_export, "club"))["tier"] == full_export.ids["tier"]
    assert len(memberships) == 3
    _absent(
        full_export,
        full_export.data,
        "club-vat",
        "club-billing-name",
        "club-billing-address",
        "club-billing-email",
        "club-stripe-account",
    )


def test_x14_own_organization_without_its_people(full_export: Snapshot) -> None:
    [own] = full_export.data["owned_organizations"]
    assert own["id"] == _organization(full_export, "own")
    assert own["name"] == _value(full_export, "me-own-org")
    assert own["billing_name"] == _value(full_export, "me-own-org-billing")
    assert not {"members", "staff_members"} & set(own)
    _absent(full_export, own, *_names(full_export, "other-own-member-"), *_names(full_export, "other-own-staff-"))


def test_x15_register_entries(full_export: Snapshot) -> None:
    records = full_export.data["membership_records"]
    assert len(records) == 3
    entry = _only(records, id=full_export.ids["register_entry"])
    assert entry["full_name"] == _value(full_export, "me-register-name")
    assert entry["email"] == _value(full_export, "me-old-email")
    assert (entry["valid_from"], entry["valid_until"]) == ("2024-03-01T00:00:00+00:00", None)
    for record in records:
        assert not {"created_by", "invite_token", "duplicate_claimant"} & set(record)
    _absent(full_export, records, "secret-register-invite", *_names(full_export, "staff-"))


@pytest.mark.parametrize(
    ("full_name", "kept"),
    [
        pytest.param("Sam Entry", True, id="x15-own-name"),
        pytest.param("Sam Entrys Friend", False, id="x15-other-name"),
    ],
)
def test_x15_entry_made_from_a_ticket_keeps_only_an_own_name(full_name: str, kept: bool) -> None:
    holder = person("x15", first_name="Sam", last_name="Entry")
    organization = Organization.objects.create(name="Register", slug="x15-register", owner=person("owner"))
    MembershipRecord.objects.create(
        organization=organization,
        user=holder,
        full_name=full_name,
        email=holder.email,
        tier=MembershipTier.objects.create(organization=organization, name="Day"),
        valid_from=timezone.now(),
        source=MembershipRecord.Source.TICKET,
    )
    data, raw = export_via_api(holder)
    [record] = data["membership_records"]
    assert record["email"] == holder.email
    assert record.get("full_name") == (full_name if kept else None)
    assert contains(raw, full_name) is kept


def test_x16_subscriptions_and_payments(full_export: Snapshot) -> None:
    data, ids = full_export.data, full_export.ids
    assert len(data["membership_subscriptions"]) == 2
    online = _only(data["membership_subscriptions"], id=ids["online_subscription"])
    assert online["status"] == "active"
    assert online["stripe_subscription_id"] == _value(full_export, "me-stripe-subscription")
    assert online["plan"] and online["current_period_start"] and online["current_period_end"]
    assert len(data["membership_payments"]) == 2
    recorded = _only(data["membership_payments"], id=ids["subscription_payment"])
    assert (recorded["subscription"], recorded["amount"], recorded["currency"]) == (ids["subscription"], "40.00", "EUR")
    assert recorded["notes"] == _value(full_export, "about-payment-note")
    assert _only(data["membership_payments"], subscription=ids["online_subscription"])["amount"] == "5.00"
    for payment in data["membership_payments"]:
        assert "recorded_by" not in payment
    _absent(full_export, data["membership_payments"], *_names(full_export, "staff-"))


def test_x17_applications_and_personal_invitations(full_export: Snapshot) -> None:
    [application] = full_export.data["organizationmembershiprequest_set"]
    assert application["id"] == full_export.ids["membership_request"]
    assert application["message"] == _value(full_export, "me-membership-message")
    assert application["status"] == "completed"
    assert application["created_at"]
    assert "decided_by" not in application
    [invitation] = full_export.data["organization_invitations"]
    assert set(invitation) == {"organization_name", "tier_name", "invited_at", "expires_at", "accepted"}
    assert (invitation["organization_name"], invitation["tier_name"], invitation["accepted"]) == (
        full_export.organizations["shop"][1],
        "mk-tier-silver",
        True,
    )
    assert invitation["invited_at"] and invitation["expires_at"]
    _absent(full_export, [application, invitation], "secret-claimed-invite", *_names(full_export, "staff-"))


def test_x18_whitelist_request_without_the_matched_entries(full_export: Snapshot) -> None:
    [request] = full_export.data["whitelist_requests"]
    assert request["id"] == full_export.ids["whitelist_request"]
    assert request["message"] == _value(full_export, "me-whitelist-message")
    assert request["status"] == "pending"
    assert request["created_at"]
    assert not {"matched_blacklist_entries", "decided_by"} & set(request)
    _absent(full_export, request, "ban-email", "ban-telegram", "ban-reason-resembling")


def test_x19_bans_and_the_private_note_are_not_in_the_export(full_export: Snapshot) -> None:
    assert not {"global_bans", "blacklist_entries", "organizer_notes"} & set(full_export.data)
    _absent(
        full_export,
        full_export.data,
        "ban-email",
        "ban-telegram",
        "ban-reason-resembling",
        "ban-reason-own",
        "global-ban-reason",
        "private-staff-note",
    )


def test_x20_questionnaire_answers_evaluation_and_poll_vote(full_export: Snapshot) -> None:
    submissions = full_export.data["questionnaire_submissions"]
    assert len(submissions) == 2
    quiz = _only(submissions, submission_id=full_export.ids["submission"])
    assert (quiz["questionnaire_name"], quiz["status"]) == ("mk-quiz", "ready")
    assert quiz["evaluation"] == {
        "status": "approved",
        "score": "87.00",
        "comments": _value(full_export, "about-review-comment"),
    }
    assert sorted(quiz["answers"], key=lambda answer: answer["type"]) == [
        {"type": "free_text", "question": "mk-question-free", "answer": _value(full_export, "me-answer")},
        {"type": "multiple_choice", "question": "mk-question-choice", "answer": "mk-option-blue"},
    ]
    vote = _only(submissions, questionnaire_name="mk-poll")
    assert vote["answers"] == [{"type": "multiple_choice", "question": "mk-poll-question", "answer": "mk-poll-option"}]
    _absent(full_export, submissions, *_names(full_export, "staff-"))


def test_x21_uploaded_files_have_their_name_and_a_working_link(full_export: Snapshot) -> None:
    [file] = full_export.data["questionnaire_files"]
    assert file["id"] == full_export.ids["questionnaire_file"]
    assert file["original_filename"] == _value(full_export, "me-upload-name")
    for field in ("file", "thumbnail", "preview"):
        assert urlsplit(file[field]).path == f"/media/{full_export.files[field]}"
        assert signed_link_status(file[field]) == 200, field
        assert signed_link_status(file[field].replace("sig=", "sig=0")) == 401, field


def test_x22_potluck_items(full_export: Snapshot) -> None:
    [created] = full_export.data["potluckitem_set"]
    assert created["id"] == full_export.ids["potluck_created"]
    assert created["name"] == _value(full_export, "me-potluck-name")
    assert created["note"] == _value(full_export, "me-potluck-note")
    assert "assignee" not in created
    [claimed] = full_export.data["potluck_items"]
    assert claimed["id"] == full_export.ids["potluck_claimed"]
    assert claimed["name"] == _value(full_export, "me-claimed-item-name")
    assert not {"note", "created_by"} & set(claimed)
    _absent(full_export, claimed, "cook-potluck-note", *_names(full_export, "other-cook-"))


def test_x22_item_that_the_person_made_and_took_keeps_its_note() -> None:
    cook = person("x22")
    organization = Organization.objects.create(name="Potluck", slug="x22-potluck", owner=person("owner"))
    PotluckItem.objects.create(
        event=make_event(organization),
        created_by=cook,
        assignee=cook,
        name="Bread",
        note="x22 own note",
        item_type=PotluckItem.ItemTypes.FOOD,
    )
    data, _raw = export_via_api(cook)
    [claimed] = data["potluck_items"]
    assert (claimed["name"], claimed["note"]) == ("Bread", "x22 own note")


def test_x23_follows_bookmarks_messages_and_name_objection(full_export: Snapshot) -> None:
    data, ids = full_export.data, full_export.ids
    [followed] = data["organization_follows"]
    assert followed["organization"] == _organization(full_export, "club")
    [series] = data["event_series_follows"]
    assert series["event_series"] == ids["series"]
    [bookmark] = data["event_bookmarks"]
    assert bookmark["event"] == ids["main_event"]
    [message] = data["sent_contact_messages"]
    assert (message["organization"], message["subject"], message["message"]) == (
        _organization(full_export, "shop"),
        _value(full_export, "me-contact-subject"),
        _value(full_export, "me-contact-message"),
    )
    assert data["attendee_name_objection"]["user"] == ids["user"]


def test_x24_invoice_credit_note_and_skipped_document(full_export: Snapshot) -> None:
    data, ids = full_export.data, full_export.ids
    [invoice] = data["attendee_invoices"]
    assert (invoice["id"], invoice["invoice_number"], invoice["status"], invoice["total_gross"]) == (
        ids["invoice"],
        ids["invoice_number"],
        "issued",
        "10.00",
    )
    assert invoice["buyer_name"] == _value(full_export, "me-invoice-name")
    [line] = invoice["line_items"]
    assert _value(full_export, "me-first") in line["description"]
    assert signed_link_status(invoice["pdf_file"]) == 200
    assert urlsplit(invoice["pdf_file"]).path == f"/media/{full_export.files['invoice']}"
    [note] = data["attendee_invoice_credit_notes"]
    assert (note["id"], note["invoice"], note["amount_gross"]) == (ids["credit_note"], ids["invoice"], "10.00")
    assert note["credit_note_number"] == _value(full_export, "me-credit-note-number")
    [skipped] = data["skipped_fiscal_documents"]
    assert (skipped["id"], skipped["total_gross"]) == (ids["skipped_document"], "7.00")
    assert skipped["buyer_name"] == _value(full_export, "me-skipped-buyer")
    [skipped_line] = skipped["line_items"]
    assert skipped_line["unit_price_gross"] == "10.00"
    assert "description" not in skipped_line
    assert not {"resolved_by", "payments", "refunds"} & set(skipped)
    _absent(full_export, skipped, "skipped-line-description", *_names(full_export, "owner-shop-owner-"))


@pytest.mark.parametrize(
    ("status", "issued"),
    [
        pytest.param(AttendeeInvoice.InvoiceStatus.ISSUED, True, id="x24-issued"),
        pytest.param(AttendeeInvoice.InvoiceStatus.DRAFT, False, id="x24-not-issued"),
    ],
)
def test_x24_lines_and_pdf_show_only_once_issued(status: str, issued: bool) -> None:
    buyer = person("x24")
    organization = Organization.objects.create(name="Seller", slug="x24-seller", owner=person("owner"))
    AttendeeInvoice.objects.create(
        organization=organization,
        user=buyer,
        stripe_session_id="cs_x24",
        invoice_number="X24-000001",
        status=status,
        issued_at=timezone.now() if issued else None,
        total_gross=Decimal("10.00"),
        total_net=Decimal("8.33"),
        total_vat=Decimal("1.67"),
        vat_rate=Decimal("20.00"),
        currency="EUR",
        seller_name="Seller",
        buyer_name="Buyer",
        line_items=[{"description": "x24 line text", "unit_price_gross": "10.00"}],
        pdf_file="protected/invoices/attendee/x24.pdf",
    )
    data, raw = export_via_api(buyer)
    [invoice] = data["attendee_invoices"]
    assert invoice["total_gross"] == "10.00"
    assert contains(raw, "x24 line text") is issued
    assert ("pdf_file" in invoice) is issued
    assert invoice["line_items"][0]["unit_price_gross"] == "10.00"


def test_x25_own_app_without_its_secret_or_tokens(full_export: Snapshot) -> None:
    [app] = full_export.data["oauth_oauthapplication"]
    assert app["id"] == full_export.ids["oauth_app"]
    assert app["name"] == _value(full_export, "me-app-name")
    assert app["description"] == _value(full_export, "me-app-description")
    assert app["redirect_uris"] == _value(full_export, "me-app-redirect")
    assert app["allowed_scopes"] == ["openid"]
    assert "client_secret" not in app
    _absent(full_export, full_export.data, "secret-client-hash", "secret-grant-code", "secret-access-token")
    # The plain secret is shown once at registration and is not stored, so it has no marker.
    assert not contains(full_export.raw, full_export.ids["oauth_client_secret"])


def test_x26_notifications_staff_actions_invite_links_and_file_exports_are_not_in_it(full_export: Snapshot) -> None:
    assert not {
        "notifications",
        "file_exports",
        "checked_in_tickets",
        "cancelled_tickets",
        "recorded_membership_payments",
        "created_membership_records",
        "eventtoken_tokens",
        "organizationtoken_tokens",
    } & set(full_export.data)
    _absent(
        full_export,
        full_export.data,
        "notification-title",
        "checked-guest-name",
        "checked-ticket-id",
        "secret-issued-invite",
        "file-export-parameter",
    )
    assert not contains(full_export.raw, full_export.ids["file_export"])


def test_x28_ownership_transfers_hold_only_the_own_side(full_export: Snapshot) -> None:
    data, ids = full_export.data, full_export.ids
    [given] = data["ownership_transfers_given"]
    assert (given["id"], given["organization"], given["status"]) == (
        ids["transfer_given"],
        _organization(full_export, "own"),
        "pending_confirmation",
    )
    assert given["from_user_email"] == _value(full_export, "me-old-email")
    assert given["created_at"] and given["owner_acknowledged_at"] and given["expires_at"]
    assert not {"to_user", "recipient_email", "initiated_by", "ended_by", "admin_reason"} & set(given)
    [received] = data["ownership_transfers_received"]
    assert (received["id"], received["status"], received["recipient_email"]) == (
        ids["transfer_received"],
        "cancelled",
        _value(full_export, "me-old-email"),
    )
    assert received["created_at"] and received["ended_at"]
    hidden = {"from_user", "from_user_email", "initiated_by", "ended_by", "admin_reason", "pinned_referral_id"}
    assert not hidden & set(received)
    _absent(
        full_export,
        [given, received],
        "transfer-recipient-email",
        "transfer-admin-reason",
        *_names(full_export, "other-giver-"),
    )
