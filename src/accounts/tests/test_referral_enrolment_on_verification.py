"""An approved referral invitee is enrolled when their account becomes verified, whichever path does it."""

import typing as t
from unittest.mock import MagicMock, call, patch

import pytest

from accounts.models import ReferralApplication, ReferralCode, RevelUser
from accounts.service import account as account_service
from accounts.service import oidc as oidc_service
from accounts.service import referral_application_service
from accounts.tasks import AccountEmail

pytestmark = pytest.mark.django_db

EMAIL = "invitee@example.com"


@pytest.fixture
def application() -> ReferralApplication:
    return ReferralApplication.objects.create(
        email=EMAIL, code="invited", note="hi", status=ReferralApplication.Status.APPROVED
    )


@pytest.fixture
def unverified(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username=EMAIL, email=EMAIL, password="x", email_verified=False)


@pytest.fixture(autouse=True)
def _mute_email() -> t.Iterator[MagicMock]:
    with patch("accounts.tasks.send_account_email.delay") as m:
        yield m


def _enrolled(application: ReferralApplication, user: RevelUser) -> bool:
    application.refresh_from_db()
    return application.user_id == user.pk and ReferralCode.objects.filter(user=user, code="invited").exists()


def test_unverified_account_is_not_enrolled(application: ReferralApplication, unverified: RevelUser) -> None:
    assert not _enrolled(application, unverified)
    application.refresh_from_db()
    assert application.user_id is None
    assert not ReferralCode.objects.filter(user=unverified).exists()


def test_account_created_verified_is_enrolled(
    application: ReferralApplication, django_user_model: type[RevelUser]
) -> None:
    user = django_user_model.objects.create_user(username=EMAIL, email=EMAIL, password="x", email_verified=True)
    assert _enrolled(application, user)


def test_admin_style_verified_save_enrols(application: ReferralApplication, unverified: RevelUser) -> None:
    unverified.email_verified = True
    unverified.save()
    assert _enrolled(application, unverified)


def test_oidc_adoption_of_an_unverified_invitee_enrols(application: ReferralApplication, unverified: RevelUser) -> None:
    oidc_service._adopt_unverified_account(unverified)  # noqa: SLF001 - the unit under test is the private step
    assert _enrolled(application, unverified)


def test_email_change_confirm_on_an_unverified_account_enrols(
    unverified: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    changed = ReferralApplication.objects.create(
        email="new@example.com", code="invited", note="hi", status=ReferralApplication.Status.APPROVED
    )
    with django_capture_on_commit_callbacks(execute=True):
        token = account_service.create_email_change_token(unverified, "new@example.com")

    account_service.confirm_email_change(token)

    unverified.refresh_from_db()
    assert unverified.email_verified is True
    assert _enrolled(changed, unverified)


NEW_EMAIL = "new@example.com"


@pytest.fixture
def verified(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username=EMAIL, email=EMAIL, password="x", email_verified=True)


def _change_email(user: RevelUser) -> None:
    account_service.confirm_email_change(account_service.create_email_change_token(user, NEW_EMAIL))
    user.refresh_from_db()
    assert user.email == NEW_EMAIL


def _application(email: str, status: str, code: str) -> ReferralApplication:
    return ReferralApplication.objects.create(email=email, code=code, note="hi", status=status)


@pytest.mark.parametrize("old_status", [None, ReferralApplication.Status.REJECTED, ReferralApplication.Status.BLOCKED])
def test_email_change_confirm_on_a_verified_account_enrols_once(
    verified: RevelUser, _mute_email: MagicMock, django_capture_on_commit_callbacks: t.Any, old_status: str | None
) -> None:
    """The approval of the new address decides (#1468): a refusal of the old address does not stop it."""
    if old_status:
        _application(EMAIL, old_status, "old-code")
    invite = _application(NEW_EMAIL, ReferralApplication.Status.APPROVED, "invited")

    with (
        patch.object(referral_application_service, "logger") as log,
        django_capture_on_commit_callbacks(execute=True),
    ):
        _change_email(verified)
        assert referral_application_service.try_enroll_after_email_change(verified) is None  # idempotent

    assert _enrolled(invite, verified)
    assert ReferralCode.objects.count() == 1
    assert log.method_calls == [
        call.info("referral_enrolled", application_id=str(invite.id), user_id=str(verified.id))  # not the code
    ]
    assert [c.args[0] for c in _mute_email.call_args_list].count("referral_enrolled") == 1


@pytest.mark.parametrize(
    "status",
    [
        ReferralApplication.Status.PENDING,
        ReferralApplication.Status.REJECTED,
        ReferralApplication.Status.BLOCKED,
    ],
)
def test_email_change_enrols_only_with_an_approved_invite(verified: RevelUser, status: str) -> None:
    application = _application(NEW_EMAIL, status, "invited")
    _change_email(verified)
    application.refresh_from_db()
    assert (application.user_id, application.status) == (None, status)
    assert not ReferralCode.objects.exists()


def test_email_change_does_not_take_an_invite_that_somebody_used(
    verified: RevelUser, django_user_model: type[RevelUser]
) -> None:
    other = django_user_model.objects.create_user(username="o@example.com", email="o@example.com", password="x")
    invite = _application(NEW_EMAIL, ReferralApplication.Status.APPROVED, "invited")
    ReferralApplication.objects.filter(pk=invite.pk).update(user=other)
    _change_email(verified)
    invite.refresh_from_db()
    assert invite.user_id == other.pk
    assert not ReferralCode.objects.exists()


@pytest.mark.parametrize("is_active", [True, False])
@pytest.mark.parametrize("was_verified", [True, False])
def test_email_change_leaves_an_existing_code_as_it_is(
    django_user_model: type[RevelUser], is_active: bool, was_verified: bool
) -> None:
    """A code that an admin disabled stays disabled, also when the change is what verifies the account."""
    user = django_user_model.objects.create_user(username=EMAIL, email=EMAIL, password="x", email_verified=was_verified)
    code = ReferralCode.objects.create(user=user, code="own-code", is_active=is_active)
    invite = _application(NEW_EMAIL, ReferralApplication.Status.APPROVED, "invited")

    _change_email(user)

    code.refresh_from_db()
    invite.refresh_from_db()
    assert (code.code, code.is_active) == ("own-code", is_active)
    assert invite.user_id is None


def test_failed_enrolment_does_not_undo_the_email_change(
    verified: RevelUser, django_user_model: type[RevelUser]
) -> None:
    """The desired code was taken since the approval: the email changes. The log holds ids only, no traceback."""
    invite = _application(NEW_EMAIL, ReferralApplication.Status.APPROVED, "invited")
    owner = django_user_model.objects.create_user(username="o@example.com", email="o@example.com", password="x")
    ReferralCode.objects.create(user=owner, code="invited")

    with patch.object(referral_application_service, "logger") as log:
        _change_email(verified)

    invite.refresh_from_db()
    assert invite.user_id is None
    assert not ReferralCode.objects.filter(user=verified).exists()
    assert log.method_calls == [
        call.error("referral_enrollment_failed", user_id=str(verified.id), error="ReferralApplicationConflictError")
    ]


def test_failed_enrolment_leaves_no_unsaved_code_on_the_returned_user(verified: RevelUser) -> None:
    """Django caches the new code on the user before the insert; the caller must not receive one that was refused."""
    invite = _application(NEW_EMAIL, ReferralApplication.Status.APPROVED, "invited")
    ReferralApplication.objects.filter(pk=invite.pk).update(code="no spaces!")  # refused when the code is created

    user = account_service.confirm_email_change(account_service.create_email_change_token(verified, NEW_EMAIL))

    assert user.email == NEW_EMAIL
    assert not ReferralCode.objects.exists()
    assert not hasattr(user, "referral_code")


@pytest.mark.parametrize("was_verified", [True, False])
def test_failed_referral_mail_does_not_stop_the_undo_link(
    django_user_model: type[RevelUser],
    _mute_email: MagicMock,
    django_capture_on_commit_callbacks: t.Any,
    was_verified: bool,
) -> None:
    """The old address gets its undo link also when the queue refuses the referral mail."""
    user = django_user_model.objects.create_user(username=EMAIL, email=EMAIL, password="x", email_verified=was_verified)
    invite = _application(NEW_EMAIL, ReferralApplication.Status.APPROVED, "invited")

    def refuse_referral_mail(kind: str, *args: t.Any, **kwargs: t.Any) -> None:
        if kind == "referral_enrolled":
            raise ConnectionError("queue down")

    _mute_email.side_effect = refuse_referral_mail
    with django_capture_on_commit_callbacks(execute=True):
        _change_email(user)

    assert _enrolled(invite, user)
    sent = [(c.args[0], c.args[1]) for c in _mute_email.call_args_list]
    assert (AccountEmail.CHANGE_COMPLETED_OLD, EMAIL) in sent
    assert (AccountEmail.CHANGE_COMPLETED_NEW, NEW_EMAIL) in sent


@pytest.fixture
def spy() -> t.Iterator[MagicMock]:
    """Spy on the enrolment call the receiver makes (it is idempotent, so only a spy shows the transition gate)."""
    with patch(
        "accounts.service.referral_application_service.try_enroll_invitee",
        wraps=referral_application_service.try_enroll_invitee,
    ) as m:
        yield m


def test_enrolment_runs_once_on_the_transition_only(
    application: ReferralApplication, unverified: RevelUser, spy: MagicMock
) -> None:
    unverified.email_verified = True
    unverified.save()
    assert spy.call_count == 1

    unverified.first_name = "Changed"
    unverified.save()  # full save of an already-verified user
    unverified.save(update_fields=["email_verified"])  # field list naming email_verified, value unchanged
    unverified.save(update_fields=["first_name"])
    assert spy.call_count == 1


def test_update_fields_verification_enrols_once(
    application: ReferralApplication, unverified: RevelUser, spy: MagicMock
) -> None:
    unverified.email_verified = True
    unverified.save(update_fields=["email_verified"])
    unverified.save(update_fields=["email_verified"])
    assert spy.call_count == 1
    assert _enrolled(application, unverified)


def test_guest_verified_save_is_not_enrolled_but_conversion_is(
    application: ReferralApplication, django_user_model: type[RevelUser], spy: MagicMock
) -> None:
    guest = django_user_model.objects.create(username=EMAIL, email=EMAIL, guest=True, email_verified=False)
    guest.email_verified = True
    guest.save()
    spy.assert_not_called()
    assert not _enrolled(application, guest)

    assert account_service.convert_guest(guest) is True

    assert spy.call_count == 1
    assert _enrolled(application, guest)


def test_verification_link_enrols_once(application: ReferralApplication, unverified: RevelUser) -> None:
    account_service.verify_email(account_service.create_verification_token(unverified))
    assert _enrolled(application, unverified)
    assert ReferralCode.objects.filter(user=unverified).count() == 1
