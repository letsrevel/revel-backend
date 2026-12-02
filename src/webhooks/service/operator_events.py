"""Emit the operator-scope events.

New users, new organizations and referral applications (#1680); first event published, Stripe connection
changes and platform fees collected (#1681).
"""

import typing as t
from collections.abc import Mapping
from decimal import Decimal

import structlog
from django.db import transaction

from webhooks import catalog_operator
from webhooks.service.emit import emit

logger = structlog.get_logger(__name__)

if t.TYPE_CHECKING:
    from accounts.models import ReferralApplication, RevelUser
    from events.models import Event, Organization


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


def emit_first_event_published(event: "Event") -> None:
    """Emit ``organization.first_event_published``. One event per organization, by its dedup key."""
    organization = event.organization
    emit(
        catalog_operator.ORGANIZATION_FIRST_EVENT_PUBLISHED,
        None,
        catalog_operator.OrganizationFirstEventPublishedPayload(
            organization_id=str(organization.id),
            organization_name=organization.name,
            organization_slug=organization.slug,
            event_id=str(event.id),
            event_name=event.name,
        ),
        f"{catalog_operator.ORGANIZATION_FIRST_EVENT_PUBLISHED}:{event.organization_id}",
    )


def emit_stripe_status_changed(
    organization: "Organization", *, connected: bool, first: bool, source: str, ref: str
) -> None:
    """Emit ``organization.stripe_connected`` or ``organization.stripe_disconnected``.

    Args:
        organization: The organization whose Stripe status changed.
        connected: True when it can take payments now, False when it can not.
        first: True when this is the first time it connected. Only the connected payload carries it.
        source: Where the change was seen (for example ``webhook``, ``verify`` or ``admin``).
        ref: A value that tells one change from the next. It goes into the dedup key.
    """
    ids = {
        "organization_id": str(organization.id),
        "organization_name": organization.name,
        "organization_slug": organization.slug,
        "source": source,
    }
    if connected:
        type_ = catalog_operator.ORGANIZATION_STRIPE_CONNECTED
        payload: t.Any = catalog_operator.OrganizationStripeConnectedPayload(**ids, first=first)
    else:
        type_ = catalog_operator.ORGANIZATION_STRIPE_DISCONNECTED
        payload = catalog_operator.OrganizationStripeDisconnectedPayload(**ids)
    emit(type_, None, payload, f"{type_}:{organization.pk}:{ref}")


def emit_fee_collected(
    organization: "Organization",
    *,
    source: t.Literal["checkout", "membership"],
    reference: str,
    amounts: Mapping[str, Decimal],
) -> None:
    """Emit ``platform.fee_collected`` for the currencies that have a positive fee. Emit nothing when none has.

    Args:
        organization: The organization that paid the fee.
        source: ``checkout`` or ``membership``.
        reference: The checkout session id (checkout) or the invoice id (membership).
        amounts: The fee for each currency.
    """
    # The caller is a money write (payment success). A failed notification must not roll it back, or Stripe
    # retries the webhook forever: the payload build and the emit get their own savepoint, and an error is logged.
    try:
        fees = [
            catalog_operator.FeeAmount(currency=currency, amount=amount)
            for currency, amount in sorted(amounts.items())
            if amount > 0
        ]
        if not fees:
            return
        with transaction.atomic():
            emit(
                catalog_operator.PLATFORM_FEE_COLLECTED,
                None,
                catalog_operator.PlatformFeeCollectedPayload(
                    organization_id=str(organization.id),
                    organization_name=organization.name,
                    organization_slug=organization.slug,
                    source=source,
                    reference=reference,
                    amounts=fees,
                ),
                f"fee:{'session' if source == 'checkout' else 'invoice'}:{reference}",
            )
    except Exception:
        logger.exception("platform_fee_collected_emit_failed", source=source, reference=reference)
