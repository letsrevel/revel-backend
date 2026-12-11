"""Locked re-reads of rows deleted after the caller loaded them answer 4xx, not 500 (#1701).

Each test deletes the row, then calls the service with the stale instance. This is what a concurrent delete that
commits before the lock does.
"""

import typing as t
from unittest.mock import patch

import pytest
from django.http import Http404
from ninja.errors import HttpError

from accounts.models import ReferralApplication, RevelUser
from accounts.service import account as account_service
from accounts.service import referral_application_service, totp_settings

pytestmark = pytest.mark.django_db


@pytest.fixture
def pending_application() -> ReferralApplication:
    """A pending referral application."""
    return ReferralApplication.objects.create(
        email="invitee@example.com", code="invited", note="hi", status=ReferralApplication.Status.PENDING
    )


@pytest.fixture
def password_user(django_user_model: type[RevelUser]) -> RevelUser:
    """A user with a usable password and 2FA off."""
    return django_user_model.objects.create_user(
        username="gone@example.com", email="gone@example.com", password="strong-password-123!", email_verified=True
    )


def test_approve_a_deleted_application_answers_404(pending_application: ReferralApplication, user: RevelUser) -> None:
    """The stale application is gone before the lock: 404."""
    ReferralApplication.objects.filter(pk=pending_application.pk).delete()

    with pytest.raises(Http404):
        referral_application_service.approve(pending_application, actor=user)

    assert ReferralApplication.objects.count() == 0


def test_reject_a_deleted_application_answers_404(pending_application: ReferralApplication, user: RevelUser) -> None:
    """The decline path locks the row the same way."""
    ReferralApplication.objects.filter(pk=pending_application.pk).delete()

    with pytest.raises(Http404):
        referral_application_service.reject(pending_application, actor=user, admin_note="no")

    assert ReferralApplication.objects.count() == 0


def test_account_deletion_of_a_deleted_user_answers_404(password_user: RevelUser) -> None:
    """The atomic half of the confirmation re-reads the user under lock: 404 when it is gone."""
    RevelUser.objects.filter(pk=password_user.pk).delete()

    with pytest.raises(Http404):
        account_service._execute_account_deletion("token", password_user, False, password_user.email)

    assert RevelUser.objects.filter(pk=password_user.pk).count() == 0


def test_enable_totp_for_a_deleted_user_answers_403(password_user: RevelUser) -> None:
    """The account is gone after the password and the code checked out: 403, not DoesNotExist."""
    RevelUser.objects.filter(pk=password_user.pk).delete()

    with (
        patch.object(totp_settings, "check_password_budgeted"),
        patch.object(totp_settings.totp_service, "verify_totp", return_value=True),
        pytest.raises(HttpError) as exc,
    ):
        totp_settings.enable_totp(password_user, "123456", "strong-password-123!")

    assert exc.value.status_code == 403
    assert "This account is being deleted." in str(exc.value.message)
    assert not RevelUser.objects.filter(pk=password_user.pk).exists()


def test_disable_totp_for_a_deleted_user_answers_403(password_user: RevelUser) -> None:
    """The account is gone after the checks: 403, not a ``DatabaseError`` from an update that hit no row."""
    password_user.totp_active = True
    password_user.save(update_fields=["totp_active"])
    RevelUser.objects.filter(pk=password_user.pk).delete()

    with (
        patch.object(totp_settings, "check_password_budgeted"),
        patch.object(totp_settings.totp_service, "verify_totp", return_value=True),
        pytest.raises(HttpError) as exc,
    ):
        totp_settings.disable_totp(password_user, "123456", "strong-password-123!")

    assert exc.value.status_code == 403
    assert "This account is being deleted." in str(exc.value.message)
    assert not RevelUser.objects.filter(pk=password_user.pk).exists()


def test_disable_totp_for_a_live_user_still_works(password_user: RevelUser) -> None:
    """Control: the new lock does not break the happy path."""
    password_user.totp_active = True
    password_user.save(update_fields=["totp_active"])

    with (
        patch.object(totp_settings, "check_password_budgeted"),
        patch.object(totp_settings.totp_service, "verify_totp", return_value=True),
    ):
        result = totp_settings.disable_totp(password_user, "123456", "strong-password-123!")

    assert t.cast(RevelUser, result).totp_active is False
    password_user.refresh_from_db()
    assert password_user.totp_active is False
