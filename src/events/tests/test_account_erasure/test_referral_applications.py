"""Erasing an account blanks the email and note of its referral applications, linked or not (#1689, GDPR Art. 17)."""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.exceptions import ReferralApplicationConflictError
from accounts.models import EmailChange, ReferralApplication, RevelUser
from accounts.service import referral_application_service
from accounts.tasks import delete_user_account
from common.email_backend import erased_placeholder_email
from common.models import SiteSettings
from events.models import Event
from events.tests.test_account_erasure.conftest import make_ticket
from webhooks.models import OutboundEvent

pytestmark = pytest.mark.django_db

Factory = t.Callable[[timedelta], Event]


def _apply(email: str, code: str, **kwargs: t.Any) -> ReferralApplication:
    return ReferralApplication.objects.create(email=email, code=code, note=f"note of {code}", **kwargs)


def _assert_blanked(application: ReferralApplication) -> None:
    application.refresh_from_db()
    placeholder = erased_placeholder_email(application.pk.hex)
    assert application.email == application.normalized_email == placeholder
    assert application.note == ""


def _assert_untouched(application: ReferralApplication, email: str) -> None:
    application.refresh_from_db()
    assert application.email == email
    assert application.note.startswith("note of")


def _erase(user: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
    with django_capture_on_commit_callbacks(execute=False):
        delete_user_account(str(user.id))


def test_unlinked_application_of_the_current_email_is_blanked(
    holder: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The row stays with its status and code; the email and note go."""
    application = _apply(holder.email, "CURRENT1", status=ReferralApplication.Status.REJECTED)

    _erase(holder, django_capture_on_commit_callbacks)

    _assert_blanked(application)
    assert application.code == "CURRENT1"
    assert application.status == ReferralApplication.Status.REJECTED


def test_unlinked_application_of_a_recorded_past_email_is_blanked(
    holder: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """An address from an EmailChange row of the user counts, as the old and as the new address."""
    now = timezone.now()
    EmailChange.objects.create(
        user=holder,
        old_email="older@example.com",
        new_email="newer@example.com",
        changed_at=now,
        expires_at=now + timedelta(days=1),
    )
    old = _apply("older@example.com", "OLD00001")
    new = _apply("newer@example.com", "NEW00001")

    _erase(holder, django_capture_on_commit_callbacks)

    _assert_blanked(old)
    _assert_blanked(new)


def test_tagged_variant_of_the_email_is_blanked(holder: RevelUser, django_capture_on_commit_callbacks: t.Any) -> None:
    """A +tag variant is the same mailbox."""
    application = _apply("holder+promo@example.com", "TAGGED01")

    _erase(holder, django_capture_on_commit_callbacks)

    _assert_blanked(application)


def test_two_pending_applications_are_blanked_without_a_constraint_clash(
    holder: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The partial unique constraint on pending rows needs a distinct value per row."""
    old_user_email = "older@example.com"
    now = timezone.now()
    EmailChange.objects.create(
        user=holder,
        old_email=old_user_email,
        new_email=holder.email,
        changed_at=now,
        expires_at=now + timedelta(days=1),
    )
    first = _apply(holder.email, "PEND0001", status=ReferralApplication.Status.PENDING)
    second = _apply(old_user_email, "PEND0002", status=ReferralApplication.Status.PENDING)

    _erase(holder, django_capture_on_commit_callbacks)

    _assert_blanked(first)
    _assert_blanked(second)
    assert first.status == second.status == ReferralApplication.Status.PENDING


def test_application_of_an_unrelated_address_is_untouched(
    holder: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """An address that the system cannot tie to the user stays."""
    other = _apply("someone-else@example.com", "OTHER001")

    _erase(holder, django_capture_on_commit_callbacks)

    _assert_untouched(other, "someone-else@example.com")


def test_application_of_the_email_of_another_live_account_is_untouched(
    holder: RevelUser, revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The mailbox belongs to a live account now, so the row can be that person's application."""
    now = timezone.now()
    EmailChange.objects.create(
        user=holder,
        old_email="shared@example.com",
        new_email=holder.email,
        changed_at=now,
        expires_at=now + timedelta(days=1),
    )
    revel_user_factory.create_user(username="shared@example.com", email="shared@example.com")
    application = _apply("shared@example.com", "SHARED01")

    _erase(holder, django_capture_on_commit_callbacks)

    _assert_untouched(application, "shared@example.com")


def test_tagged_email_of_the_user_spares_the_row_of_the_same_mailbox_on_another_live_account(
    revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The guard compares normalized addresses: foo+x@ on the erased user, foo@ on another live account."""
    erased = revel_user_factory.create_user(
        username="foo+x@example.com", email="foo+x@example.com", email_verified=True
    )
    revel_user_factory.create_user(username="foo@example.com", email="foo@example.com")
    application = _apply("foo@example.com", "MAILBOX1")

    _erase(erased, django_capture_on_commit_callbacks)

    _assert_untouched(application, "foo@example.com")


def test_erased_other_account_does_not_shield_the_row(
    holder: RevelUser, revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    """An erased account has a placeholder address, so only live accounts count."""
    other = revel_user_factory.create_user(username="holder+x@example.com", email="holder+x@example.com")
    RevelUser.objects.filter(pk=other.pk).update(erased_at=timezone.now())
    application = _apply(holder.email, "ERASED01")

    _erase(holder, django_capture_on_commit_callbacks)

    _assert_blanked(application)


def test_linked_application_is_blanked_on_a_full_delete(
    holder: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The delete only nulls the link; the row must lose the email and note first."""
    application = _apply("typed-at-signup@example.com", "LINKED01", user=holder)

    _erase(holder, django_capture_on_commit_callbacks)

    _assert_blanked(application)
    assert application.user_id is None


def test_linked_and_unlinked_applications_are_blanked_when_the_account_is_erased_in_place(
    holder: RevelUser, ended_event_factory: Factory, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The account keeps a ticket, so the row stays; the application rows still lose their personal data."""
    make_ticket(holder, ended_event_factory(-timedelta(days=2)))
    linked = _apply("typed-at-signup@example.com", "LINKED02", user=holder)
    unlinked = _apply(holder.email, "UNLINK02")

    _erase(holder, django_capture_on_commit_callbacks)

    holder.refresh_from_db()
    assert holder.erased_at is not None
    _assert_blanked(linked)
    _assert_blanked(unlinked)


def test_application_linked_to_another_user_is_untouched(
    holder: RevelUser, revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    """A linked row of someone else stays, even when its email is the erased user's address."""
    other = revel_user_factory.create_user(username="other@example.com", email="other@example.com")
    application = _apply(holder.email, "OTHERLNK", user=other)

    _erase(holder, django_capture_on_commit_callbacks)

    _assert_untouched(application, holder.email)


def test_application_webhook_payload_of_an_unlinked_application_is_redacted(
    holder: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The payload carries the typed address (here a tagged variant), which the account never had."""
    application = _apply("holder+promo@example.com", "WEBHOOK1")
    event = OutboundEvent.objects.create(
        type="referral.application_submitted",
        payload={
            "application_id": str(application.id),
            "email": application.email,
            "code": "WEBHOOK1",
            "note": application.note,
        },
        dedup_key="app-unlinked",
    )

    _erase(holder, django_capture_on_commit_callbacks)

    event.refresh_from_db()
    assert "email" not in event.payload
    assert "note" not in event.payload
    assert event.payload["code"] == "WEBHOOK1"


def test_unverified_account_does_not_blank_the_application_of_a_tagged_variant_of_its_address(
    revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    """An unverified signup at victim+x@ proved nothing, so the unlinked row of victim@ stays."""
    squatter = revel_user_factory.create_user(
        username="victim+x@example.com", email="victim+x@example.com", email_verified=False
    )
    application = _apply("victim@example.com", "SQUAT001", status=ReferralApplication.Status.APPROVED)

    _erase(squatter, django_capture_on_commit_callbacks)

    _assert_untouched(application, "victim@example.com")


def test_verified_tagged_address_blanks_the_row_of_the_plain_mailbox(
    revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The mailbox is normalized on the user's side: a verified foo+x@ matches a row of foo@."""
    user = revel_user_factory.create_user(username="foo+x@example.com", email="foo+x@example.com", email_verified=True)
    application = _apply("foo@example.com", "NORMAL01")

    _erase(user, django_capture_on_commit_callbacks)

    _assert_blanked(application)


def test_live_account_with_another_tag_of_the_mailbox_spares_the_row(
    revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The mailbox is normalized on the other account's side too: foo+y@ shields a row of foo@."""
    user = revel_user_factory.create_user(username="foo+x@example.com", email="foo+x@example.com", email_verified=True)
    revel_user_factory.create_user(username="foo+y@example.com", email="foo+y@example.com")
    application = _apply("foo@example.com", "NORMAL02")

    _erase(user, django_capture_on_commit_callbacks)

    _assert_untouched(application, "foo@example.com")


def test_gmail_dot_variant_is_blanked(revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any) -> None:
    """Gmail ignores dots in the local part."""
    user = revel_user_factory.create_user(username="ab.cd@gmail.com", email="ab.cd@gmail.com", email_verified=True)
    application = _apply("abcd@gmail.com", "GMAIL001")

    _erase(user, django_capture_on_commit_callbacks)

    _assert_blanked(application)


def test_application_webhook_payload_of_a_row_spared_by_the_live_account_guard_stays_unredacted(
    revel_user_factory: t.Any, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The row belongs to another live account, so its webhook payload keeps the address."""
    erased = revel_user_factory.create_user(
        username="foo+x@example.com", email="foo+x@example.com", email_verified=True
    )
    revel_user_factory.create_user(username="foo@example.com", email="foo@example.com")
    application = _apply("foo@example.com", "SPARED01")
    event = OutboundEvent.objects.create(
        type="referral.application_submitted",
        payload={"application_id": str(application.id), "email": application.email, "note": application.note},
        dedup_key="app-spared",
    )

    _erase(erased, django_capture_on_commit_callbacks)

    event.refresh_from_db()
    assert event.payload["email"] == "foo@example.com"
    assert event.payload["note"] == application.note


def _blocked_application(holder: RevelUser) -> ReferralApplication:
    return _apply(holder.email, "BLOCKED1", status=ReferralApplication.Status.BLOCKED)


def test_blocked_row_keeps_the_block_key(
    holder: RevelUser,
    revel_user_factory: t.Any,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """Email and note go, the block stays in force for the address."""
    site = SiteSettings.get_solo()
    site.referral_applications_enabled = True
    site.save(update_fields=["referral_applications_enabled"])
    admin = revel_user_factory.create_user(username="admin@example.com", email="admin@example.com")
    application = _blocked_application(holder)
    address = holder.email

    _erase(holder, django_capture_on_commit_callbacks)

    application.refresh_from_db()
    assert application.email == erased_placeholder_email(application.pk.hex)
    assert application.note == ""
    assert application.normalized_email == address
    assert referral_application_service.submit_application(email=address, code="AGAIN001", note="hi") is None
    with pytest.raises(ReferralApplicationConflictError):
        referral_application_service.create_invite(
            email=address, code="AGAIN002", revenue_share_percent=Decimal("10"), note="", actor=admin
        )


def test_saving_an_erased_blocked_row_keeps_the_block_key(
    holder: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """An admin Save on the erased row must not reset the block key to the placeholder."""
    site = SiteSettings.get_solo()
    site.referral_applications_enabled = True
    site.save(update_fields=["referral_applications_enabled"])
    application = _blocked_application(holder)
    address = holder.email
    _erase(holder, django_capture_on_commit_callbacks)

    application.refresh_from_db()
    application.note = "added by an admin"  # a blank note would fail full_clean() before the key is touched
    application.save()

    application.refresh_from_db()
    assert application.normalized_email == address
    assert referral_application_service.submit_application(email=address, code="AGAIN003", note="hi") is None


def test_erasure_locks_the_mailbox_and_the_application_rows(
    holder: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The two races (alias accounts erased at once, an admin block mid-erasure) need these two locks.

    The races themselves need two database sessions. This test pins that the locks are taken.
    """
    _apply(holder.email, "LOCKED01")

    with CaptureQueriesContext(connection) as queries:
        _erase(holder, django_capture_on_commit_callbacks)

    sql = [q["sql"] for q in queries.captured_queries]
    assert any("pg_advisory_xact_lock" in q for q in sql)
    assert any('FROM "accounts_referralapplication"' in q and "FOR UPDATE" in q for q in sql)
