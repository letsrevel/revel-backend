"""Account deletion removes the user's personal data from outbound webhook payloads (#1680, GDPR Art. 17)."""

import typing as t

import pytest

from accounts.models import ReferralApplication, RevelUser
from accounts.tasks import delete_user_account
from webhooks.catalog import render
from webhooks.models import Delivery, Destination, OutboundEvent
from webhooks.service.erasure import redact_user_payloads
from webhooks.tests.helpers import make_destination

pytestmark = pytest.mark.django_db


def _event(type: str, key: str, **payload: t.Any) -> OutboundEvent:
    return OutboundEvent.objects.create(type=type, payload=payload, dedup_key=key)


@pytest.fixture
def subject() -> RevelUser:
    return RevelUser.objects.create_user(username="gone@example.com", email="gone@example.com", password="x")


def test_delete_user_account_redacts_every_event_that_names_the_user(
    subject: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The user's own events, and other events that carry the user's email, lose their PII fields."""
    own = _event(
        "user.registered", "own", user_id=str(subject.id), email=subject.email, registered_user_count=3, converted=False
    )
    as_referrer = _event(
        "user.registered",
        "ref",
        user_id="other",
        email="new@example.com",
        referrer_email="GONE@example.com",
        registered_user_count=4,
        converted=False,
    )
    as_owner = _event(
        "organization.created",
        "org",
        organization_id="o1",
        name="Acme",
        owner_email=subject.email,
        organization_count=2,
    )
    as_applicant = _event(
        "referral.application_submitted", "app", application_id="a1", email=subject.email, code="C", note="call me"
    )
    unrelated = _event(
        "user.registered", "unrelated", user_id="x", email="keep@example.com", registered_user_count=5, converted=False
    )
    user_id = subject.id

    with django_capture_on_commit_callbacks(execute=False):
        delete_user_account(str(user_id))

    assert not RevelUser.objects.filter(id=user_id).exists()
    own.refresh_from_db()
    assert own.payload == {"user_id": str(user_id), "registered_user_count": 3, "converted": False}
    as_referrer.refresh_from_db()
    assert "referrer_email" not in as_referrer.payload and "email" not in as_referrer.payload
    as_owner.refresh_from_db()
    assert "owner_email" not in as_owner.payload and as_owner.payload["name"] == "Acme"
    as_applicant.refresh_from_db()
    assert "email" not in as_applicant.payload and "note" not in as_applicant.payload
    unrelated.refresh_from_db()
    assert unrelated.payload["email"] == "keep@example.com"
    stored = str(list(OutboundEvent.objects.values_list("payload", flat=True))).lower()
    assert "gone@example.com" not in stored


def test_a_pending_delivery_renders_without_the_erased_email(subject: RevelUser) -> None:
    """Deliveries hold no text: a delivery still pending after the erasure renders from the redacted payload."""
    event = _event(
        "user.registered", "own", user_id=str(subject.id), email=subject.email, registered_user_count=3, converted=False
    )
    destination = make_destination(
        provider=Destination.Provider.PUSHOVER, include_pii=True, event_types=["user.registered"]
    )
    Delivery.objects.create(event=event, destination=destination)

    redact_user_payloads(subject.id, [subject.email])

    event.refresh_from_db()
    item = render(event, destination)
    assert subject.email not in f"{item.title} {item.description} {item.fields}"
    assert "We now have 3 users!" in item.description


def test_redaction_skips_types_without_pii_and_blank_emails(subject: RevelUser) -> None:
    """A type with no PII fields is never rewritten, and a blank email matches nothing."""
    ping = _event("test.ping", "ping", message=subject.email)
    other = _event("user.registered", "other", user_id="x", email="", registered_user_count=1, converted=False)

    assert redact_user_payloads(subject.id, [""]) == 0

    ping.refresh_from_db()
    other.refresh_from_db()
    assert ping.payload == {"message": subject.email}
    assert other.payload["email"] == ""


def test_delete_user_account_redacts_events_that_hold_an_earlier_address(
    subject: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """An event keeps the address of its time: an owner who changed email is still redacted on deletion."""
    from datetime import timedelta

    from django.utils import timezone

    from accounts.models import EmailChange

    now = timezone.now()
    EmailChange.objects.create(
        user=subject, old_email="before@example.com", new_email=subject.email, changed_at=now, expires_at=now
    )
    as_owner = _event(
        "organization.created",
        "org-old",
        organization_id="o2",
        name="Old Co",
        owner_email="Before@example.com",
        organization_count=1,
    )
    EmailChange.objects.create(
        user=subject,
        old_email=subject.email,
        new_email="reverted@example.com",
        changed_at=now,
        expires_at=now + timedelta(days=1),
        reverted_at=now,
    )
    as_referrer = _event(
        "user.registered",
        "ref-reverted",
        user_id="other",
        email="friend@example.com",
        referrer_email="reverted@example.com",
        registered_user_count=2,
        converted=False,
    )

    with django_capture_on_commit_callbacks(execute=False):
        delete_user_account(str(subject.id))

    as_owner.refresh_from_db()
    as_referrer.refresh_from_db()
    assert "owner_email" not in as_owner.payload
    assert "referrer_email" not in as_referrer.payload


def test_delete_user_account_redacts_an_address_set_by_an_admin_edit(
    subject: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """gen-5: an admin edit of the email writes no EmailChange row; the owner and referrer ids still match."""
    as_owner = _event(
        "organization.created",
        "org-admin-edit",
        organization_id="o3",
        name="Edited Co",
        owner_id=str(subject.id),
        owner_email=subject.email,
        organization_count=1,
    )
    as_referrer = _event(
        "user.registered",
        "ref-admin-edit",
        user_id="other",
        email="friend@example.com",
        referrer_id=str(subject.id),
        referrer_email=subject.email,
        registered_user_count=2,
        converted=False,
    )
    RevelUser.objects.filter(pk=subject.pk).update(email="edited@example.com")  # As an admin edit: no EmailChange.
    subject.refresh_from_db()

    with django_capture_on_commit_callbacks(execute=False):
        delete_user_account(str(subject.id))

    as_owner.refresh_from_db()
    as_referrer.refresh_from_db()
    assert "owner_email" not in as_owner.payload
    assert "referrer_email" not in as_referrer.payload


def test_delete_user_account_redacts_the_application_of_an_admin_edited_applicant(
    subject: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The application event has no user id; its address is the one on the application, not the account."""
    ReferralApplication.objects.create(email=subject.email, code="GONE1234", note="my note", user=subject)
    application = _event(
        "referral.application_submitted",
        "app-admin-edit",
        application_id="a1",
        email=subject.email,
        code="GONE1234",
        note="my note",
    )
    RevelUser.objects.filter(pk=subject.pk).update(email="edited@example.com")  # As an admin edit: no EmailChange.

    with django_capture_on_commit_callbacks(execute=False):
        delete_user_account(str(subject.id))

    application.refresh_from_db()
    assert "email" not in application.payload
    assert "note" not in application.payload
