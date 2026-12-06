"""Undo a confirmed email change from the link mailed to the old address."""

import typing as t

import pyotp
import structlog
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts import schema
from accounts.exceptions import EmailChangeError, EmailChangeErrorCode, LinkTokenError, LinkTokenErrorCode
from accounts.jwt import blacklist as blacklist_token
from accounts.jwt import blacklist_user_tokens, check_blacklist
from accounts.models import EmailChange, RevelUser
from accounts.service.account import NOT_BEING_DELETED, request_password_reset
from accounts.service.account_tokens import token_to_payload

logger = structlog.get_logger(__name__)

_RevertError = LinkTokenError | EmailChangeError


class _RevertRefusedError(Exception):
    """Raised inside the atomic block to roll it back; carries the error to answer after the token is burned."""

    def __init__(self, error: _RevertError) -> None:
        super().__init__(str(error))
        self.error = error


def has_live_email_revert(user: RevelUser) -> bool:
    """Whether the old address can still undo an email change of this user (not reverted, voided or expired)."""
    return EmailChange.objects.filter(
        user=user, reverted_at__isnull=True, voided_at__isnull=True, expires_at__gt=timezone.now()
    ).exists()


def _invalid_link() -> LinkTokenError:
    return LinkTokenError(LinkTokenErrorCode.INVALID_TOKEN, str(_("Invalid token.")))


def _free_old_email(user: RevelUser, change: EmailChange) -> None:
    """Make the old address free for ``user``: displace a never-verified account created after the change.

    Raises:
        _RevertRefusedError: A verified (or older) account holds the address.
    """
    holder = RevelUser.objects.select_for_update().filter(username__iexact=change.old_email).exclude(pk=user.pk).first()
    if holder is None:
        return
    if not holder.email_verified and holder.date_joined > change.changed_at:
        placeholder = f"displaced-{holder.id}@revel.invalid"
        holder.username = holder.email = placeholder
        holder.save(update_fields=["username", "email"])
        logger.warning("email_change_revert_displaced_holder", user_id=str(user.id), holder_id=str(holder.id))
        return
    logger.warning("email_change_revert_blocked_email_taken", user_id=str(user.id), holder_id=str(holder.id))
    raise _RevertRefusedError(
        EmailChangeError(EmailChangeErrorCode.EMAIL_TAKEN, str(_("This email is already in use.")))
    )


def _lock_down(user: RevelUser, change: EmailChange, now: t.Any) -> None:
    """Restore the old address and secure the account like a recovery (see ``revert_email_change``)."""
    user.email = user.username = change.old_email
    user.email_verified = True
    user.email_changed_at = now
    user.set_unusable_password()
    user.credentials_changed_at = now
    fields = ["email", "username", "email_verified", "email_changed_at", "password", "credentials_changed_at"]
    if user.totp_changed_at and user.totp_changed_at > change.changed_at:
        # 2FA was touched after the change: the intruder may have enrolled it.
        user.totp_active = False
        user.totp_secret = pyotp.random_base32()
        user.totp_changed_at = now
        fields += ["totp_active", "totp_secret", "totp_changed_at"]
    deleted, _details = user.external_identities.filter(created_at__gte=change.changed_at).delete()
    if deleted:
        user.identities_changed_at = now
        fields.append("identities_changed_at")
    user.save(update_fields=fields)
    blacklist_user_tokens(user)
    user.telegram_users.update(user=None)


def revert_email_change(token: str) -> RevelUser:
    """Undo an email change: restore the old address and lock the account down for its owner.

    The link is single use. Every refusal burns it except ``email_taken``: that one leaves the link
    usable, so the owner can retry once the address is free, until the link expires. A password
    reset does not void the link (an intruder holding the new address could otherwise kill the
    undo). A later email change does not either: the link restores the address it was minted for,
    and voids the undo links of the later changes.

    Args:
        token: The undo JWT mailed to the old address.

    Returns:
        The restored user.

    Raises:
        LinkTokenError: 400 if the link is invalid, expired, voided or its account is gone.
        HttpError: 401 if the link was already used or refused (a blacklisted token).
        EmailChangeError: 400 ``email_taken`` if an account that verified the old address holds it;
            the link stays usable.
    """
    payload = token_to_payload(token, schema.EmailChangeRevertJWTPayloadSchema)
    check_blacklist(payload.jti)
    try:
        with transaction.atomic():
            user = RevelUser.objects.select_for_update().filter(id=payload.user_id, **NOT_BEING_DELETED).first()
            if user is None:
                raise _RevertRefusedError(_invalid_link())
            change = EmailChange.objects.filter(pk=payload.email_change_id, user=user).first()
            now = timezone.now()
            if change is None or change.reverted_at or change.voided_at:
                raise _RevertRefusedError(_invalid_link())
            if change.expires_at <= now:
                raise _RevertRefusedError(
                    LinkTokenError(LinkTokenErrorCode.TOKEN_EXPIRED, str(_("Token has expired.")))
                )
            blacklist_token(token)
            _free_old_email(user, change)
            _lock_down(user, change, now)
            change.reverted_at = now
            change.save(update_fields=["reverted_at"])
            EmailChange.objects.filter(
                user=user, changed_at__gt=change.changed_at, reverted_at__isnull=True, voided_at__isnull=True
            ).update(voided_at=now)
            # The owner signs in again through the reset link; the call queues the mail for after the commit.
            request_password_reset(change.old_email)
    except _RevertRefusedError as e:
        # Burn the token outside the rolled-back block so a refused link cannot be retried.
        # ``email_taken`` is the exception: the holder may free the address, and the link only
        # restores it, so the rolled-back block leaves the link usable until it expires.
        if not (isinstance(e.error, EmailChangeError) and e.error.code == EmailChangeErrorCode.EMAIL_TAKEN):
            blacklist_token(token)
        raise e.error
    except IntegrityError:
        # Same as ``email_taken`` above: the rollback also undid the burn, so the link stays usable.
        logger.warning("email_change_revert_race_loss", user_id=str(payload.user_id))
        raise EmailChangeError(EmailChangeErrorCode.EMAIL_TAKEN, str(_("This email is already in use.")))
    logger.info("email_change_reverted", user_id=str(user.id))
    return user
