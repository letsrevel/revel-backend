"""Signal handlers for account-related operations."""

import typing as t

import structlog
from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from accounts.dispatch import guest_converted
from accounts.models import GlobalBan, RevelUser
from accounts.service import referral_application_service
from common.utils import on_commit_independent

logger = structlog.get_logger(__name__)


def _emit_user_joined_on_commit(user: RevelUser, *, converted: bool = False) -> None:
    """Emit the operator event for ``user`` once the surrounding transaction commits.

    The referral row is created after the user row, in the same transaction. Emitting on commit lets the
    payload carry the referrer.
    """
    from webhooks.service.operator_events import emit_user_joined

    def emit_user_joined_event() -> None:
        emit_user_joined(user, converted=converted)

    # Independent: a failing emit must not skip the other commit callbacks of the same transaction.
    on_commit_independent(emit_user_joined_event, "user_joined_event_emit_failed", user_id=str(user.id))
    logger.info("user_joined_event_scheduled", user_id=str(user.id), is_guest=user.guest, converted=converted)


@receiver(post_save, sender=RevelUser)
def notify_admin_on_user_creation(
    sender: type[RevelUser], instance: RevelUser, created: bool, **kwargs: object
) -> None:
    """Emit the operator event (``user.registered`` or ``user.guest_created``) when a new user joins.

    Args:
        sender: The model class (RevelUser)
        instance: The actual user instance being saved
        created: True if this is a new user
        **kwargs: Additional keyword arguments
    """
    if not created:
        return
    _emit_user_joined_on_commit(instance)


@receiver(guest_converted)
def notify_admin_on_guest_conversion(sender: type[RevelUser], user: RevelUser, **kwargs: object) -> None:
    """A guest that becomes a registered user is a new registered user: emit like a signup."""
    _emit_user_joined_on_commit(user, converted=True)


@receiver(pre_save, sender=RevelUser)
def stash_previous_verified_state(
    sender: type[RevelUser], instance: RevelUser, update_fields: t.Iterable[str] | None = None, **kwargs: t.Any
) -> None:
    """Remember the stored ``(email_verified, guest, email)`` so ``post_save`` can recognize a verification."""
    if instance._state.adding or (update_fields is not None and "email_verified" not in set(update_fields)):
        instance._enroll_prev = None  # type: ignore[attr-defined]
        return
    instance._enroll_prev = (  # type: ignore[attr-defined]
        RevelUser.objects.filter(pk=instance.pk).values("email_verified", "guest", "email").first()
    )


@receiver(post_save, sender=RevelUser)
def enroll_referral_invitee_on_verification(
    sender: type[RevelUser], instance: RevelUser, created: bool, **kwargs: t.Any
) -> None:
    """Turn an approved referral invite into a ReferralCode when the invitee's email becomes verified.

    The one place this happens for a non-guest account: created already verified (OIDC), or
    ``email_verified`` flipping from False to True on any save (verification link, password reset,
    OIDC adoption, the Django admin, email-change confirmation). An unverified signup never enrols,
    since anyone can type an invitee's address into the signup form. A guest is enrolled when it
    converts (``account.convert_guest``), which this receiver deliberately leaves to it. An account
    that was already verified and changes its email is enrolled by ``account.confirm_email_change``.

    Delegates to :func:`try_enroll_invitee` (or, when the same save changes the email, to
    :func:`try_enroll_after_email_change`), which never raises: a referral perk must not block
    the account change.
    """
    if instance.guest or not instance.email_verified:
        return
    if not created:
        prev: dict[str, t.Any] | None = getattr(instance, "_enroll_prev", None)
        if prev is None or prev["email_verified"] or prev["guest"]:
            return
        if prev["email"].lower() != instance.email.lower():
            referral_application_service.try_enroll_after_email_change(instance)
            return
    referral_application_service.try_enroll_invitee(instance)


@receiver(post_save, sender=GlobalBan)
def handle_global_ban_created(sender: type[GlobalBan], instance: GlobalBan, created: bool, **kwargs: object) -> None:
    """Enforce a global ban when it is first created.

    EMAIL and TELEGRAM bans are processed synchronously (single user).
    DOMAIN bans are dispatched to Celery (may affect many users).

    Args:
        sender: The model class (GlobalBan)
        instance: The ban instance
        created: True if this is a new ban
        **kwargs: Additional keyword arguments
    """
    if not created:
        return

    from accounts.service.global_ban_service import process_email_ban, process_telegram_ban

    if instance.ban_type == GlobalBan.BanType.DOMAIN:
        from accounts.tasks import process_domain_ban_task

        transaction.on_commit(lambda: process_domain_ban_task.delay(str(instance.id)))
        logger.info("domain_ban_task_dispatched", ban_id=str(instance.id))
    elif instance.ban_type == GlobalBan.BanType.EMAIL:
        process_email_ban(instance)
    elif instance.ban_type == GlobalBan.BanType.TELEGRAM:
        process_telegram_ban(instance)
