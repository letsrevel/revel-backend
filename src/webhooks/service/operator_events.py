"""Emit the operator-scope events: new users, new organizations and referral applications (#1680)."""

import typing as t

from webhooks import catalog_operator
from webhooks.service.emit import emit

if t.TYPE_CHECKING:
    from accounts.models import ReferralApplication, RevelUser
    from events.models import Organization


def emit_user_joined(user: "RevelUser", *, converted: bool = False, guest: bool | None = None) -> None:
    """Emit ``user.guest_created`` for a guest, else ``user.registered``.

    A converted guest emits ``user.registered`` with its own dedup key, so both events exist for that user.

    Args:
        user: The user who joined.
        converted: True when a guest just became a registered user.
        guest: Whether to emit the guest event. ``None`` reads ``user.guest``. A queued message passes the
            value that it captured at signal time.
    """
    from accounts.models import Referral, RevelUser

    count = RevelUser.objects.filter(guest=False).count()
    referral = Referral.objects.select_related("referrer").filter(referred_user_id=user.id).first()
    if user.guest if guest is None else guest:
        emit(
            catalog_operator.USER_GUEST_CREATED,
            None,
            catalog_operator.UserGuestCreatedPayload(
                user_id=str(user.id),
                email=user.email,
                referrer_id=str(referral.referrer_id) if referral else None,
                referrer_email=referral.referrer.email if referral else None,
                registered_user_count=count,
            ),
            f"{catalog_operator.USER_GUEST_CREATED}:{user.id}",
        )
        return
    emit(
        catalog_operator.USER_REGISTERED,
        None,
        catalog_operator.UserRegisteredPayload(
            user_id=str(user.id),
            email=user.email,
            referrer_id=str(referral.referrer_id) if referral else None,
            referrer_email=referral.referrer.email if referral else None,
            converted=converted,
            registered_user_count=count,
        ),
        f"{catalog_operator.USER_REGISTERED}:{user.id}",
    )


def emit_organization_created(organization: "Organization") -> None:
    """Emit ``organization.created`` with the owner email and the running organization count."""
    from events.models import Organization

    emit(
        catalog_operator.ORGANIZATION_CREATED,
        None,
        catalog_operator.OrganizationCreatedPayload(
            organization_id=str(organization.id),
            name=organization.name,
            owner_id=str(organization.owner_id),
            owner_email=organization.owner.email,
            organization_count=Organization.objects.count(),
        ),
        f"{catalog_operator.ORGANIZATION_CREATED}:{organization.id}",
    )


def emit_referral_application_submitted(application: "ReferralApplication") -> None:
    """Emit ``referral.application_submitted``. The note keeps its 500-character cap."""
    emit(
        catalog_operator.REFERRAL_APPLICATION_SUBMITTED,
        None,
        catalog_operator.ReferralApplicationSubmittedPayload(
            application_id=str(application.id),
            email=application.email,
            code=application.code,
            note=application.note[: catalog_operator.REFERRAL_NOTE_LIMIT],
        ),
        f"{catalog_operator.REFERRAL_APPLICATION_SUBMITTED}:{application.id}",
    )
